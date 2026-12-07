import subprocess
from pathlib import Path

from verilantern.core.incremental import sync_runtime
from verilantern.core.storage import create_project, create_task, init_workspace, read_doc, write_doc
from verilantern.domains import software


def _fixture(tmp_path):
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
    project = create_project(workspace, "sample", repo, "python", ["value.py", "test_value.py"])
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
    result = software.start_python(*inputs, trusted_local=True)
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
