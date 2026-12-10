import json
import subprocess
import sys
from pathlib import Path

import pytest

from verilantern.core import git_manager, resources
from verilantern.core.incremental import sync_runtime
from verilantern.core.storage import (
    create_project, create_task, init_workspace, load_project, migrate_project_target, read_doc, write_doc,
)
from verilantern.core.task_status import runtime_task_status
from verilantern.domains import software
from verilantern.cli import main


def _fixture(tmp_path, *, separate_target=False, legacy=False):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "value.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "test_value.py").write_text(
        "from value import value\n\ndef test_expected_value():\n    assert value == 2\n", encoding="utf-8",
    )
    for argv in (["init", "-q"], ["config", "user.name", "Test"],
                 ["config", "user.email", "test@example.invalid"],
                 ["add", "."], ["commit", "-qm", "Protected acceptance"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    workspace = init_workspace(tmp_path / "workspace")
    refs = {}
    if separate_target:
        subprocess.run(["git", "-C", str(repo), "branch", "obsolete-base"], check=True)
        subprocess.run(["git", "-C", str(repo), "branch", "delivery"], check=True)
        refs = {"base_ref": "obsolete-base"}
        if not legacy:
            refs["target_ref"] = "delivery"
    project = create_project(workspace, "sample", repo, "python", ["value.py", "test_value.py"], **refs)
    task = create_task(workspace, "sample", "correct-value", "Set the value to 2.")
    config = workspace / "config/python/sample/correct-value.json"
    config.parent.mkdir(parents=True)
    write_doc(config, {"schema_version": 1, "timeout": 60, "tests": ["test_value.py"],
                       "implementation": "value.py"})
    return repo, workspace, project, task


def test_python_real_pytest_with_candidate_resume_and_tamper(tmp_path, monkeypatch):
    repo, workspace, project, task = _fixture(tmp_path)
    inputs = (task, workspace, project)
    calls = []

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    def agent(prompt, schema, directory, **options):
        if "required_gates" in schema["properties"]:
            calls.append("plan")
            return record(directory, {"schema_version": 1, "requirement": "Set value to 2",
                                      "required_gates": ["pytest", "independent-review"]})
        calls.append("design")
        return record(directory, {"content": "value = 2\n"})

    def audit(request, directory, **options):
        calls.append("review")
        if calls.count("review") == 1:
            raise ValueError("review service temporarily unavailable")
        assert request["pytest"]["exit_code"] == 0 and "1 passed" in request["log"]
        return record(directory, {"verdict": "approve"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", audit)
    assert software.start_python(*inputs, trusted_local=False)["status"] == "blocked"
    first = software.start_python(*inputs, trusted_local=True)
    assert first["status"] == "blocked", first
    assert calls == ["plan", "design", "review"]
    for worktree in (workspace / "worktrees/sample/correct-value").iterdir():
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", str(worktree)], check=True)
    branches = subprocess.check_output(
        ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/vl"], text=True,
    )
    for branch in branches.splitlines():
        subprocess.run(["git", "-C", str(repo), "branch", "-D", branch], check=True)
    result = software.start_python(*inputs, trusted_local=True, executable="new-agent-session")
    assert result["status"] == "completed", result
    assert calls == ["plan", "design", "review", "review"]
    assert software.start_python(*inputs, trusted_local=True) == result
    archive = task / result["archive"]
    assert len(list(archive.glob("pytest-*.log"))) == 1
    assert (repo / "value.py").read_text(encoding="utf-8") == "value = 1\n"
    assert (Path(read_doc(archive / "pytest.json")["cwd"]) / "value.py").read_text(
        encoding="utf-8",
    ) == "value = 2\n"
    (task / "prompt.md").write_text("Keep value at 2 and verify this new request.", encoding="utf-8")
    sync = sync_runtime(task, workspace, project)
    assert sync["status"] == "stale" and sync["revision"] == result["revision"]
    assert read_doc(archive / "result.json") == result
    changed = software.start_python(*inputs, trusted_local=True)
    assert changed["status"] == "completed" and changed["revision"] == result["revision"] + 1
    assert calls[-3:] == ["plan", "design", "review"]
    archive = task / changed["archive"]
    (archive / read_doc(archive / "pytest.json")["log"]).write_text("changed", encoding="utf-8")
    for _ in range(2):
        assert software.start_python(*inputs, trusted_local=True)["status"] == "blocked"


def test_python_cannot_remove_registered_gate(tmp_path, monkeypatch):
    _, workspace, project, task = _fixture(tmp_path)

    def illegal_plan(prompt, schema, directory, **options):
        directory.mkdir()
        result = {"schema_version": 1, "requirement": "Set value to 2", "required_gates": ["pytest"]}
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    monkeypatch.setattr(software.codex, "run_prompt", illegal_plan)
    result = software.start_python(task, workspace, project, trusted_local=True)
    assert result["status"] == "blocked"
    assert "强制门禁" in result["reason"]


@pytest.mark.parametrize("legacy", [False, True])
def test_integrated_result_survives_workspace_cleanup_and_fresh_acceptance(tmp_path, monkeypatch, capsys, legacy):
    repo, workspace, project, task = _fixture(tmp_path, separate_target=True, legacy=legacy)
    calls = []
    review_targets = []

    def git(*argv):
        return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()

    def task_command(action, *args, code=0):
        monkeypatch.setattr(sys, "argv", ["verilantern", "task", action, "sample", task.name,
                                          "--workspace", str(workspace), *args])
        assert main() == code
        return capsys.readouterr().out

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    def agent(prompt, schema, directory, **options):
        if "required_gates" in schema["properties"]:
            calls.append("plan")
            return record(directory, {"schema_version": 1, "requirement": "Set value to 2",
                                      "required_gates": ["pytest", "independent-review"]})
        calls.append("design")
        return record(directory, {"content": "value = 2\n"})

    def audit(request, directory, **options):
        calls.append("review")
        review_targets.append(request["git"]["target_ref"])
        assert request["pytest"]["passed"] == 1
        return record(directory, {"verdict": "approve"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", audit)
    if not legacy:
        git("branch", "-D", "obsolete-base")
    assert load_project(workspace, "sample") == project
    accepted = software.start_python(task, workspace, project, trusted_local=True)
    assert accepted["status"] == "completed", accepted
    denied = software.integrate_python(task, workspace, project, authorized=False)
    assert denied["status"] == "blocked"
    candidate = accepted["git"]["commit"]
    if legacy:
        assert accepted["integration_status"] == "not_requested"
        archive = task / accepted["archive"]
        registration = workspace / "projects/sample/project.yaml"
        originals = {path: path.read_bytes() for path in (
            registration, task / "software/latest.json",
            *(archive / name for name in ("result.json", "receipt.json", "inputs.json", "pytest.json", "review.json")),
        )}
        monkeypatch.setattr(sys, "argv", ["verilantern", "project", "migrate-target", "sample",
                                         "--workspace", str(workspace), "--target-ref", "delivery"])
        assert main() == 0
        assert json.loads(capsys.readouterr().out)["target_ref"] == "refs/heads/delivery"
        assert load_project(workspace, "sample") == project
        refs = git("show-ref")
        blocked = json.loads(task_command("integrate", "--record-existing", code=3))
        assert blocked == {"status": "blocked", "reason": "target_does_not_contain_verified",
                           "target_ref": "refs/heads/delivery", "actual_target": git("rev-parse", "delivery"),
                           "verified_commit": candidate}
        assert git("show-ref") == refs
        assert not (archive / "delivery.json").exists()
        target_tip = git("commit-tree", accepted["git"]["tree"], "-p", candidate, "-m", "Advance delivery")
        git("branch", "-f", "delivery", target_tip)
        integrated = json.loads(task_command("integrate", "--record-existing"))
        assert integrated["reason"] == "already_contains_verified"
        assert integrated["actual_target"] == git("rev-parse", "delivery") == target_tip
        assert json.loads(task_command("integrate", "--record-existing")) == integrated
        assert {path: path.read_bytes() for path in originals} == originals
        inventory = resources.preview(workspace, project, task, runtime_task_status(task))["resources"]
        git_entries = [item for item in inventory if item["kind"] in ("git-branch", "git-worktree")]
        assert len(git_entries) == 4 and all(item["reclaimable"] for item in git_entries)
    else:
        target_tip = candidate
        conflict = json.loads(task_command("integrate", "--expected-target", "0" * 40, code=3))
        assert conflict["status"] == "conflict" and conflict["reason"] == "target_changed"
        assert git("rev-parse", conflict["archive_ref"]) == candidate
        integrated = json.loads(task_command("integrate"))
    assert integrated["status"] == "merged"
    assert integrated["target_ref"] == "refs/heads/delivery"
    assert git("rev-parse", "delivery") == target_tip
    assert git("rev-parse", integrated["archive_ref"]) == candidate

    for worktree in (workspace / "worktrees/sample/correct-value").iterdir():
        git("worktree", "remove", str(worktree))
    for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads/vl").splitlines():
        git("branch", "-D", branch)
    if legacy:
        git("branch", "-D", "obsolete-base")
        assert load_project(workspace, "sample") == project
    assert git("for-each-ref", "refs/heads/vl") == ""
    assert git("worktree", "list", "--porcelain").count("worktree ") == 1
    result = software.read_python_result(task)
    assert result["integration_status"] == "merged"
    status = json.loads(task_command("status", "--json"))
    assert status["execution"]["status"] == "completed"
    assert status["acceptance"]["verdict"] == "pass"
    assert status["integration"]["archive_ref"] == integrated["archive_ref"]
    assert status["resources"]["status"] == "archived"
    assert candidate in task_command("report")
    assert software.start_python(task, workspace, project, trusted_local=True) == result
    assert calls == ["plan", "design", "review"]
    assert git("worktree", "list", "--porcelain").count("worktree ") == 1

    fresh = json.loads(task_command("start", "--trusted-local", "--fresh"))
    assert fresh["status"] == "completed", fresh
    assert fresh["revision"] == 2 and fresh["integration_status"] == "not_requested"
    assert fresh["git"]["commit"] == target_tip
    assert review_targets == ["obsolete-base" if legacy else "refs/heads/delivery", "refs/heads/delivery"]
    assert calls == ["plan", "design", "review"] * 2
    assert software.read_python_result(task, revision=1) == result
    assert json.loads(task_command("status", "--json", "--revision", "1")) == status
    assert integrated["archive_ref"] in task_command("report", "--revision", "1")


def test_project_target_migration_rejects_invalid_records(tmp_path):
    repo, workspace, project, _ = _fixture(tmp_path, separate_target=True, legacy=True)
    registration = workspace / "projects/sample/project.yaml"
    original = registration.read_bytes()
    sidecar = registration.with_name("target.json")
    git_manager._git(repo, "switch", "--orphan", "unrelated")
    git_manager._git(repo, "commit", "--allow-empty", "-qm", "unrelated")
    with pytest.raises(ValueError, match="基线"):
        migrate_project_target(workspace, "sample", "unrelated")
    assert not sidecar.exists()
    record = migrate_project_target(workspace, "sample", "delivery")
    assert migrate_project_target(workspace, "sample", "refs/heads/delivery") == record
    with pytest.raises(ValueError, match="已登记"):
        migrate_project_target(workspace, "sample", "obsolete-base")
    assert registration.read_bytes() == original
    for changes in ({"schema_version": True}, {"extra": None}, {"project_id": "other"},
                    {"base_commit": "0" * 40}, {"registration_sha256": "0" * 64}, {"target_ref": "delivery"}):
        write_doc(sidecar, {**record, **changes})
        with pytest.raises(ValueError):
            load_project(workspace, "sample")
        with pytest.raises(ValueError):
            git_manager.project_target(project, workspace=workspace)
    write_doc(sidecar, record)
    registration.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="原工程配置不一致"):
        load_project(workspace, "sample")
    registration.write_bytes(original)
    git_manager._git(repo, "branch", "-D", "obsolete-base", "delivery")
    assert load_project(workspace, "sample") == project
    with pytest.raises(ValueError, match="已不存在"):
        software._fresh_source(workspace, project)
    # 未迁移 target.json 的旧版工程在隐式 base_ref 被删除后，--fresh 也必须拒绝回退到旧基线提交。
    sidecar.unlink()
    with pytest.raises(ValueError, match="已不存在"):
        software._fresh_source(workspace, project)


def test_record_existing_requires_python_project(tmp_path, monkeypatch, capsys):
    repo, workspace, _, _ = _fixture(tmp_path)
    create_project(workspace, "chip", repo, "digital_ic", ["value.py"])
    create_task(workspace, "chip", "design")
    monkeypatch.setattr(sys, "argv", ["verilantern", "task", "integrate", "chip", "design",
                                     "--workspace", str(workspace), "--record-existing"])
    assert main() == 2
    assert "--record-existing" in capsys.readouterr().err


def test_record_existing_revalidates_target_on_repeat(tmp_path, monkeypatch):
    repo, workspace, project, task = _fixture(tmp_path, separate_target=True, legacy=True)
    base = project["repository"]["base_commit"]

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    def agent(prompt, schema, directory, **options):
        if "required_gates" in schema["properties"]:
            return record(directory, {"schema_version": 1, "requirement": "Set value to 2",
                                      "required_gates": ["pytest", "independent-review"]})
        return record(directory, {"content": "value = 2\n"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", lambda req, directory, **kw: record(directory, {"verdict": "approve"}))
    accepted = software.start_python(task, workspace, project, trusted_local=True)
    assert accepted["status"] == "completed"
    migrate_project_target(workspace, "sample", "delivery")
    git_manager._git(repo, "update-ref", "refs/heads/delivery", accepted["git"]["commit"])
    first = software.integrate_python(task, workspace, project, authorized=True, record_existing=True)
    assert first["status"] == "merged"
    delivery_path = task / accepted["archive"] / "delivery.json"
    saved_bytes = delivery_path.read_bytes()
    assert software.integrate_python(task, workspace, project, authorized=True, record_existing=True) == first
    # 目标分支回退后，重复补登记必须阻塞并保持原交付回执不变。
    git_manager._git(repo, "update-ref", "refs/heads/delivery", base)
    blocked = software.integrate_python(task, workspace, project, authorized=True, record_existing=True)
    assert blocked["status"] == "blocked" and blocked["reason"] == "target_does_not_contain_verified"
    assert delivery_path.read_bytes() == saved_bytes
    # 目标分支被删除后，重复补登记报错且仍保留原交付回执。
    git_manager._git(repo, "branch", "-D", "delivery")
    with pytest.raises(ValueError, match="已不存在"):
        software.integrate_python(task, workspace, project, authorized=True, record_existing=True)
    assert delivery_path.read_bytes() == saved_bytes


def test_python_resume_restarts_when_pytest_environment_changes(tmp_path, monkeypatch):
    _, workspace, project, task = _fixture(tmp_path)
    calls = []

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    def agent(prompt, schema, directory, **options):
        if "required_gates" in schema["properties"]:
            calls.append("plan")
            return record(directory, {"schema_version": 1, "requirement": "Set value to 2",
                                      "required_gates": ["pytest", "independent-review"]})
        calls.append("design")
        return record(directory, {"content": "value = 2\n"})

    def audit(request, directory, **options):
        calls.append("review")
        if len(calls) == 3:
            raise ValueError("review interrupted")
        return record(directory, {"verdict": "approve"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", audit)
    monkeypatch.setenv("PYTEST_ADDOPTS", "")
    first = software.start_python(task, workspace, project, trusted_local=True)
    assert first["status"] == "blocked" and first["revision"] == 1
    assert calls == ["plan", "design", "review"]
    # 验收环境变量变化时，不得复用旧检查点的 pytest 证据，必须开启新版本重验。
    monkeypatch.setenv("PYTEST_ADDOPTS", "-v")
    second = software.start_python(task, workspace, project, trusted_local=True)
    assert second["status"] == "completed" and second["revision"] == 2
    assert calls == ["plan", "design", "review", "plan", "design", "review"]
    # 已完成但尚未集成的结果在验收环境变量变化后也不得直接复用。
    monkeypatch.setenv("PYTEST_ADDOPTS", "-vv")
    third = software.start_python(task, workspace, project, trusted_local=True)
    assert third["status"] == "completed" and third["revision"] == 3
    assert calls == ["plan", "design", "review"] * 3


def test_fresh_revision_preserves_reclaimability_of_prior_integrated_worktrees(tmp_path, monkeypatch):
    from verilantern.core import resources
    from verilantern.core.task_status import runtime_task_status

    _, workspace, project, task = _fixture(tmp_path, separate_target=True)

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    def agent(prompt, schema, directory, **options):
        if "required_gates" in schema["properties"]:
            return record(directory, {"schema_version": 1, "requirement": "Set value to 2",
                                      "required_gates": ["pytest", "independent-review"]})
        return record(directory, {"content": "value = 2\n"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", lambda req, directory, **kw: record(directory, {"verdict": "approve"}))
    first = software.start_python(task, workspace, project, trusted_local=True)
    assert first["status"] == "completed"
    integrated = software.integrate_python(task, workspace, project, authorized=True)
    assert integrated["status"] == "merged"
    first_branch = f"refs/heads/{first['candidate_branch']}"
    # 不清理第 1 轮工作树，直接启动 --fresh 第 2 轮（尚未集成）。
    second = software.start_python(task, workspace, project, trusted_local=True, fresh=True)
    assert second["status"] == "completed" and second["revision"] == 2 and second["integration_status"] == "not_requested"
    second_branch = f"refs/heads/{second['candidate_branch']}"
    items = {item["path"]: item for item in resources.preview(workspace, project, task, runtime_task_status(task))["resources"]}
    assert items[first_branch]["reclaimable"]
    assert not items[second_branch]["reclaimable"]
    # 中断中的 --fresh 尝试在目标分支被删除后，无论 --fresh 还是常规 task resume 都必须校验目标存在。
    latest_path = task / "software/latest.json"
    write_doc(latest_path, {**read_doc(latest_path), "status": "interrupted"})
    git_manager._git(Path(project["repository"]["path"]), "branch", "-D", "delivery")
    blocked = software.start_python(task, workspace, project, trusted_local=True, fresh=True)
    assert blocked["status"] == "blocked" and "已不存在" in blocked["reason"]
    resumed = software.start_python(task, workspace, project, trusted_local=True, fresh=False)
    assert resumed["status"] == "blocked" and "已不存在" in resumed["reason"]
    # 即使验收环境变量同时变化，常规 task resume 也必须保留 fresh 语义并拒绝缺失的交付目标。
    monkeypatch.setenv("PYTEST_ADDOPTS", "-v")
    resumed_env = software.start_python(task, workspace, project, trusted_local=True, fresh=False)
    assert resumed_env["status"] == "blocked" and "已不存在" in resumed_env["reason"]
    # 缺少 pytest 元数据时应返回 blocked 而非抛出 PackageNotFoundError。
    def missing_pytest(_name):
        raise software.PackageNotFoundError("pytest")

    monkeypatch.setattr(software, "version", missing_pytest)
    missing = software.start_python(task, workspace, project, trusted_local=True)
    assert missing["status"] == "blocked" and "pytest" in missing["reason"]
