import subprocess

import pytest

from verilantern.core import git_manager as git
from verilantern.core.storage import create_project, init_workspace, repo_lock


def command(repo, *argv):
    return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    command(repo, "init", "-q")
    command(repo, "config", "user.name", "Test")
    command(repo, "config", "user.email", "test@example.invalid")
    (repo / "src").mkdir()
    (repo / "src" / "oracle.txt").write_text("frozen\n", encoding="utf-8")
    (repo / "src" / "[a].txt").write_text("before\n", encoding="utf-8")
    command(repo, "add", ".")
    command(repo, "commit", "-qm", "base")
    ws = init_workspace(tmp_path / "workspace")
    return ws, create_project(ws, "demo", repo, "digital_ic", ["src"]), repo


def test_create_isolated_and_idempotent(project, monkeypatch):
    ws, config, repo = project
    marker = repo / "post-checkout-ran"
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n", encoding="utf-8")
    hook.chmod(0o755)
    (repo / "src" / "[a].txt").write_text("user's edit", encoding="utf-8")
    with repo_lock(config):
        with monkeypatch.context() as local:
            local.setenv("GIT_DIR", str(ws / "unexpected.git"))
            local.setenv("GIT_WORK_TREE", str(repo))
            worktree = git.create_integration(ws, config, "one")
        assert git.create_integration(ws, config, "one") == worktree
    git.assert_clean(worktree)
    assert git.revision(worktree)["commit"] == config["repository"]["base_commit"]
    assert (worktree / "src" / "[a].txt").read_text(encoding="utf-8") == "before\n"
    assert (repo / "src" / "[a].txt").read_text(encoding="utf-8") == "user's edit"
    assert not marker.exists()


def test_candidate_stages_literal_paths_only(project):
    ws, config, repo = project
    with repo_lock(config):
        root = git.create_integration(ws, config, "one")
        base = git.revision(root)["commit"]
        (root / "src" / "[a].txt").write_text("after\n", encoding="utf-8")
        candidate = git.commit_candidate(root, config, ["src/[a].txt"],
                                         "fix(demo): change candidate", expected_head=base)
    git.assert_clean(root)
    assert candidate != base
    assert command(root, "diff-tree", "-r", "--name-only", "--no-commit-id", candidate) == "src/[a].txt"
    assert command(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "[a].txt").read_text(encoding="utf-8") == "before\n"


@pytest.mark.parametrize(("name", "selected", "frozen"), [
    ("extra.txt", ["src/[a].txt", "extra.txt"], []),
    ("src/oracle.txt", ["src/[a].txt", "src/oracle.txt"], ["src/oracle.txt"]),
    ("src/other.txt", ["src/[a].txt"], []),
])
def test_candidate_rejects_scope_frozen_and_implicit_paths(project, name, selected, frozen):
    ws, config, _ = project
    with repo_lock(config):
        root = git.create_integration(ws, config, "one")
        base = git.revision(root)["commit"]
        (root / "src" / "[a].txt").write_text("after", encoding="utf-8")
        (root / name).write_text("other", encoding="utf-8")
        with pytest.raises(ValueError, match="路径"):
            git.commit_candidate(root, config, selected, "fix(demo): change",
                                 expected_head=base, frozen_paths=frozen)
    assert git.revision(root)["commit"] == base
    assert command(root, "diff", "--cached", "--name-only") == ""


def test_candidate_reconciles_commit_after_ref_update(project, monkeypatch):
    ws, config, _ = project
    with repo_lock(config):
        root = git.create_integration(ws, config, "one")
        base = git.revision(root)["commit"]
        (root / "src" / "[a].txt").write_text("after", encoding="utf-8")
        fn = git._git

        def crash_before_refresh(repo, *argv, env_overrides=None):
            if argv[0] == "read-tree" and env_overrides is None:
                raise ValueError("stop before index refresh")
            return fn(repo, *argv, env_overrides=env_overrides)

        with monkeypatch.context() as local:
            local.setattr(git, "_git", crash_before_refresh)
            with pytest.raises(ValueError, match="stop before index refresh"):
                git.commit_candidate(root, config, ["src/[a].txt"], "fix(demo): change",
                                     expected_head=base)
        committed = git.revision(root)["commit"]
        assert committed != base
        assert git.commit_candidate(root, config, ["src/[a].txt"], "fix(demo): change",
                                    expected_head=base) == committed
        git.assert_clean(root)


def test_applied_git_filter_fails_without_starting_external_command(project):
    ws, config, repo = project
    (repo / ".gitattributes").write_text("src/*.txt filter=foreign\n", encoding="utf-8")
    command(repo, "add", ".gitattributes")
    command(repo, "commit", "-qm", "add filter attributes")
    config["repository"]["base_commit"] = command(repo, "rev-parse", "HEAD")
    marker = repo / "foreign-filter-ran"
    command(repo, "config", "filter.foreign.smudge", f"touch '{marker.as_posix()}'; cat")
    with repo_lock(config), pytest.raises(ValueError, match="smudge filter '?foreign'? failed"):
        git.create_integration(ws, config, "filter")
    assert not marker.exists()


def test_clean_rejects_paths_hidden_from_status(project):
    ws, config, _ = project
    with repo_lock(config):
        root = git.create_integration(ws, config, "one")
        command(root, "update-index", "--assume-unchanged", "--", "src/oracle.txt")
        (root / "src" / "oracle.txt").write_text("hidden", encoding="utf-8")
        with pytest.raises(ValueError, match="假定未修改"):
            git.assert_clean(root)
