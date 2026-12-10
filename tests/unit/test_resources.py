import os

import pytest

from verilantern.cli import _parser
from verilantern.core import git_manager as git, resources
from verilantern.core.storage import create_project, create_task, init_workspace, read_doc, repo_lock, task_lock, write_doc
from verilantern.core.task_status import runtime_task_status
from verilantern.domains import software
from verilantern.task_cli import dispatch


@pytest.fixture
def failure(tmp_path, request):
    legacy = getattr(request, "param", False)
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
    if legacy:
        git._git(repo, "branch", "obsolete-base")
    project = create_project(workspace, "demo", repo, "python", ["src"],
                             base_ref="obsolete-base" if legacy else None)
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
    files = ["inputs.json", "candidate.json"]
    if legacy:
        write_doc(archive / "review.json", {"verdict": "reject"})
        files.append("review.json")
    checkpoint = "receipt.json" if legacy else "checkpoint.json"
    write_doc(archive / checkpoint, {"files": {name: resources._hash(archive / name) for name in files},
                                     "attempt_id": attempt})
    result = {
        "status": "blocked", "task_id": task.name, "reason": "review rejected" if legacy else "pytest failed",
        "archive": archive.relative_to(task).as_posix(), "input_sha256": software._key(inputs),
    }
    if not legacy:
        result.update(checkpoint=checkpoint, checkpoint_sha256=resources._hash(archive / checkpoint))
    write_doc(task / "software/latest.json", result)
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


@pytest.mark.parametrize("failure", [False, True], indirect=True)
def test_full_archive_restores_after_all_temp_git_resources_removed(failure):
    workspace, project, task, repo, candidate, commit = failure
    latest = task / "software/latest.json"
    archive = task / read_doc(latest)["archive"]
    original_bytes = {path: path.read_bytes() for path in (latest, *archive.iterdir())}
    integration = workspace / "worktrees/demo/example/integration"
    integration_ref = "refs/heads/vl/demo/example/integration"
    if project["repository"]["base_ref"] == "obsolete-base":
        assert "checkpoint" not in read_doc(latest) and "checkpoint_sha256" not in read_doc(latest)
        old_branch = git._git(repo, "symbolic-ref", "--short", "HEAD")
        git._git(repo, "switch", "--orphan", "unrelated")
        git._git(repo, "commit", "--allow-empty", "-qm", "unrelated")
        git._git(repo, "branch", "-D", old_branch)
        minimal = resources.archive_failed(workspace, project, task)
        inventory = resources.preview(workspace, project, task, {})["resources"]
        assert all(item["reclaimable"] for item in inventory if item["path"] in {integration_ref, str(integration)})
        git._git(repo, "branch", "-D", "obsolete-base")
        git._git(repo, "branch", "vl/demo/example/other", minimal["source_commit"])
        inventory = resources.preview(workspace, project, task, {})["resources"]
        retained = [item for item in inventory if item["path"] in {integration_ref, str(integration)}]
        assert len(retained) == 2 and all(not item["reclaimable"] and "基线提交" in item["retain_reason"]
                                          for item in retained)
        git._git(repo, "branch", "-D", "vl/demo/example/other")
    record = resources.archive_failed(workspace, project, task, full=True)
    assert record["mode"] == "full"
    assert resources.archive_failed(workspace, project, task) == record
    inventory = resources.preview(workspace, project, task, {})["resources"]
    git_entries = [item for item in inventory if item["kind"] in ("git-branch", "git-worktree")]
    assert len(git_entries) == 4 and all(item["reclaimable"] for item in git_entries)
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
    assert {path: path.read_bytes() for path in original_bytes} == original_bytes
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


def test_minimal_failure_does_not_rely_on_other_task_vl_branch(failure):
    workspace, project, task, repo, _, _ = failure
    base = project["repository"]["base_commit"]
    resources.archive_failed(workspace, project, task)
    git._git(repo, "branch", "vl/other/sibling/integration", base)
    git._git(repo, "switch", "--orphan", "detached-empty")
    git._git(repo, "commit", "--allow-empty", "-qm", "empty")
    for name in git._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines():
        if name != "detached-empty" and not name.startswith("vl/"):
            git._git(repo, "branch", "-D", name)
    inventory = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert not inventory["refs/heads/vl/demo/example/integration"]["reclaimable"]
    assert "未在其他分支或完整归档中保留" in inventory["refs/heads/vl/demo/example/integration"]["retain_reason"]


