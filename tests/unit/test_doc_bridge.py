import subprocess

import pytest

from verilantern.core import doc_bridge, storage


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_binding_sync_and_two_sided_conflict(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "rtl").mkdir()
    (repo / "rtl" / "top.sv").write_text("module top; endmodule", encoding="utf-8")
    _git(repo, "add", "rtl")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "init"], check=True, capture_output=True)
    ws = storage.init_workspace(tmp_path / "runtime")
    storage.create_project(ws, "demo", repo, "digital_ic", ["rtl"])
    runtime = storage.create_task(ws, "demo", "run", "# 任务目标\n\n请填写目标、约束与验收条件。\n")
    root = storage.init_managed(repo)
    managed = root / "projects" / "demo" / "tasks" / "draft"
    managed.mkdir(parents=True)
    (managed / "prompt.md").write_text("原始托管输入\n", encoding="utf-8")
    storage.write_doc(managed / "task.yaml", {"schema_version": 1, "id": "draft", "depends_on": [], "prompt": "prompt.md"})
    storage.write_doc(managed / "state.json", {"schema_version": 1, "status": "planned"})

    doc_bridge.bind_task(repo, "demo", "draft", ws, "demo", "run")
    doc_bridge.sync_binding(repo, "demo", "draft", ws)
    assert (runtime / "prompt.md").read_text(encoding="utf-8") == "原始托管输入\n"
    (managed / "prompt.md").write_text("托管侧修改\n", encoding="utf-8")
    (runtime / "prompt.md").write_text("运行时侧修改\n", encoding="utf-8")
    with pytest.raises(ValueError, match="均已修改"):
        doc_bridge.sync_binding(repo, "demo", "draft", ws)


def test_legacy_completed_task_cannot_bind(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "rtl").mkdir()
    (repo / "rtl" / "top.sv").write_text("module top; endmodule", encoding="utf-8")
    _git(repo, "add", "rtl")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "init"], check=True, capture_output=True)
    ws = storage.init_workspace(tmp_path / "runtime")
    storage.create_project(ws, "demo", repo, "digital_ic", ["rtl"])
    storage.create_task(ws, "demo", "run", "内容")
    root = storage.init_managed(repo)
    managed = root / "projects" / "demo" / "tasks" / "old"
    managed.mkdir(parents=True)
    (managed / "prompt.md").write_text("旧记录", encoding="utf-8")
    storage.write_doc(managed / "task.yaml", {"schema_version": 1, "id": "old", "prompt": "prompt.md"})
    storage.write_doc(managed / "state.json", {"schema_version": 1, "status": "completed"})
    with pytest.raises(ValueError, match="已完成"):
        doc_bridge.bind_task(repo, "demo", "old", ws, "demo", "run")
