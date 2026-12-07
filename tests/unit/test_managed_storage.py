from verilantern.core import storage


def test_managed_task_creation_is_separate_from_runtime(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    workspace = storage.init_workspace(tmp_path / "runtime")
    root = storage.init_managed(repo)
    assert root == repo / ".verilantern" / "managed"
    assert storage.resolve_workspace(workspace) == workspace
    assert not (root / "workspace.yaml").exists()

    project = storage.create_managed_project(repo, "demo")
    assert storage.managed_manifest(repo)["projects"] == {"demo": "projects/demo/project.yaml"}
    template = storage.create_managed_task(repo, "demo", "prior", title="草稿模板")
    assert (template / "prompt.md").read_text(encoding="utf-8") == storage.DRAFT_PROMPT
    task = storage.create_managed_task(
        repo, "demo", "draft", title="草稿", prompt="原始需求文本",
        depends_on=["prior"], objectives=["实现"], exit_criteria=["验收"],
    )
    assert task == project / "tasks" / "draft"
    assert (task / "prompt.md").read_text(encoding="utf-8") == "原始需求文本"
    assert storage.read_doc(task / "task.yaml")["depends_on"] == ["prior"]
    assert storage.read_doc(task / "state.json")["status"] == "draft"
    assert {path.name for path in task.iterdir()} == {"prompt.md", "task.yaml", "state.json"}
