import json
import subprocess
import sys
from pathlib import Path

from verilantern.core.incremental import sync_runtime
from verilantern.core.storage import create_project, create_task, init_workspace, load_project, read_doc, write_doc
from verilantern.domains import software
from verilantern.cli import main


def _fixture(tmp_path, *, separate_target=False):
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
        refs = {"base_ref": "obsolete-base", "target_ref": "delivery"}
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


def test_integrated_result_survives_workspace_cleanup_and_fresh_acceptance(tmp_path, monkeypatch, capsys):
    repo, workspace, project, task = _fixture(tmp_path, separate_target=True)
    calls = []

    def git(*argv):
        return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()

    def task_command(action, *args):
        monkeypatch.setattr(sys, "argv", ["verilantern", "task", action, "sample", task.name,
                                          "--workspace", str(workspace), *args])
        assert main() == 0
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
        assert request["pytest"]["passed"] == 1
        return record(directory, {"verdict": "approve"})

    monkeypatch.setattr(software.codex, "run_prompt", agent)
    monkeypatch.setattr(software.review, "review", audit)
    git("branch", "-D", "obsolete-base")
    assert load_project(workspace, "sample") == project
    accepted = software.start_python(task, workspace, project, trusted_local=True)
    assert accepted["status"] == "completed", accepted
    denied = software.integrate_python(task, workspace, project, authorized=False)
    assert denied["status"] == "blocked"
    integrated = json.loads(task_command("integrate"))
    candidate = accepted["git"]["commit"]
    assert integrated["status"] == "merged"
    assert integrated["target_ref"] == "refs/heads/delivery"
    assert git("rev-parse", "delivery") == git("rev-parse", integrated["archive_ref"]) == candidate

    for worktree in (workspace / "worktrees/sample/correct-value").iterdir():
        git("worktree", "remove", str(worktree))
    for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads/vl").splitlines():
        git("branch", "-D", branch)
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

    fresh = software.start_python(task, workspace, project, trusted_local=True, fresh=True)
    assert fresh["status"] == "completed", fresh
    assert fresh["revision"] == 2 and fresh["integration_status"] == "not_requested"
    assert fresh["git"]["commit"] == candidate
    assert calls == ["plan", "design", "review"] * 2
    assert software.read_python_result(task, revision=1) == result
    assert json.loads(task_command("status", "--json", "--revision", "1")) == status
    assert integrated["archive_ref"] in task_command("report", "--revision", "1")
