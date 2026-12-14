"""覆盖候选策略、本地授权及其仓库隔离边界。"""

from __future__ import annotations

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from verilantern.core import policy, storage


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "--quiet")
    (tmp_path / ".gitignore").write_text(".verilantern/local/\n", encoding="utf-8")
    return tmp_path


def _write_policy(repo, rel, content):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _codes(resolved):
    return {entry["code"] for entry in resolved["violations"]}


def test_default_policy(repo):
    resolved = policy.resolve_effective_policy(repo)
    assert resolved["healthy"] is True
    assert resolved["effective_grants"] == dict.fromkeys(policy.POLICY_ACTIONS, False)
    assert resolved["protected_branches"] == ["main", "master"]
    assert resolved["defaults"] == {
        "default_remote": "origin",
        "default_verification_tier": "l2",
        "default_verification_mode": "fast",
        "issue_title_prefix": "[VL][DELIVERY]",
        "require_clean_source_on_verify": True,
        "max_publish_files": None,
    }
    assert len(resolved["repo_fingerprint"]) == 64
    assert not resolved["violations"]
    assert not (repo / ".verilantern").exists()
    assert policy.is_branch_protected(repo, "refs/heads/main")
    assert not policy.is_branch_protected(repo, "feature/main")


def test_grant_and_revoke_persist_with_audit_history(repo):
    actions = ("execution", "branch_publication", "issue_delivery")
    granted = policy.grant_trusted_policy(
        str(repo), grants=dict.fromkeys(actions, True), actor="测试用户", reason="交付授权",
        protected_branches=("refs/heads/stable",),
    )
    path = repo / policy.TRUSTED_POLICY_REL
    assert storage.read_doc(path) == granted
    assert _git(repo, "check-ignore", policy.TRUSTED_POLICY_REL) == policy.TRUSTED_POLICY_REL
    for key, value in policy.repo_identity_fingerprint(repo).items():
        assert granted[key] == value
    effective = policy.resolve_effective_policy(repo)
    assert effective["healthy"]
    assert effective["protected_branches"] == ["main", "master", "stable"]
    assert {key for key, value in effective["effective_grants"].items() if value} == set(actions)
    assert policy.is_action_authorized(repo, "execution") == (True, "trusted_repo_policy")

    policy.revoke_trusted_policy(repo, actions=["execution"], actor="测试用户", reason="暂停执行")
    assert not policy.load_trusted_policy(repo)["grants"]["execution"]
    assert policy.load_trusted_policy(repo)["grants"]["branch_publication"]

    revoked = policy.revoke_trusted_policy(repo, actor="负责人")
    assert not any(revoked["grants"].values())
    assert revoked["policy_constraints"]["protected_branches"] == ["stable"]
    history = storage.read_doc(path)["audit_history"]
    assert [entry["operation"] for entry in history] == ["grant", "revoke", "revoke"]
    assert history[0]["actor"] == "测试用户"
    assert history[1]["reason"] == "暂停执行"
    assert history[1]["grants"] == {"execution": {"before": True, "after": False}}
    assert history[2]["grants"]["issue_delivery"] == {"before": True, "after": False}
    assert all(entry["timestamp"].endswith("+00:00") for entry in history)


def test_candidate_defaults_and_recursive_escalation_detection(repo):
    _write_policy(repo, policy.CANDIDATE_POLICY_REL, """schema_version: 1
default_remote: upstream
default_verification_tier: l3
issue_title_prefix: "[验证]"
require_clean_source_on_verify: false
max_publish_files: 9
protected_branches: [release, refs/heads/stable]
grants: {branch_publication: true}
allow_main_integration: true
force_push: false
policy:
  permissions: {execution: true, bypass_gates: true}
extra:
  - auth: {allow_issue_publish: true}
""")
    resolved = policy.resolve_effective_policy(repo)
    assert resolved["defaults"] == {
        "default_remote": "upstream", "default_verification_tier": "l3",
        "default_verification_mode": "fast",
        "issue_title_prefix": "[验证]", "require_clean_source_on_verify": False,
        "max_publish_files": 9,
    }
    assert resolved["protected_branches"] == ["main", "master", "release", "stable"]
    assert not resolved["healthy"]
    assert not any(resolved["effective_grants"].values())
    assert {entry["path"] for entry in resolved["escalation_attempts"]} == {
        "grants", "allow_main_integration", "force_push", "policy", "policy.permissions",
        "policy.permissions.bypass_gates", "extra.0.auth.allow_issue_publish",
    }
    assert resolved["violations"] == resolved["escalation_attempts"]
    candidate = resolved["candidate_policy"]
    assert not {"grants", "force_push", "policy", "extra"} & candidate.keys()
    assert "policy.permissions.bypass_gates" in policy.format_policy_text(resolved)


