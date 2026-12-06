import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from verilantern.core import storage


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def registered(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "rtl").mkdir()
    (repo / "rtl" / "source.sv").write_text("module top; endmodule", encoding="utf-8")
    git(repo, "add", "rtl")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "initial")
    ws = storage.init_workspace(tmp_path / "workspace")
    project = storage.create_project(ws, "demo", repo, "digital_ic", ["rtl"])
    return ws, repo, project


def test_workspace_precedence_and_editable_template(tmp_path, monkeypatch, registered):
    ws, repo, project = registered
    second = storage.init_workspace(tmp_path / "another")
    monkeypatch.setenv("VERILANTERN_WORKSPACE", str(second))
    monkeypatch.chdir(ws / "config")
    assert storage.resolve_workspace(ws) == ws
    assert storage.resolve_workspace() == second
    monkeypatch.delenv("VERILANTERN_WORKSPACE")
    assert storage.resolve_workspace() == ws
    with pytest.raises(ValueError):
        storage.resolve_workspace(tmp_path)
    assert storage.load_project(ws, "demo") == project
    assert project["repository"]["base_commit"] == git(repo, "rev-parse", "HEAD")
    task = storage.create_task(ws, "demo", "my-task", None)
    assert task == storage.task_path(ws, "demo", "my-task")
    assert (task / "prompt.md").read_text(encoding="utf-8").strip()
    assert storage.read_doc(task / "state.json") == {
        "schema_version": 1, "task_id": "my-task", "revision": 0, "status": "created", "nodes": {},
    }
    with pytest.raises(ValueError):
        storage.create_task(ws, "demo", "blank", "   ")
    with pytest.raises(ValueError):
        storage.create_task(ws, "demo", "my-task", "overwrite")


@pytest.mark.parametrize("value", ["../bad", "/abs", "C:drive", ".git/config", r"nested\x", "nul.txt", "data:x"])
def test_scope_boundary(tmp_path, value):
    with pytest.raises(ValueError):
        storage.safe_path(tmp_path, value)


def test_link_boundary(tmp_path):
    directory = tmp_path / "real"
    directory.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(directory, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(directory)], check=True)
    with pytest.raises(ValueError):
        storage.safe_path(tmp_path, "link/missing")
    with pytest.raises(ValueError):
        storage.safe_path(link, "missing")


@pytest.mark.parametrize(("suffix", "contents"), [
    (".json", '{"env":{"id":1,"id":2}}'),
    (".yaml", "outer:\n  x: 1\n  x: 2\n"),
    (".yaml", "base: &b {}\ncopy: *b\n"),
    (".yaml", "key: !!python/name:os.system\n"),
])
def test_invalid_document(tmp_path, suffix, contents):
    path = tmp_path / ("spec" + suffix)
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError):
        storage.read_doc(path)


def test_atomic_write_preserves_original(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    storage.write_doc(path, {"schema_version": 1, "revision": 1})
    def fail(*args):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        storage.write_doc(path, {"schema_version": 1, "revision": 2})
    assert storage.read_doc(path)["revision"] == 1
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_registration_and_tampered_project(registered):
    ws, repo, project = registered
    for kwargs in ({"id": "../bad"}, {"scopes": []}, {"base_ref": "--all"}, {"scopes": ["../../bad"]}):
        options = {"id": "new", "repo": repo, "domain": "digital_ic", "scopes": ["rtl"]}
        options.update(kwargs)
        with pytest.raises(ValueError):
            storage.create_project(ws, **options)
    project["repository"]["common_dir"] = str(ws)
    storage.write_doc(ws / "projects/demo/project.yaml", project)
    with pytest.raises(ValueError):
        storage.load_project(ws, "demo")


def test_concurrent_creation_publishes_one_task(registered):
    ws, _, _ = registered
    def create(prompt):
        try:
            storage.create_task(ws, "demo", "unique", prompt)
        except (ValueError, BlockingIOError):
            return None
        return prompt
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, ["first", "second"]))
    winners = [prompt for prompt in results if prompt]
    assert len(winners) == 1
    task = storage.task_path(ws, "demo", "unique")
    assert (task / "prompt.md").read_text(encoding="utf-8") == winners[0]
    assert not list(task.parent.glob(".vl-new-*"))


def test_shared_repo_and_process_locks(tmp_path, registered):
    ws, repo, project = registered
    checkout = tmp_path / "checkout"
    git(repo, "worktree", "add", "--detach", str(checkout))
    second = storage.create_project(ws, "second", checkout, "digital_ic", ["."])
    assert project["repository"]["common_dir"] == second["repository"]["common_dir"]
    with storage.repo_lock(project), pytest.raises(BlockingIOError):
        with storage.repo_lock(second):
            pytest.fail("overlapping writer")
    task = storage.create_task(ws, "demo", "verify", "Verify counter")
    child = (
        "import sys\nfrom verilantern.core.storage import task_lock\n"
        "try:\n with task_lock(sys.argv[1]): pass\nexcept BlockingIOError: sys.exit(7)\n"
    )
    env = dict(os.environ, PYTHONPATH=str(Path(storage.__file__).resolve().parents[2]))
    args = [sys.executable, "-c", child, str(task)]
    with storage.task_lock(task):
        assert subprocess.run(args, env=env).returncode == 7
    assert subprocess.run(args, env=env).returncode == 0
