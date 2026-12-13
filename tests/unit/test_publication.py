"""使用独立本地仓库验证候选分支发布。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from verilantern.core import policy, publication, storage


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="需要 Git")


def _git(repo, *args, check=True):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True,
        text=True, encoding="utf-8", env=env,
    ).stdout.strip()


def _commit(repo, path, content, *, force=False):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    options = ["-f"] if force else []
    _git(repo, "add", *options, "--", path)
    _git(repo, "commit", "-qm", f"更新 {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    repo = tmp_path / "work"
    remote = tmp_path / "remote.git"
    repo.mkdir()
    remote.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "测试")
    _git(repo, "config", "user.email", "test@example.invalid")
    _commit(repo, ".gitignore", ".verilantern/local/\n")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "switch", "-qc", "candidate")
    _commit(repo, "candidate.txt", "candidate\n")
    return repo, remote


def _remote_head(remote):
    return _git(remote, "show-ref", "--hash", "--verify", "refs/heads/candidate", check=False)


def test_authorization(repos):
    repo, remote = repos
    result = publication.publish_candidate_branch(repo)
    assert (result["status"], result["reason"]) == ("blocked", "branch_publication_not_authorized")
    assert not _remote_head(remote)
    policy.grant_trusted_policy(repo, grants={"branch_publication": True}, actor="test")
    assert publication.publish_candidate_branch(repo)["status"] == "published"


def test_protected_branch(repos):
    repo, remote = repos
    _git(repo, "switch", "-q", "main")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["status"] == "blocked"
    assert result["reason"] == "protected_branch_publication_forbidden"
    assert not _git(remote, "show-ref", check=False)
    _git(repo, "switch", "-q", "candidate")
    policy.grant_trusted_policy(repo, grants={}, actor="test", protected_branches=["candidate"])
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["reason"] == "protected_branch_publication_forbidden"


@pytest.mark.parametrize("arguments", [{"force": True}, {"branch": "+candidate"}, {"remote": "--force"}])
def test_force_rejected(repos, arguments):
    repo, remote = repos
    result = publication.publish_candidate_branch(repo, authorized=True, **arguments)
    assert (result["status"], result["reason"]) == ("blocked", "force_push_forbidden")
    assert not _remote_head(remote)


def test_persists_evidence_and_verifies_idempotently(repos):
    repo, remote = repos
    storage.init_managed(repo)
    project = storage.create_managed_project(repo, "delivery")
    storage.create_managed_task(repo, "delivery", "check", title="验证发布")
    _git(repo, "add", "--", ".verilantern")
    _git(repo, "commit", "-qm", "登记工程")
    head = _git(repo, "rev-parse", "HEAD")
    result = publication.publish_candidate_branch(
        repo, project_id="delivery", task_id="check", authorized=True, write_evidence=True,
        expected_commit=head, frozen_source_commit=head,
    )
    assert len(head) == 40
    assert result["local_sha"] == result["remote_sha"] == _remote_head(remote) == head
    assert result["status"] == "published"
    assert result["pushed"] and result["publication_verified"]
    evidence = storage.read_doc(project / "tasks/check/evidence/publication.json")
    assert evidence["frozen_source_commit"] == head
    assert publication.load_publication_receipt(repo, project_id="delivery", task_id="check") == evidence

    again = publication.publish_candidate_branch(repo, project_id="delivery", task_id="check", authorized=True)
    assert again["status"] == "already_published"
    assert again["publication_verified"] and not again["pushed"]
    assert again["idempotency_key"] == result["idempotency_key"]
    history = publication.load_publication_receipt(repo, project_id="delivery")
    assert history["attempt_count"] == 2
    assert [attempt["status"] for attempt in history["attempts"]] == ["published", "already_published"]


def test_diverged_remote_is_preserved(repos):
    repo, remote = repos
    head = _git(repo, "rev-parse", "HEAD")
    remote_head = _commit(repo, "other.txt", "remote only\n")
    _git(repo, "push", "origin", "candidate")
    _git(repo, "switch", "-q", "main")
    _git(repo, "branch", "-f", "candidate", head)
    _git(repo, "switch", "-q", "candidate")
    local = _commit(repo, "local.txt", "local only\n")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["status"] == "conflict" and result["retryable"]
    assert result["reason"] == "remote_branch_diverged"
    assert result["remote_sha"] == _remote_head(remote) == remote_head
    assert result["local_sha"] == local


def test_fast_forward_scans_remote_commit_range(repos):
    repo, remote = repos
    previous = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "origin", "candidate")
    head = _commit(repo, "second.txt", "second commit\n")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["status"] == "published"
    assert result["commit_range"] == f"{previous}..{head}"
    assert result["changed_files_count"] == 1
    assert result["remote_sha"] == _remote_head(remote) == head


def test_retry_after_bad_remote(repos, tmp_path):
    repo, _ = repos
    target = tmp_path / "recoverable.git"
    _git(repo, "remote", "set-url", "origin", str(target))
    policy.grant_trusted_policy(repo, grants={"branch_publication": True}, actor="test")
    failed = publication.publish_candidate_branch(repo, authorized=True, remote="origin")
    assert failed["status"] == "network_failed" and failed["retryable"]
    assert publication.load_publication_receipt(repo)["last_status"] == "network_failed"
    target.mkdir()
    _git(target, "init", "--bare", "-q")
    result = publication.retry_publication(repo, authorized=True)
    assert result["status"] == "published" and result["attempt_count"] == 2
    assert result["idempotency_key"] == failed["idempotency_key"]
    assert _remote_head(target) == failed["local_sha"]


def test_retry_rejects_redirect_after_network_failure(repos, tmp_path):
    repo, remote = repos
    missing = tmp_path / "missing.git"
    _git(repo, "remote", "set-url", "origin", str(missing))
    assert publication.publish_candidate_branch(repo, authorized=True, remote="origin")["retryable"]
    journal = storage.read_doc(repo / ".verilantern/local/publications/_repo.json")
    assert journal["remote_url"].replace("\\", "/") == missing.as_posix()
    _git(repo, "remote", "set-url", "origin", str(remote))
    assert publication.retry_publication(repo, authorized=True)["reason"] == "remote_destination_mismatch"
    assert not _remote_head(remote)


def test_candidate_default_remote_cannot_redirect_destination(repos, tmp_path):
    repo, remote = repos
    other = tmp_path / "alternate.git"
    other.mkdir()
    _git(other, "init", "--bare", "-q")
    _git(repo, "remote", "add", "alternate", str(other))
    _commit(repo, ".verilantern/policy.yaml", "schema_version: 1\ndefault_remote: alternate\n")
    policy.grant_trusted_policy(
        repo, grants={"branch_publication": True}, actor="test", trusted_remote_urls={"alternate": str(other)},
    )
    # 即使 alternate 属于受信任远端，候选 policy.yaml 的 default_remote 也不得重定向默认推送目的地
    result = publication.publish_candidate_branch(repo)
    assert result["status"] == "published"
    assert result["remote"] == "origin"
    assert _remote_head(remote) == result["local_sha"]
    assert not _remote_head(other)
    explicit = publication.publish_candidate_branch(repo, authorized=True, remote="alternate")
    assert explicit["status"] == "published" and explicit["remote"] == "alternate"
    assert _remote_head(other) == explicit["local_sha"]


def test_trusted_remote_url_drift_is_blocked(repos, tmp_path):
    repo, remote = repos
    other = tmp_path / "other.git"
    other.mkdir()
    _git(other, "init", "--bare", "-q")
    _git(repo, "remote", "add", "alternate", str(remote))
    policy.grant_trusted_policy(
        repo, grants={"branch_publication": True}, actor="test", trusted_remote_urls={"alternate": str(remote)},
    )
    assert publication.publish_candidate_branch(repo, remote="alternate", dry_run=True)["status"] == "dry_run"
    for name in ("alternate", "origin"):
        _git(repo, "remote", "set-url", name, str(other))
        assert publication.publish_candidate_branch(repo, remote=name)["reason"] == "remote_destination_mismatch"
    assert not _remote_head(remote) and not _remote_head(other)


def test_branch_prefix_is_enforced_for_publish_and_retry(repos, tmp_path):
    repo, remote = repos
    _git(repo, "remote", "add", "offline", str(tmp_path / "missing.git"))
    assert publication.publish_candidate_branch(repo, remote="offline", authorized=True)["retryable"]
    policy.grant_trusted_policy(repo, grants={}, actor="test", allowed_branch_prefixes=["feature/"])
    assert publication.retry_publication(repo, authorized=True)["reason"] == "branch_prefix_not_allowed"
    assert publication.publish_candidate_branch(repo, authorized=True)["reason"] == "branch_prefix_not_allowed"
    _git(repo, "branch", "-m", "feature/candidate")
    assert publication.publish_candidate_branch(repo, authorized=True)["status"] == "published"
    assert not _remote_head(remote)


def test_retry_refuses_moved_candidate(repos, tmp_path):
    repo, _ = repos
    target = tmp_path / "moved-target.git"
    _git(repo, "remote", "set-url", "origin", str(target))
    assert publication.publish_candidate_branch(repo, authorized=True)["retryable"]
    _commit(repo, "new.txt", "new commit\n")
    target.mkdir()
    _git(target, "init", "--bare", "-q")
    result = publication.retry_publication(repo, authorized=True)
    assert result["reason"] == "expected_commit_mismatch"
    assert not _remote_head(target)


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "1234567890" * 4,
        "github_pat_" + "1234567890_" * 4,
        "sk-" + "1234567890" * 3,
        "AKIA" + "0123456789ABCDEF",
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "password=" + "opaque-secret-value",
        '"tok' + 'en": "opaque-secret-value"',
        "GITHUB_TOKEN=" + "opaque-secret-value",
    ],
    ids=["ghp", "github_pat", "sk", "aws_key", "rsa_pem", "password_kv", "json_token", "github_token_env"],
)
def test_sensitive_history_is_blocked_and_redacted(repos, secret):
    repo, remote = repos
    _commit(repo, "settings.txt", f"normal line\n{secret}\n")
    _git(repo, "rm", "settings.txt")
    _git(repo, "commit", "-qm", "删除配置文件")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert (result["status"], result["reason"]) == ("blocked", "sensitive_content_detected")
    assert result["sensitive_findings"] == [{"path": "settings.txt", "line": 2}]
    assert secret not in publication.format_publication_text(result)
    assert secret not in json.dumps(publication.load_publication_receipt(repo))
    assert not _remote_head(remote)


def test_new_remote_branch_only_excludes_advertised_ancestry(repos):
    repo, remote = repos
    _git(repo, "switch", "-q", "main")
    _commit(repo, "settings.txt", "password=" + "example-sensitive-value")
    _git(repo, "rm", "settings.txt")
    _git(repo, "commit", "-qm", "删除早期配置")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-qC", "candidate")
    head = _commit(repo, "candidate.txt", "candidate\n")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert (result["status"], result["reason"]) == ("blocked", "sensitive_content_detected")
    assert not _remote_head(remote)

    _git(repo, "push", "origin", "main:refs/heads/existing")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["status"] == "published"
    assert result["commit_range"] == f"{base}..{head}"


def test_engine_local_state_blocks_even_after_removal(repos):
    repo, remote = repos
    path = ".verilantern/local/state.json"
    _commit(repo, path, "{}", force=True)
    _git(repo, "rm", path)
    _git(repo, "commit", "-qm", "移除本地状态")
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert (result["status"], result["reason"]) == ("blocked", "engine_local_state_detected")
    assert not _remote_head(remote)


def test_dry_run_and_cleanliness(repos):
    repo, remote = repos
    _commit(repo, "normal.py", 'token = response.token\nlease_token=lease_value\npassword = "changeme"\n')
    result = publication.publish_candidate_branch(repo, authorized=True, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["changed_files_count"] == 3
    assert not (repo / ".verilantern/local/publications").exists()
    assert not _remote_head(remote)
    (repo / "candidate.txt").write_text("dirty\n", encoding="utf-8")
    assert publication.publish_candidate_branch(repo, authorized=True)["reason"] == "dirty_worktree"


def test_publish_scope_limit(repos):
    repo, remote = repos
    _commit(repo, ".verilantern/policy.yaml", "schema_version: 1\nmax_publish_files: 1\n")
    result = publication.scan_publication_range(repo)
    assert result["reason"] == "publish_scope_limit_exceeded"
    assert result["changed_files_count"] == 3
    assert publication.publish_candidate_branch(repo, authorized=True)["reason"] == result["reason"]
    assert not _remote_head(remote)


def test_mismatched_push_url_is_blocked(repos, tmp_path):
    repo, remote = repos
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "--bare", "-q")
    _git(repo, "remote", "set-url", "--push", "origin", str(other))
    result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["reason"] == "remote_push_destination_mismatch"
    assert not _remote_head(remote) and not _remote_head(other)


def test_post_push_mismatch_is_retryable(repos, monkeypatch):
    repo, remote = repos
    real_probe = publication._remote_sha

    def probe(repo, remote, ref):
        return "0" * 40 if real_probe(repo, remote, ref) else None

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_remote_sha", probe)
        result = publication.publish_candidate_branch(repo, authorized=True)
    assert result["status"] == "verification_failed"
    assert result["retryable"] and result["pushed"] and not result["publication_verified"]
    assert _remote_head(remote) == result["local_sha"]
    assert publication.retry_publication(repo, authorized=True)["status"] == "already_published"

