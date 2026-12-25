import json
import subprocess

import pytest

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
        draft, repo_root=repo, confirmed=True, gh_runner=blocked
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

    receipt = feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True, gh_runner=runner)
    assert receipt == {"submitted": True, "number": 27, "url": URL, "history_recorded": True}
    history = repo / ".elantio/local/feedback-history.json"
    assert json.loads(history.read_text(encoding="utf-8"))["issues"] == [{"number": 27, "url": URL}]
    failed = feedback.submit_feedback_draft(
        draft, repo_root=repo, confirmed=True, gh_runner=lambda *a, **kw: result(returncode=1)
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
    assert feedback.submit_feedback_draft(draft, repo_root=repo, confirmed=True)["error"] == "invalid_draft_or_policy"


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