def test_grant_persists_and_audits_branch_prefixes(repo):
    policy.grant_trusted_policy(
        repo, grants={"branch_publication": True}, actor="owner",
        allowed_branch_prefixes=("refs/heads/feature/", "fix/"),
    )
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    trusted = policy.resolve_effective_policy(repo)["trusted_policy"]
    assert trusted["policy_constraints"]["allowed_branch_prefixes"] == ["feature/", "fix/"]
    assert trusted["audit_history"][0]["allowed_branch_prefixes"] == {
        "before": [], "after": ["feature/", "fix/"],
    }


def test_trusted_constraints_apply_with_candidate_settings(repo):
    path = repo / policy.TRUSTED_POLICY_REL
    trusted = policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    trusted["policy_constraints"].update(
        require_clean_source_on_verify=True, allowed_branch_prefixes=["feat/"],
        protected_branches=["release"],
    )
    storage.write_doc(path, trusted)
    _write_policy(repo, policy.CANDIDATE_POLICY_REL, """schema_version: 1
require_clean_source_on_verify: false
protected_branches: []
grants: {main_integration: true}
""")
    resolved = policy.resolve_effective_policy(repo)
    assert resolved["defaults"]["require_clean_source_on_verify"] is True
    assert resolved["protected_branches"] == ["main", "master", "release"]
    assert resolved["trusted_policy"]["policy_constraints"]["allowed_branch_prefixes"] == ["feat/"]
    assert resolved["trusted_policy"]["policy_constraints"]["allow_issue_comments_as_auth"] is False
    assert resolved["effective_grants"]["execution"]
    assert not resolved["effective_grants"]["main_integration"]


@pytest.mark.parametrize("grants", [{"force_push": True}, {"unknown": True}, {"execution": 1}])
def test_invalid_grants_do_not_write(repo, grants):
    with pytest.raises(ValueError):
        policy.grant_trusted_policy(repo, grants=grants, actor="owner")
    assert not (repo / policy.TRUSTED_POLICY_REL).exists()


def test_copied_trusted_policy_is_denied(repo):
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    other = repo / "other"
    other.mkdir()
    _git(other, "init", "--quiet")
    copied = other / policy.TRUSTED_POLICY_REL
    copied.parent.mkdir(parents=True)
    shutil.copyfile(repo / policy.TRUSTED_POLICY_REL, copied)
    resolved = policy.resolve_effective_policy(other)
    assert not resolved["healthy"]
    assert not any(resolved["effective_grants"].values())
    assert "repo_isolation_mismatch" in _codes(resolved)
    assert policy.is_action_authorized(other, "execution") == (False, "repo_isolation_mismatch")
    with pytest.raises(ValueError, match="repo_isolation_mismatch"):
        policy.grant_trusted_policy(other, grants={"execution": True}, actor="owner")


