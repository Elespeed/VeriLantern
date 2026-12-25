import json
import subprocess
import sys

import pytest

from elantio import cli
from elantio.core import feedback


URL = "https://github.com/Elespeed/Elantio/issues/27"


def result(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".elantio/local/\n", encoding="utf-8")
    monkeypatch.delenv("ELANTIO_IN_FEEDBACK", raising=False)
    return tmp_path


@pytest.mark.parametrize("category", feedback.CATEGORIES)
def test_draft_is_offline(category, monkeypatch):
    monkeypatch.setattr(feedback, "_gh", lambda *args, **kwargs: pytest.fail("unexpected GitHub call"))
    draft = feedback.build_feedback_draft("反馈标题", category, "页面加载缓慢")
    assert draft["privacy_checked"] and not draft["submitted"]
    assert draft["category"] == category
    assert draft["target_repo"] == feedback.OFFICIAL_REPO
    assert draft["duplicate_status"] == "not_checked"
    assert draft["context"] == feedback.collect_feedback_context()


def test_privacy():
    raw = (
        'Open "C:\\Users\\Alice\\My Files\\file.txt" or /srv/private/alice/file.txt\n'
        'Read \\ \\\\server\\share\\alice or /home/alice/project or ~/alice/config\n'
        'token=secret-token password="secret phrase" API_KEY=hidden Authorization: Bearer abc123\n'
        'alice@example.org ghp_abcdefghijklmnopqrstuvwxyz https://internal.example/item\n'
        '```python\nprivate_source()\n```'
    )
    draft = feedback.build_feedback_draft("反馈", "bug", raw)
    for secret in ("Alice", "alice", "secret", "hidden", "abc123", "ghp_", "server",
                   "internal.example", "private_source", "My Files"):
        assert secret not in draft["body"]


def test_duplicate_lookup():
    def runner(args, **kwargs):
        assert args[:3] == ["gh", "issue", "list"]
        assert "回归" not in args
        return result(json.dumps([{"number": 27, "title": "回归运行失败", "url": URL}]))

    lookup = feedback.find_duplicate_issues("运行失败", ["回归"], target_repo=feedback.OFFICIAL_REPO,
                                           gh_runner=runner)
    draft = feedback.build_feedback_draft("运行失败", "bug", "测试失败", duplicate_result=lookup)
    assert draft["duplicate_candidates"][0]["number"] == 27
    assert "评论" in draft["duplicate_warning"]
    failed = feedback.find_duplicate_issues("运行失败", [], target_repo=feedback.OFFICIAL_REPO,
                                           gh_runner=lambda *a, **kw: result(returncode=1))
    assert failed["status"] == "unavailable"


def test_confirmation_and_authorization(repo, monkeypatch):
    draft = feedback.build_feedback_draft("故障", "bug", "加载缓慢", repo_root=repo)
    monkeypatch.setattr(feedback.policy, "is_action_authorized", lambda *a, **kw: (False, "denied"))

    def blocked(*args, **kwargs):
        pytest.fail("unexpected GitHub call")

    assert feedback.submit_feedback_draft(draft, repo_root=repo, gh_runner=blocked)["error"] == "confirmation_required"
    assert feedback.submit_feedback_draft(
        draft, repo_root=repo, confirmed=True, expected_digest=draft["draft_digest"], gh_runner=blocked
    )["error"] == "issue_delivery_not_authorized"


def test_submit_success_and_failure(repo, monkeypatch):
    draft = feedback.build_feedback_draft("故障", "bug", "加载缓慢", repo_root=repo)
    monkeypatch.setattr(feedback.policy, "is_action_authorized", lambda *a, **kw: (True, "allowed"))

    def runner(args, **kwargs):
        assert args[:3] == ["gh", "issue", "create"]
        assert kwargs["input"] == draft["body"]
        assert kwargs["env"]["ELANTIO_IN_FEEDBACK"] == "1"
        assert feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True)["error"] == "feedback_loop_blocked"
        return result(URL + "\n")

    receipt = feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True, expected_digest=draft["draft_digest"], gh_runner=runner)
    assert receipt == {"submitted": True, "number": 27, "url": URL, "history_recorded": True}
    history = repo / ".elantio/local/feedback-history.json"
    assert json.loads(history.read_text(encoding="utf-8"))["issues"] == [{"number": 27, "url": URL}]
    failed = feedback.submit_feedback_draft(
        draft, repo_root=repo, confirmed=True, expected_digest=draft["draft_digest"], gh_runner=lambda *a, **kw: result(returncode=1)
    )
    assert failed == {"submitted": False, "error": "github_issue_create_failed"}
    assert len(json.loads(history.read_text(encoding="utf-8"))["issues"]) == 1


