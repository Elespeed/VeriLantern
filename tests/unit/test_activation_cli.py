import json
import subprocess
import sys

from verilantern.cli import _parser, main


def test_unified_lifecycle_commands_parse():
    parser = _parser()
    assert parser.parse_args(["workspace", "init", "./ws"]).action == "init"
    assert parser.parse_args(["workspace", "doctor", "./ws"]).action == "doctor"
    assert parser.parse_args(["task", "sync", "p", "t"]).action == "sync"
    start = parser.parse_args(["task", "start", "p", "t", "--trusted-local"])
    assert start.action == "start"
    assert start.trusted_local


def test_top_level_workspace_lifecycle(tmp_path, monkeypatch, capsys):
    root = tmp_path / "workspace"
    monkeypatch.setattr("sys.argv", ["verilantern", "init", str(root)])
    assert main() == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["verilantern", "doctor", str(root)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    monkeypatch.setattr("sys.argv", ["verilantern", "status", str(root)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["projects"] == []


def test_task_start_uses_registered_python_and_real_pytest(tmp_path, monkeypatch, capsys):
    import pytest
    from verilantern.core.doc_bridge import bind_task, link_runtime_result, resolve_runtime_task
    from verilantern.core.storage import create_project, create_task, init_workspace, write_doc
    from verilantern.core.storage import create_managed_task, managed_root, read_doc
    from verilantern.domains import software

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "value.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "test_value.py").write_text("from value import value\ndef test_value(): assert value == 1\n", encoding="utf-8")
    for argv in (["init", "-q"], ["config", "user.name", "Test"], ["config", "user.email", "x@y.invalid"],
                 ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    workspace = init_workspace(tmp_path / "workspace")
    create_project(workspace, "sample", repo, "python", ["value.py", "test_value.py"])
    create_task(workspace, "sample", "check")
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setattr("sys.argv", ["verilantern", "project", "create-managed", "documentation", "--repo", str(repo)])
    assert main() == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["verilantern", "task", "create", "documentation", "check", "--repo", str(repo)])
    assert main() == 0
    capsys.readouterr()
    requirement = tmp_path / "requirement.md"
    requirement.write_text("Check value.", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["verilantern", "task", "edit", "documentation", "check",
                                      "--repo", str(repo), "--prompt-file", str(requirement)])
    assert main() == 0
    capsys.readouterr()
    (workspace / "config/python/sample").mkdir(parents=True)
    write_doc(workspace / "config/python/sample/check.json", {
        "schema_version": 1, "tests": ["test_value.py"], "implementation": None, "timeout": 30,
    })

    def record(directory, result):
        directory.mkdir()
        write_doc(directory / "codex.response.json", result)
        write_doc(directory / "codex.execution.json", {"source": "fixture"})
        return result

    monkeypatch.setattr(software.codex, "run_prompt", lambda prompt, schema, directory, **kw: record(
        directory, {"schema_version": 1, "requirement": "Check value", "required_gates": ["pytest", "independent-review"]}))
    monkeypatch.setattr(software.review, "review", lambda request, directory, **kw: record(directory, {"verdict": "approve"}))
    monkeypatch.setattr("sys.argv", ["verilantern", "task", "bind", "documentation", "check",
                                      "--workspace", str(workspace), "--repo", str(repo),
                                      "--runtime-project", "sample", "--runtime-task", "check"])
    assert main() == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["verilantern", "task", "start", "documentation", "check",
                                      "--workspace", str(workspace), "--repo", str(repo), "--trusted-local"])
    assert main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["acceptance"]["verdict"] == "pass"
    managed = managed_root(repo) / "projects/documentation/tasks"
    binding = read_doc(managed / "check/binding.json")
    assert binding["runtime_result"]["path"].endswith("software/latest.json")
    assert binding["runtime_result"]["evidence"]
    create_task(workspace, "sample", "dependent")
    create_managed_task(repo, "documentation", "dependent", title="Dependent",
                        prompt="Verify the downstream contract.", depends_on=["check"])
    bind_task(repo, "documentation", "dependent", workspace, "sample", "dependent")
    _, _, _, resolved = resolve_runtime_task(repo, "documentation", "dependent", workspace)
    assert resolved["effective_inputs"]["dependency_results"] == {"check": binding["runtime_result"]["sha256"]}
    (managed / "check/spec").mkdir()
    spec = managed / "check/spec/api.md"
    spec.write_text("Change the upstream interface.", encoding="utf-8")
    with pytest.raises(ValueError, match="依赖任务的输入"):
        resolve_runtime_task(repo, "documentation", "dependent", workspace)
    spec.unlink()
    archive = workspace / "projects/sample/tasks/check" / read_doc(
        workspace / "projects/sample/tasks/check/software/latest.json")["archive"]
    receipt = archive / "receipt.json"
    receipt.write_text('{"files":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="哈希不匹配"):
        link_runtime_result(repo, "documentation", "check", workspace,
                            workspace / "projects/sample/tasks/check/software/latest.json")
