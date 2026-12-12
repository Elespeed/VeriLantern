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


def test_nested_managed_project_and_task_registration(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    root_project = storage.create_managed_project(repo, "root", title="总项目")
    child = storage.create_managed_project(repo, "sub", title="子项目", parent_id="root", scope="子范围")
    grandchild = storage.create_managed_project(repo, "leaf", title="叶子项目", parent_id="sub")
    assert child == root_project / "projects" / "sub"
    assert grandchild == child / "projects" / "leaf"
    assert storage.read_doc(root_project / "project.yaml")["projects"] == ["projects/sub/project.yaml"]
    assert storage.read_doc(child / "project.yaml")["parent_id"] == "root"
    assert storage.read_doc(child / "project.yaml")["projects"] == ["projects/leaf/project.yaml"]
    assert storage.managed_manifest(repo)["projects"]["leaf"] == "projects/root/projects/sub/projects/leaf/project.yaml"
    storage.create_managed_task(repo, "leaf", "t1", title="任务1")
    assert storage.read_doc(grandchild / "project.yaml")["tasks"] == ["tasks/t1/task.yaml"]