def test_environment_feedback_loop(repo, monkeypatch):
    monkeypatch.setenv("ELANTIO_IN_FEEDBACK", "1")
    assert feedback.submit_feedback_draft({}, repo_root=repo, confirmed=True)["error"] == "feedback_loop_blocked"


def test_untrusted_target(repo):
    with pytest.raises(ValueError, match="官方仓库"):
        feedback.find_duplicate_issues("故障", [], target_repo="third/other")
    draft = feedback.build_feedback_draft("故障", "bug", "加载缓慢")
    draft["target_repo"] = "third/other"
    assert feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True,
                                          expected_digest=draft["draft_digest"])["error"] == "invalid_draft_or_policy"


def test_rename_fallback():
    def runner(args, **kwargs):
        if args[3] == "github.com/Elespeed/Elantio":
            return result(returncode=1, stderr="Could not resolve to a Repository")
        return result('{"nameWithOwner": "Elespeed/VeriLantern"}')

    assert feedback.resolve_feedback_target(gh_runner=runner) == feedback.LEGACY_REPO


def test_live_read_only_connectivity():
    try:
        response = subprocess.run(
            ["gh", "issue", "list", "--repo", "Elespeed/VeriLantern", "--limit", "1", "--json", "number"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("GitHub CLI 不可用或只读查询超时")
    if response.returncode != 0:
        pytest.skip("当前环境无法读取 GitHub 官方仓库 Issue")
    issues = json.loads(response.stdout)
    assert isinstance(issues, list) and len(issues) <= 1
    assert all(type(issue["number"]) is int and issue["number"] > 0 for issue in issues)


def test_unfenced_logs_and_traceback():
    raw = (
        "Before\n"
        "Traceback (most recent call last):\n"
        '  File "relative.py", line 7, in run\n'
        "    private_source()\n"
        "RuntimeError: private exception detail\n"
        'File "standalone.py", line 8\n'
        "2026-12-25 10:55:04,002 ERROR private error\n"
        "[2026-12-25T10:55:05Z] INFO private info\n"
        "2026-12-25 10:55:06 DEBUG private debug\n"
        "After"
    )
    sanitized = feedback.sanitize_feedback_text(raw)
    assert sanitized.startswith("Before\n")
    assert sanitized.endswith("\nAfter")
    for text in ("Traceback", "private", "relative.py", "standalone.py", "2026-12-25"):
        assert text not in sanitized


@pytest.mark.parametrize("field", ["target_repo", "title", "body", "description", "draft_digest"])
def test_preview_digest_rejects_draft_changes(repo, monkeypatch, field):
    monkeypatch.setattr(feedback, "_gh", lambda *a, **kw: pytest.fail("unexpected GitHub call"))
    draft = feedback.build_feedback_draft("Failure", "bug", "Slow startup", repo_root=repo)
    assert feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True)["error"] == "preview_digest_required"
    digest = draft["draft_digest"]
    draft[field] = feedback.LEGACY_REPO if field == "target_repo" else "Changed"
    receipt = feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True, expected_digest=digest)
    assert receipt == {"submitted": False, "error": "draft_digest_mismatch"}


def test_cli_requires_reviewed_preview_digest(repo, monkeypatch, capsys):
    monkeypatch.setattr(feedback, "resolve_feedback_target", lambda *a, **kw: feedback.OFFICIAL_REPO)
    monkeypatch.setattr(feedback.policy, "is_action_authorized", lambda *a, **kw: (True, "allowed"))
    deliveries = []

    def deliver(args, runner, *, stdin):
        deliveries.append(stdin)
        return result(URL)

    monkeypatch.setattr(feedback, "_gh", deliver)
    argv = ["elantio", "feedback", "--repo", str(repo), "--title", "Failure",
            "--category", "bug", "--description", "Slow startup", "--format", "json"]

    def run(*args):
        monkeypatch.setattr(sys, "argv", [*argv, *args])
        code = cli.main()
        return code, json.loads(capsys.readouterr().out)

    code, preview = run()
    assert code == 0
    code, blocked = run("--submit", "--confirm")
    assert code == 3
    assert blocked["submission"]["error"] == "preview_digest_required"
    assert deliveries == []
    code, submitted = run("--submit", "--confirm", "--draft-digest", preview["draft_digest"])
    assert code == 0
    assert submitted["submission"]["url"] == URL
    assert deliveries == [preview["body"]]
