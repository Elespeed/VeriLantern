import shutil
from pathlib import Path

from verilantern.core import engine
from verilantern.core.incremental import impact_managed_plan, reusable, sync_task
from verilantern.core.storage import read_doc, write_doc, write_text


def _lock(_project):
    from contextlib import nullcontext
    return nullcontext()


def test_sync_marks_tampered_evidence_and_dependents_stale(tmp_path, monkeypatch):
    root = tmp_path / "task"
    root.mkdir()
    from verilantern.core.storage import write_doc
    write_doc(root / "state.json", {"schema_version": 1, "task_id": root.name,
                                    "revision": 0, "status": "created", "nodes": {}})
    write_text(root / "prompt.md", "审核计数器复位")
    project = {"id": "project", "domain": "digital_ic"}
    monkeypatch.setattr(engine, "repo_lock", _lock)
    assert engine.run_task(root, project)["status"] == "completed"
    state = read_doc(root / "state.json")
    assert reusable(root, state, engine._frozen(root, state, project)[2][0])
    artifact = Path(state["nodes"]["intake"]["artifact"])
    write_text(root / artifact, "tampered")
    result = sync_task(root, project)
    assert result["stale_nodes"] == ["intake", "review"]
    updated = read_doc(root / "state.json")
    assert updated["nodes"]["intake"]["evidence"] == state["nodes"]["intake"]["evidence"]
    assert updated["nodes"]["review"]["status"] == "stale"
    assert not reusable(root, updated, engine._frozen(root, updated, project)[2][0])


def test_sync_marks_all_nodes_stale_when_prompt_drifts(tmp_path, monkeypatch):
    root = tmp_path / "task"
    root.mkdir()
    from verilantern.core.storage import write_doc
    write_doc(root / "state.json", {"schema_version": 1, "task_id": root.name,
                                    "revision": 0, "status": "created", "nodes": {}})
    write_text(root / "prompt.md", "审核计数器复位")
    project = {"id": "project", "domain": "digital_ic"}
    monkeypatch.setattr(engine, "repo_lock", _lock)
    engine.run_task(root, project)
    write_text(root / "prompt.md", "新的目标")
    result = sync_task(root, project)
    assert result["status"] == "stale"
    assert result["stale_nodes"] == ["intake", "review"]


def test_real_managed_v1_p4_change_impacts_p5_to_p7_without_writes(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    source = repo / ".verilantern/managed/projects/verilantern/projects/v1"
    project = tmp_path / "v1"
    shutil.copytree(source, project)
    state_files = {path: path.read_bytes() for path in project.glob("tasks/*/state.json")}
    p4 = project / "tasks/p4/task.yaml"
    definition = read_doc(p4)
    definition["exit_criteria"] = ["交付接口新增可核查的失败原因字段。"]
    write_doc(p4, definition)
    result = impact_managed_plan(project, "p4")
    assert result["impacted_tasks"] == ["p5", "p6", "p7"]
    assert result["requires_reacceptance"] == ["p4", "p5", "p6", "p7"]
    assert result["historical_state_writes"] == []
    assert all(path.read_bytes() == previous for path, previous in state_files.items())


def test_format_only_prompt_change_has_archived_proof_and_keeps_reuse(tmp_path, monkeypatch):
    root = tmp_path / "task"
    root.mkdir()
    from verilantern.core.storage import write_doc
    write_doc(root / "state.json", {"schema_version": 1, "task_id": root.name,
                                    "revision": 0, "status": "created", "nodes": {}})
    write_text(root / "prompt.md", "审核计数器复位\n")
    project = {"id": "project", "domain": "digital_ic"}
    monkeypatch.setattr(engine, "repo_lock", _lock)
    engine.run_task(root, project)
    state = read_doc(root / "state.json")
    original = (root / "prompt.md").read_bytes()
    (root / "prompt.md").write_bytes(b"\xef\xbb\xbf" + original.replace(b"\n", b"\r\n"))
    result = sync_task(root, project)
    assert result["stale_nodes"] == []
    updated = read_doc(root / "state.json")
    proof = updated["sync"]["format_only_proof"]
    assert read_doc(root / proof["archive"] / "proof.json")["kind"] == "prompt-format-only"
    assert (root / state["nodes"]["intake"]["evidence"]).is_file()
    assert engine.run_task(root, project)["status"] == "completed"
    proof_file = root / proof["archive"] / "current-prompt.md"
    proof_file.write_bytes(b"tampered")
    assert engine.run_task(root, project)["status"] == "blocked"
