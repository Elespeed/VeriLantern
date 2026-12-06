from pathlib import Path

import pytest

from verilantern.core import engine
from verilantern.core.storage import read_doc, write_doc, write_text


@pytest.fixture
def task(tmp_path, monkeypatch):
    root = tmp_path / "task"
    root.mkdir()
    write_doc(root / "state.json", {"schema_version": 1, "task_id": root.name,
                                   "revision": 0, "status": "created", "nodes": {}})
    write_text(root / "prompt.md", "审核计数器复位")
    monkeypatch.setattr(engine, "repo_lock", _mock_lock)
    return root, {"id": "project", "domain": "digital_ic"}


def _mock_lock(_project):
    from contextlib import nullcontext
    return nullcontext()


def test_immutable_results_and_explicit_replan(task):
    root, project = task
    first = engine.run_task(root, project)
    assert first["status"] == "completed"
    assert first["source"] == "mock"
    assert engine.run_task(root, project) == first
    state = read_doc(root / "state.json")
    write_text(root / "prompt.md", "改为审核计数器溢出")
    assert engine.run_task(root, project)["status"] == "blocked"
    assert (root / state["result_ref"]).is_file()
    engine.plan_task(root, project, replan=True)
    second = engine.run_task(root, project)
    assert second["plan_revision"] == 2
    assert second["status"] == "completed"
    assert second["evidence_refs"] != first["evidence_refs"]


def test_tampered_artifact_blocks_reuse(task):
    root, project = task
    assert engine.run_task(root, project)["status"] == "completed"
    state = read_doc(root / "state.json")
    write_text(root / Path(state["nodes"]["intake"]["artifact"]), '{"source":"real"}')
    outcome = engine.run_task(root, project)
    assert outcome["status"] == "blocked"
    assert engine.run_task(root, project) == outcome


def test_structured_evidence_gate_checks_prompt(task, monkeypatch):
    root, project = task
    submit = engine.fake.submit

    def wrong_artifact(node, attempt, prompt):
        candidate = submit(node, attempt, prompt)
        candidate["artifact_text"] = candidate["artifact_text"].replace(
            engine._sha(prompt.encode()), "0" * 64
        )
        return candidate

    monkeypatch.setattr(engine.fake, "submit", wrong_artifact)
    outcome = engine.run_task(root, project)
    assert outcome["status"] == "blocked"
    assert outcome["evidence_refs"] == []
    assert read_doc(root / "state.json")["nodes"]["review"]["status"] == "pending"
