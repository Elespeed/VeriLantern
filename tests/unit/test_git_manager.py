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


def _role_candidate(workspace, config, role, base, path, content):
    root = git.create_role_worktree(workspace, config, "one", role, "a001", base_commit=base)
    assert git.revision(root)["commit"] == base
    if content is None:
        (root / path).unlink()
    else:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content, encoding="utf-8")
    commit = git.commit_candidate(root, config, [path], f"feat(demo): {role}", expected_head=base)
    return root, {"role": role, "attempt_id": "a001", "commit": commit, "allowed_paths": [path]}


def test_role_parallel_snapshots_and_ordered_integration(project):
    ws, config, repo = project
    with repo_lock(config):
        integration = git.create_integration(ws, config, "one")
        base = git.revision(integration)["commit"]
        design, d = _role_candidate(ws, config, "design", base, "src/[a].txt", None)
        verification, v = _role_candidate(ws, config, "verification", base, "src/tb.txt", "oracle")
        assert (verification / "src/[a].txt").is_file()
        assert not (design / "src/tb.txt").exists()
        assert not (integration / "src/tb.txt").exists()
        result = git.integrate_candidates(integration, config, "one", [d, v],
                                          base_commit=base, expected_head=base)
        assert git.integrate_candidates(integration, config, "one", [d, v],
                                        base_commit=base, expected_head=base) == result
    assert result["status"] == "integrated"
    assert [item["candidate_commit"] for item in result["applied"]] == [d["commit"], v["commit"]]
    assert git.revision(integration) == {name: result[name] for name in ("commit", "tree")}
    assert not (integration / "src/[a].txt").exists()
    assert (integration / "src/tb.txt").read_text(encoding="utf-8") == "oracle"
    assert command(repo, "rev-parse", "HEAD") == base
    assert not (repo / "src/tb.txt").exists()
    assert git.revision(design)["commit"] == d["commit"]


def test_conflict_does_not_move_integration_or_role_refs(project):
    ws, config, repo = project
    with repo_lock(config):
        integration = git.create_integration(ws, config, "one")
        base = git.revision(integration)["commit"]
        design, d = _role_candidate(ws, config, "design", base, "src/[a].txt", "first")
        verification, v = _role_candidate(ws, config, "verification", base, "src/[a].txt", "second")
        result = git.integrate_candidates(integration, config, "one", [d, v],
                                          base_commit=base, expected_head=base)
        assert git.integrate_candidates(integration, config, "one", [d, v],
                                        base_commit=base, expected_head=base) == result
    assert result["status"] == "conflict"
    assert result["conflicts"] == ["src/[a].txt"]
    assert [item["candidate_commit"] for item in result["candidates"]] == [d["commit"], v["commit"]]
    assert git.revision(integration)["commit"] == base
    assert git.revision(design)["commit"] == d["commit"]
    assert git.revision(verification)["commit"] == v["commit"]
    assert command(repo, "rev-parse", "HEAD") == base


def test_integration_rejects_unbound_commit_and_frozen_path(project):
    ws, config, _ = project
    with repo_lock(config):
        integration = git.create_integration(ws, config, "one")
        base = git.revision(integration)["commit"]
        _, d = _role_candidate(ws, config, "design", base, "src/[a].txt", "candidate")
        with pytest.raises(ValueError, match="角色分支"):
            git.integrate_candidates(integration, config, "one", [{**d, "commit": base}],
                                     base_commit=base, expected_head=base)
        with pytest.raises(ValueError, match="冻结路径"):
            git.integrate_candidates(integration, config, "one", [{**d, "frozen_paths": ["src/[a].txt"]}],
                                     base_commit=base, expected_head=base)
        assert git.revision(integration)["commit"] == base


def test_role_integration_recovers_after_checkout(project, monkeypatch):
    ws, config, _ = project
    with repo_lock(config):
        integration = git.create_integration(ws, config, "one")
        base = git.revision(integration)["commit"]
        _, d = _role_candidate(ws, config, "design", base, "src/[a].txt", "candidate")
        original = git._git

        def refuse_ref_update(root, *argv, **kwargs):
            if argv[0] == "update-ref":
                raise ValueError("interrupt after checkout")
            return original(root, *argv, **kwargs)

        with monkeypatch.context() as local:
            local.setattr(git, "_git", refuse_ref_update)
            with pytest.raises(ValueError, match="interrupt after checkout"):
                git.integrate_candidates(integration, config, "one", [d],
                                         base_commit=base, expected_head=base)
        assert git.revision(integration)["commit"] == base
        assert (integration / "src/[a].txt").read_text(encoding="utf-8") == "candidate"
        result = git.integrate_candidates(integration, config, "one", [d],
                                          base_commit=base, expected_head=base)
    assert result["status"] == "integrated"
    git.assert_clean(integration)