def test_symbolic_archive_ref_and_duplicate_worktree_block_reclamation(failure):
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
    archive_ref = "refs/verilantern/archive/demo/example/a123"
    # 指向临时分支的符号引用不能作为长期归档依据。
    git._git(repo, "symbolic-ref", archive_ref, "refs/heads/vl/demo/example/python-a123")
    integration = {"status": "merged", "archive_ref": archive_ref, "verified_commit": commit,
                   "verified_tree": revision["tree"], "merged_commit": commit}
    write_doc(archive / "delivery.json", {"schema_version": 1, "integration": integration,
                                          "integration_sha256": software._key(integration),
                                          "acceptance_sha256": resources._hash(archive / "result.json")})
    status = runtime_task_status(task)
    sym_preview = {item["path"]: item for item in resources.preview(workspace, project, task, status)["resources"]}
    assert not sym_preview["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert not sym_preview["refs/heads/vl/demo/example/integration"]["reclaimable"]

    # 改为直接提交引用后，再用 --force 建立第二个并锁定工作树，必须阻断回收并完整列出依赖。
    git._git(repo, "update-ref", "--no-deref", archive_ref, commit)
    duplicate = workspace.parent / "foreign-duplicate"
    git._git(repo, "worktree", "add", "--force", "--lock", str(duplicate), "vl/demo/example/python-a123")
    dup_items = resources.preview(workspace, project, task, status)["resources"]
    branch = next(item for item in dup_items if item["path"] == "refs/heads/vl/demo/example/python-a123")
    assert not branch["reclaimable"]
    assert "多个工作树" in branch["retain_reason"]
    assert {str(candidate), str(duplicate.resolve())} == set(branch["requires"])
    for path in (str(candidate), str(duplicate.resolve())):
        entry = next(item for item in dup_items if item["kind"] == "git-worktree" and item["path"] == path)
        assert not entry["reclaimable"]


def test_temporary_vl_branch_rejected_as_delivery_target_and_protected_in_preview(failure, capsys):
    import json
    from verilantern.core.storage import migrate_project_target

    workspace, project, task, repo, _, _ = failure
    with pytest.raises(ValueError, match="非临时本地分支"):
        migrate_project_target(workspace, "demo", "vl/demo/example/python-a123")
    with pytest.raises(ValueError, match="非临时本地分支"):
        create_project(workspace, "demo2", repo, "python", ["src"], target_ref="vl/demo/example/python-a123")
    with pytest.raises(ValueError, match="隐式交付目标"):
        create_project(workspace, "demo3", repo, "python", ["src"], base_ref="vl/demo/example/python-a123")
    # 即使旧注册的 base_ref 已经指向某个任务临时分支（本工程或同工作区其他工程），预演也必须保护该分支。
    resources.archive_failed(workspace, project, task, full=True)
    legacy_project = {**project, "repository": {**project["repository"], "base_ref": "vl/demo/example/python-a123"}}
    protected = {item["path"]: item for item in resources.preview(workspace, legacy_project, task, {})["resources"]}
    assert not protected["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in protected["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    sibling_dir = workspace / "projects/sibling"
    sibling_dir.mkdir()
    write_doc(sibling_dir / "project.yaml", {**legacy_project, "id": "sibling"})
    cross_protected = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert not cross_protected["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in cross_protected["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    # 同级工程的旧 target.json 指向临时分支时，预演应返回完整清单并保护该分支而非报错中断。
    sibling_manifest = sibling_dir / "project.yaml"
    write_doc(sibling_manifest, {**project, "id": "sibling"})
    write_doc(sibling_dir / "target.json", {
        "schema_version": 1, "project_id": "sibling",
        "base_commit": project["repository"]["base_commit"],
        "registration_sha256": resources._hash(sibling_manifest),
        "target_ref": "refs/heads/vl/demo/example/python-a123",
    })
    sidecar_protected = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert not sidecar_protected["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in sidecar_protected["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    # 同级工程的 target.json 哈希过期时，不能遮蔽旧 project.yaml 中指向临时分支的 base_ref。
    write_doc(sibling_manifest, {**legacy_project, "id": "sibling"})
    write_doc(sibling_dir / "target.json", {
        "schema_version": 1, "project_id": "sibling",
        "base_commit": project["repository"]["base_commit"],
        "registration_sha256": "0" * 64,
        "target_ref": "refs/heads/main",
    })
    stale_protected = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert not stale_protected["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in stale_protected["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    # 同级工程的 target.json 指向已删除分支时，也必须继续保护旧 base_ref。
    write_doc(sibling_dir / "target.json", {
        "schema_version": 1, "project_id": "sibling",
        "base_commit": project["repository"]["base_commit"],
        "registration_sha256": resources._hash(sibling_manifest),
        "target_ref": "refs/heads/deleted-branch",
    })
    missing_protected = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert not missing_protected["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in missing_protected["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    # 被预演工程自身存在指向临时分支的 target.json 时，CLI 预演也应正常返回清单并保护该分支。
    demo_manifest = workspace / "projects/demo/project.yaml"
    write_doc(workspace / "projects/demo/target.json", {
        "schema_version": 1, "project_id": "demo",
        "base_commit": project["repository"]["base_commit"],
        "registration_sha256": resources._hash(demo_manifest),
        "target_ref": "refs/heads/vl/demo/example/python-a123",
    })
    cli_args = _parser().parse_args(["task", "resources", "demo", "example", "--workspace", str(workspace), "preview"])
    assert dispatch(cli_args) == 0
    cli_items = {item["path"]: item for item in json.loads(capsys.readouterr().out)["resources"]}
    assert not cli_items["refs/heads/vl/demo/example/python-a123"]["reclaimable"]
    assert "交付目标" in cli_items["refs/heads/vl/demo/example/python-a123"]["retain_reason"]
    # 损坏的历史失败归档回执（如嵌套字段为列表）不得中断无关资源的预演清单。
    write_doc(task / "resources/failed-r0099-deadbeef.json", {"archive": [], "result": []})
    resilient = {item["path"]: item for item in resources.preview(workspace, project, task, {})["resources"]}
    assert "refs/heads/vl/demo/example/python-a123" in resilient
