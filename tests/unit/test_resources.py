import os

import pytest

from verilantern.cli import _parser
from verilantern.core import git_manager as git, resources
from verilantern.core.storage import create_project, create_task, init_workspace, read_doc, repo_lock, task_lock, write_doc
from verilantern.core.task_status import runtime_task_status
from verilantern.domains import software
from verilantern.task_cli import dispatch


@pytest.fixture
def failure(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git._git(repo, "init", "-q")
    git._git(repo, "config", "user.name", "Test")
    git._git(repo, "config", "user.email", "test@example.invalid")
    (repo / "src").mkdir()
    (repo / "src/example.py").write_text("value = 1\n", encoding="utf-8")
    git._git(repo, "add", ".")
    git._git(repo, "commit", "-qm", "base")
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "demo", repo, "python", ["src"])
    task = create_task(workspace, "demo", "example")
    attempt = "a123"
    base = project["repository"]["base_commit"]
    with repo_lock(project):
        git.create_integration(workspace, project, task.name)
        candidate = git.create_role_worktree(workspace, project, task.name, "python", attempt, base_commit=base)
        (candidate / "src/example.py").write_text("value = 2\n", encoding="utf-8")
        commit = git.commit_candidate(candidate, project, ["src/example.py"], "candidate", expected_head=base)
    archive = task / "software" / ("r0001-" + "0" * 32)
    archive.mkdir(parents=True)
    inputs = {"project": project}
    write_doc(archive / "inputs.json", inputs)
    write_doc(archive / "candidate.json", {"commit": commit})
    write_doc(archive / "checkpoint.json", {"files": {name: resources._hash(archive / name)
                                                      for name in ("inputs.json", "candidate.json")},
                                            "attempt_id": attempt})
    write_doc(task / "software/latest.json", {
        "status": "blocked", "task_id": task.name, "reason": "pytest failed",
        "archive": archive.relative_to(task).as_posix(), "input_sha256": software._key(inputs),
        "checkpoint": "checkpoint.json", "checkpoint_sha256": resources._hash(archive / "checkpoint.json"),
    })
    return workspace, project, task, repo, candidate, commit


def test_measure_shared_links(tmp_path):
    root = tmp_path / "owned"
    root.mkdir()
    original = root / "payload"
    original.write_bytes(b"a" * 8193)
    complete = resources.measure(root)
    assert complete["logical_bytes"] == 8193
    assert complete["allocated_bytes"] >= 8193
    assert complete["reclaimable_bytes"] == complete["allocated_bytes"]
    other = tmp_path / "outside"
    os.link(original, other)
    assert resources.measure(root)["reclaimable_bytes"] == 0
    other.rename(root / "alias")
    shared = resources.measure(root)
    assert shared["logical_bytes"] == 16386
    assert shared["allocated_bytes"] == shared["reclaimable_bytes"] == complete["allocated_bytes"]

    if os.name == "nt":
        # 实际仿真目录及自举工作树可能超过 Win32 的默认路径长度。
        long_dir = tmp_path / "long" / ("a" * 200) / ("b" * 100)
        extended = type(tmp_path)("\\\\?\\" + str(long_dir))
        extended.mkdir(parents=True)
        try:
            payload = extended / "payload"
            payload.write_bytes(b"a" * 8193)
            measured = resources.measure(long_dir)
            assert measured["logical_bytes"] == 8193
            assert measured["allocated_bytes"] >= 8193
        finally:
            (extended / "payload").unlink(missing_ok=True)
            extended.rmdir()
            extended.parent.rmdir()


def test_minimal_archive_retains_checkpoint_and_respects_dependencies(failure):
    workspace, project, task, repo, candidate, commit = failure
    prefix = "resources/demo/example"
    waveform = workspace / prefix / "data.vcd"
    waveform.parent.mkdir(parents=True)
    waveform.write_text("waveform", encoding="utf-8")
    evidence = workspace / prefix / "acceptance.md"
    evidence.write_text("receipt", encoding="utf-8")
    resources.register_path(workspace, project, task, waveform.relative_to(workspace), "waveform")
    resources.register_path(workspace, project, task, evidence.relative_to(workspace), "evidence",
                            dependencies=[f"{prefix}/data.vcd"])
    assert all(not entry["reclaimable"] for entry in resources.preview(workspace, project, task, {})["resources"])
    record = resources.archive_failed(workspace, project, task)
    assert record["mode"] == "minimal" and record["candidate_commit"] == commit
    assert "bundle" not in record
    inventory = resources.preview(workspace, project, task, {})["resources"]
    assert {item["kind"] for item in inventory if item["reclaimable"]} == {"git-branch", "git-worktree"}
    dependencies = {item["kind"]: item for item in inventory if item["path"] in {str(waveform), str(evidence)}}
    assert dependencies["waveform"]["required_by"] == [f"{prefix}/acceptance.md"]
    assert dependencies["evidence"]["requires"] == [f"{prefix}/data.vcd"]
    with task_lock(task):
        locked = resources.preview(workspace, project, task, {})
        assert locked["locks"]["task"] == "busy"
        assert not any(item["reclaimable"] for item in locked["resources"])
    git._git(repo, "worktree", "remove", str(candidate))
    git._git(repo, "branch", "-D", "vl/demo/example/python-a123")
    assert resources.failed_archive(task) == record
    with pytest.raises(ValueError, match="没有完整归档"):
        resources.restore_failed(workspace, project, task, workspace.parent / "restored")