@pytest.fixture
def delivery(project):
    ws, config, repo = project
    base = config["repository"]["base_commit"]
    command(repo, "branch", "delivery", base)
    config["repository"]["base_ref"] = "refs/heads/delivery"
    with repo_lock(config):
        integration = git.create_integration(ws, config, "delivery-task")
        (integration / "src" / "[a].txt").write_text("verified", encoding="utf-8")
        verified = git.commit_candidate(integration, config, ["src/[a].txt"], "fix(demo): verify delivery",
                                        expected_head=base)
        tree = git.revision(integration)["tree"]
    return ws, config, repo, base, {"verified_commit": verified, "verified_tree": tree}


def test_project_delivery_fast_forward_and_repeat(delivery):
    _, config, repo, base, snapshot = delivery
    with repo_lock(config):
        result = git.fast_forward_project(config, expected_target=base, **snapshot)
        assert result["status"] == "merged"
        assert result["reason"] == "fast_forward"
        repeated = git.fast_forward_project(config, expected_target=base, **snapshot)
        assert repeated["status"] == "merged"
        assert repeated["reason"] == "already_contains_verified"
    assert result["merged_commit"] == command(repo, "rev-parse", "refs/heads/delivery")
    assert command(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "[a].txt").read_text(encoding="utf-8") == "before\n"


def test_project_delivery_refuses_other_worktree_checkout(delivery):
    ws, config, repo, base, snapshot = delivery
    checked = ws / "elsewhere"
    command(repo, "worktree", "add", str(checked), "delivery")
    with repo_lock(config):
        result = git.fast_forward_project(config, expected_target=base, **snapshot)
    assert result["status"] == "conflict"
    assert result["reason"] == "target_checked_out"
    assert command(checked, "rev-parse", "HEAD") == base


def test_project_delivery_refuses_changed_or_diverged_target(delivery):
    _, config, repo, base, snapshot = delivery
    command(repo, "commit", "--allow-empty", "-qm", "unrelated")
    unrelated = command(repo, "rev-parse", "HEAD")
    command(repo, "update-ref", "refs/heads/delivery", unrelated, base)
    with repo_lock(config):
        assert git.fast_forward_project(config, expected_target=base, **snapshot)["reason"] == "target_changed"
        assert git.fast_forward_project(config, expected_target=unrelated, **snapshot)["reason"] == "not_fast_forward"
    assert command(repo, "rev-parse", "refs/heads/delivery") == unrelated


def test_project_delivery_validates_tree_and_local_ref(delivery):
    _, config, repo, base, snapshot = delivery
    with repo_lock(config), pytest.raises(ValueError, match="tree"):
        git.fast_forward_project(config, expected_target=base, **{**snapshot, "verified_tree": "0" * 40})
    command(repo, "symbolic-ref", "refs/heads/delivery-alias", "refs/heads/delivery")
    config["repository"]["base_ref"] = "delivery-alias"
    with repo_lock(config), pytest.raises(ValueError, match="符号引用"):
        git.fast_forward_project(config, expected_target=base, **snapshot)
    assert command(repo, "rev-parse", "refs/heads/delivery") == base


def test_project_delivery_compare_and_swap_refuses_race(delivery, monkeypatch):
    _, config, repo, base, snapshot = delivery
    command(repo, "commit", "--allow-empty", "-qm", "racer")
    rival = command(repo, "rev-parse", "HEAD")
    call = git._git

    def race(root, *argv, **kwargs):
        if argv[:3] == ("update-ref", "--no-deref", "refs/heads/delivery"):
            command(repo, "update-ref", "refs/heads/delivery", rival, base)
        return call(root, *argv, **kwargs)

    monkeypatch.setattr(git, "_git", race)
    with repo_lock(config):
        result = git.fast_forward_project(config, expected_target=base, **snapshot)
    assert result["status"] == "conflict"
    assert result["actual_target"] == rival
    assert command(repo, "rev-parse", "refs/heads/delivery") == rival


def test_project_delivery_ignores_git_replacement_objects(delivery):
    _, config, repo, base, snapshot = delivery
    command(repo, "replace", snapshot["verified_commit"], base)
    apparent_tree = command(repo, "rev-parse", f"{snapshot['verified_commit']}^{{tree}}")
    assert apparent_tree != snapshot["verified_tree"]
    with repo_lock(config), pytest.raises(ValueError, match="tree"):
        git.fast_forward_project(config, expected_target=base, **{**snapshot, "verified_tree": apparent_tree})
    assert command(repo, "rev-parse", "refs/heads/delivery") == base