def test_origin_identity_changes_reject_stale_authorization(repo, monkeypatch):
    _git(repo, "remote", "add", "origin", "https://EXAMPLE.invalid/Some/Repo.git")
    trusted = policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    assert trusted["origin_url"] == "https://example.invalid/Some/Repo.git"
    _git(repo, "remote", "set-url", "origin", "https://example.invalid/Some/Repo.git")
    monkeypatch.setenv("GIT_DIR", str(repo / "bogus"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "999")
    assert policy.is_action_authorized(repo, "execution") == (True, "trusted_repo_policy")
    monkeypatch.undo()
    _git(repo, "remote", "set-url", "origin", "https://example.invalid/Other/Repo.git")
    assert policy.is_action_authorized(repo, "execution") == (False, "repo_isolation_mismatch")


def test_tracked_local_policy_is_rejected_even_with_matching_identity(repo):
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    _git(repo, "add", "-f", policy.TRUSTED_POLICY_REL)
    resolved = policy.resolve_effective_policy(repo)
    assert not resolved["healthy"]
    assert not any(resolved["effective_grants"].values())
    assert "corrupted_trusted_policy" in _codes(resolved)
    with pytest.raises(ValueError, match="Git"):
        policy.revoke_trusted_policy(repo, actor="owner")


def test_policy_left_in_worktree_after_staged_removal_is_rejected(repo):
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    _git(repo, "add", "-f", policy.TRUSTED_POLICY_REL)
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "test")
    _git(repo, "rm", "--cached", "--", policy.TRUSTED_POLICY_REL)
    assert (repo / policy.TRUSTED_POLICY_REL).exists()
    assert policy.is_action_authorized(repo, "execution") == (False, "corrupted_trusted_policy")


@pytest.mark.parametrize("contents", [
    "{", "{}", '{"schema_version": 1, "schema_version": 1}', "[]",
])
def test_corrupted_trusted_file_denies_all_grants(repo, contents):
    _write_policy(repo, policy.TRUSTED_POLICY_REL, contents)
    resolved = policy.resolve_effective_policy(repo)
    assert not resolved["healthy"]
    assert _codes(resolved) == {"corrupted_trusted_policy"}
    assert not any(resolved["effective_grants"].values())
    assert policy.is_action_authorized(repo, "execution") == (False, "corrupted_trusted_policy")
    with pytest.raises(ValueError, match="corrupted_trusted_policy"):
        policy.revoke_trusted_policy(repo, actor="owner")
    assert (repo / policy.TRUSTED_POLICY_REL).read_text(encoding="utf-8") == contents


@pytest.mark.parametrize(("section", "field"), [
    ("grants", "force_push"), ("grants", "unknown"), ("policy_constraints", "allow_issue_comments_as_auth"),
])
def test_invalid_trusted_authorization_fields_are_denied(repo, section, field):
    doc = policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    doc[section][field] = True
    storage.write_doc(repo / policy.TRUSTED_POLICY_REL, doc)
    assert policy.is_action_authorized(repo, "execution") == (False, "corrupted_trusted_policy")


@pytest.mark.parametrize("contents", [
    "schema_version: [", "[]", "schema_version: 2", "schema_version: 1\nmax_publish_files: true",
    "schema_version: 1\nprotected_branches: [main, 123]",
    "schema_version: 1\ndefault_verification_tier: l4",
])
def test_corrupted_candidate_file_falls_back_to_safe_defaults(repo, contents):
    _write_policy(repo, policy.CANDIDATE_POLICY_REL, contents)
    resolved = policy.resolve_effective_policy(repo)
    assert not resolved["healthy"]
    assert _codes(resolved) == {"corrupted_candidate_policy"}
    assert not any(resolved["effective_grants"].values())
    assert resolved["defaults"]["require_clean_source_on_verify"] is True
    assert resolved["protected_branches"] == ["main", "master"]


def test_action_override_priority(repo):
    assert policy.is_action_authorized(repo, "execution") == (False, "execution_not_authorized")
    assert policy.is_action_authorized(repo, "execution", explicit_override=True) == (
        True, "explicit_session_authorization",
    )
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner")
    assert policy.is_action_authorized(repo, "execution", explicit_override=False) == (False, "explicitly_denied")
    for override in (True, False, None):
        assert policy.is_action_authorized(repo, "force_push", explicit_override=override) == (
            False, "action_permanently_forbidden:force_push",
        )
    with pytest.raises(ValueError):
        policy.is_action_authorized(repo, "unknown", explicit_override=True)


def test_concurrent_grants_keep_both_updates(repo):
    def grant(action):
        policy.grant_trusted_policy(repo, grants={action: True}, actor=action)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(grant, ("execution", "issue_delivery")))
    trusted = policy.load_trusted_policy(repo)
    assert trusted["grants"]["execution"] and trusted["grants"]["issue_delivery"]
    assert {entry["actor"] for entry in trusted["audit_history"]} == {"execution", "issue_delivery"}