def test_full_archive_restores_after_all_temp_git_resources_removed(failure):
    workspace, project, task, repo, candidate, commit = failure
    record = resources.archive_failed(workspace, project, task, full=True)
    assert record["mode"] == "full"
    assert resources.archive_failed(workspace, project, task) == record
    integration = workspace / "worktrees/demo/example/integration"
    for root in (candidate, integration):
        branch = git._git(root, "symbolic-ref", "--short", "HEAD")
        git._git(repo, "worktree", "remove", str(root))
        git._git(repo, "branch", "-D", branch)
    # 清除原仓库中无引用的对象，确保恢复只依赖 bundle。
    git._git(repo, "reflog", "expire", "--expire=now", "--all")
    git._git(repo, "gc", "--prune=now")
    with pytest.raises(ValueError):
        git._git(repo, "cat-file", "-e", commit)
    target = workspace.parent / "restored"
    assert resources.restore_failed(workspace, project, task, target)["candidate_commit"] == commit
    assert (target / "src/example.py").read_text(encoding="utf-8") == "value = 2\n"
    with pytest.raises(ValueError, match="必须不存在"):
        resources.restore_failed(workspace, project, task, target)
    latest = task / "software/latest.json"
    write_doc(latest, {**read_doc(latest), "status": "running", "archive": "software/r0002-" + "0" * 32})
    assert resources.failed_archive(task) is None
    second = workspace.parent / "restored-previous"
    repo.rename(workspace.parent / "offline-repo")
    arguments = _parser().parse_args(["task", "resources", "demo", "example", "--workspace", str(workspace),
                                     "restore-failed", str(second), "--revision", "1"])
    assert dispatch(arguments) == 0
    assert git.revision(second)["commit"] == commit
    (task / record["bundle"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="完整归档校验失败"):
        resources.restore_failed(workspace, project, task, workspace.parent / "never-created", revision=1)


def test_integrated_attempt_rejects_unowned_previous_branch(failure):
    workspace, project, task, repo, candidate, commit = failure
    latest = task / "software/latest.json"
    base_result = read_doc(latest)
    archive = task / base_result["archive"]
    receipt = archive / "receipt.json"
    revision = git.revision(candidate)
    write_doc(archive / "review.json", {"verdict": "approve"})
    write_doc(archive / "pytest.json", {"git": revision, "exit_code": 0, "timed_out": False, "passed": 1,
                                       "log": "pytest.log", "junit": "pytest.xml"})
    (archive / "pytest.log").write_text("1 passed", encoding="utf-8")
    (archive / "pytest.xml").write_text('<testsuite><testcase name="demo"/></testsuite>', encoding="utf-8")
    state = read_doc(archive / "checkpoint.json")
    for name in ("review.json", "pytest.json", "pytest.log", "pytest.xml"):
        state["files"][name] = resources._hash(archive / name)
    write_doc(archive / "checkpoint.json", state)
    write_doc(receipt, state)
    result = {**base_result, "status": "completed", "git": revision,
              "candidate_branch": "vl/demo/example/python-a123",
              "integration_status": "not_requested", "receipt_sha256": resources._hash(receipt),
              "checkpoint_sha256": resources._hash(archive / "checkpoint.json"),
              "acceptance": {"verdict": "pass", "gate_ids": ["pytest", "independent-review"]}}
    write_doc(latest, result)
    write_doc(archive / "result.json", result)
    archive_ref = git.archive_candidate(project, task.name, "a123", commit)
    integration = {"status": "merged", "archive_ref": archive_ref, "verified_commit": commit,
                   "verified_tree": revision["tree"], "merged_commit": commit}
    write_doc(archive / "delivery.json", {"schema_version": 1, "integration": integration,
                                          "integration_sha256": software._key(integration),
                                          "acceptance_sha256": resources._hash(archive / "result.json")})
    git._git(repo, "branch", "vl/demo/example/python-a456", commit)
    status = runtime_task_status(task)
    preview = resources.preview(workspace, project, task, status)
    branches = {item["path"]: item for item in preview["resources"] if item["kind"] == "git-branch"}
    assert branches["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert branches["refs/heads/vl/demo/example/integration"]["reclaimable"]
    assert not branches["refs/heads/vl/demo/example/python-a456"]["reclaimable"]
