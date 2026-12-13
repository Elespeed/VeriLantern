"""验证 GitHub 手工交接的消息、事务、授权和独立发件重试。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error

import pytest

from verilantern.core import handoff, policy, publication, storage


GITHUB_REPO = "owner/example"


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    """创建受控项目和可发布候选分支。"""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "feat/demo")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "remote", "add", "origin", f"https://github.com/{GITHUB_REPO}.git")
    (path / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    storage.create_managed_project(path, "demo", title="演示")
    storage.create_managed_task(path, "demo", "task1", title="任务")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "candidate")
    return path


def _body(repo, kind, *, reply_to=None):
    head = _git(repo, "rev-parse", "HEAD")
    fields = {
        "schema_version": 1, "message_type": kind, "message_id": f"msg-{kind}",
        "delivery_id": "delivery-1", "project_id": "demo", "task_id": "task1",
        "candidate_commit": head, "frozen_source_commit": head, "branch": "feat/demo",
        "reply_to": reply_to, "status": "pending", "reviewer": "reviewer",
        "execution": True, "branch_publication": True, "issue_delivery": True,
    }
    header = "\n".join(f"{key}: {json.dumps(val)}" for key, val in fields.items())
    return f"```yaml\n{header}\n```\n\n### 摘要\n正文"


def _snapshot(repo, tmp_path, *, kinds=("DELIVERY", "CHANGE_REQUEST"), reply_to=11):
    path = tmp_path / "issue.json"
    comments = [
        {
            "id": cid, "user": {"login": "owner"},
            "body": _body(repo, kind, reply_to=reply_to if cid == 10 + len(kinds) else None),
        }
        for cid, kind in enumerate(kinds, start=11)
    ]
    path.write_text(json.dumps({"issue": {"number": 1}, "comments": comments}), encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", ["DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION"])
def test_message_protocol(repo, kind):
    msg = handoff._extract_structured_message(_body(repo, kind, reply_to=11), comment_id=12,
                                               author="owner", created_at=None)
    assert msg["message_type"] == kind
    assert msg["message_id"] == f"msg-{kind}"
    assert msg["schema_version"] == 1
    assert msg["delivery_id"] == "delivery-1"
    assert (msg["project_id"], msg["task_id"]) == ("demo", "task1")
    assert msg["reply_to"] == 11
    assert msg["candidate_commit"] == msg["frozen_source_commit"] == _git(repo, "rev-parse", "HEAD")
    assert (msg["branch"], msg["status"], msg["reviewer"]) == ("feat/demo", "pending", "reviewer")
    assert msg["headings"] == ["摘要"]
    assert msg["body_excerpt"].endswith("正文")


def test_exact_titles_and_latest_message_by_type(repo, tmp_path):
    assert handoff.canonical_delivery_issue_title("demo") == "[VL][DELIVERY] demo"
    assert handoff.canonical_delivery_issue_title("demo", "task1") == "[VL][DELIVERY] demo/task1"
    assert handoff.canonical_delivery_issue_title("demo", prefix="[TEST]") == "[TEST] demo"
    kinds = ("DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION")
    snap = _snapshot(repo, tmp_path, kinds=kinds)
    report = handoff.recover_from_issue(repo, 1, issue_json=snap)
    assert report["status"] == "ready"
    for kind in kinds:
        assert report[f"latest_{kind.lower()}"]["message_type"] == kind


@pytest.mark.parametrize("reply", [12, 13, True, [], -1, ""])
def test_invalid_reply_reference(repo, tmp_path, reply):
    snap = _snapshot(repo, tmp_path, reply_to=reply)
    report = handoff.recover_from_issue(repo, 1, issue_json=snap)
    assert report["status"] == "blocked"
    assert any(reason.startswith("invalid_reply_to_reference:") for reason in report["stop_reasons"])


def test_ack_active_owner_and_completion(repo, tmp_path):
    snap = _snapshot(repo, tmp_path)
    receive = handoff.recover_from_issue(repo, 1, issue_json=snap, ack=True)
    marker = receive["handoff_marker"]
    assert marker["tx_state"] == "received"
    assert marker["recoverable"] and not marker["already_completed"]
    assert marker["processed_comment_ids"] == ["12"]
    assert handoff.get_handoff_transactions(repo, 1) == {}
    assert handoff.recover_from_issue(repo, 1, issue_json=snap)["status"] == "ready"

    def transition(state, **kwargs):
        return handoff.transition_handoff_transaction(repo, 1, 12, state, simulated=True, **kwargs)

    with pytest.raises(ValueError, match="无效交接事务转换"):
        transition("completed")
    claimed = transition("claimed", actor="worker")
    assert claimed["attempt_count"] == 1 and claimed["lease_token"]
    assert transition("in_progress", actor="worker", lease_token=claimed["lease_token"])["attempt_count"] == 1
    active = handoff.recover_from_issue(repo, 1, issue_json=snap, actor="other")
    assert active["status"] == "blocked"
    assert active["actionable_tasks"] == []
    assert "handoff_tx_active_by_other:worker" in active["stop_reasons"]
    with pytest.raises(ValueError, match="其他操作者"):
        transition("claimed", actor="other")
    assert handoff.acknowledge_issue_handoff(
        repo, 1, comment_id=12, simulated=True, actor="other",
    )["transactions"]["12"]["state"] == "in_progress"
    completed = transition("completed", actor="worker", lease_token=claimed["lease_token"])
    assert completed["completed_at"]
    assert [event["to_state"] for event in completed["history"]] == [
        "received", "claimed", "in_progress", "completed",
    ]
    recovered = handoff.recover_from_issue(repo, 1, issue_json=snap)
    assert recovered["status"] == "already_processed"
    assert recovered["handoff_marker"]["already_completed"]
    assert recovered["actionable_tasks"] == []
    with pytest.raises(ValueError, match="交接事务已完成，拒绝重复执行"):
        transition("claimed", actor="worker", force_recover=True)


def test_expired_lease_failed_retry_and_corruption(repo, tmp_path):
    snap = _snapshot(repo, tmp_path)

    def transition(state, actor, **kwargs):
        return handoff.transition_handoff_transaction(repo, 1, "12", state, simulated=True, actor=actor, **kwargs)

    first_tx = transition("claimed", "old")
    transition("in_progress", "old", lease_token=first_tx["lease_token"], lease_ttl_seconds=0)
    report = handoff.recover_from_issue(repo, 1, issue_json=snap, actor="new")
    assert report["status"] == "ready"
    assert "handoff_tx_interrupted_recoverable:12" in report["warnings"]
    second_tx = transition("claimed", "new")
    assert second_tx["attempt_count"] == 2
    assert transition("in_progress", "new", lease_token=second_tx["lease_token"])["owner_id"] == "new"
    transition("failed", "new", lease_token=second_tx["lease_token"], notes="中断")
    failed = handoff.recover_from_issue(repo, 1, issue_json=snap)
    assert "handoff_tx_previous_failed:12" in failed["warnings"]
    assert failed["handoff_marker"]["recoverable"]
    assert transition("in_progress", "retry")["attempt_count"] == 3
    assert transition("claimed", "forced", force_recover=True)["owner_id"] == "forced"
    state_file = repo / ".verilantern/local/handoff" / report["handoff_marker"]["state_file"]
    state_file.write_text('{"schema_version": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="已损坏"):
        handoff.get_handoff_transactions(repo, 1, simulated=True)


def test_lease_generation_fences_same_actor_and_binds_message(repo):
    def transition(state, **kwargs):
        return handoff.transition_handoff_transaction(repo, 1, 12, state, **kwargs)

    transition("received", candidate_commit="first", message_type="DELIVERY")
    first = transition("claimed", delivery_id="delivery-1")
    assert first["lease_epoch"] == 1 and first["lease_token"]
    with pytest.raises(ValueError, match="拒绝重复领取"):
        transition("claimed")
    with pytest.raises(ValueError, match="租约令牌缺失或不匹配"):
        transition("in_progress")
    with pytest.raises(ValueError, match="租约令牌缺失或不匹配"):
        transition("in_progress", lease_token="another-session")
    for mismatch in ({"candidate_commit": "other"}, {"delivery_id": "other"}, {"message_type": "REVIEW"}):
        with pytest.raises(ValueError, match="身份已在领取时冻结"):
            transition("in_progress", lease_token=first["lease_token"], **mismatch)
    running = transition("in_progress", lease_token=first["lease_token"], lease_ttl_seconds=0)
    assert running["lease_token"] == first["lease_token"]
    second = transition("claimed")
    assert second["lease_epoch"] == second["attempt_count"] == 2
    assert second["lease_token"] != first["lease_token"]
    third = transition("claimed", force_recover=True)
    assert third["lease_epoch"] == third["attempt_count"] == 3
    assert third["lease_token"] != second["lease_token"]
    with pytest.raises(ValueError, match="租约令牌缺失或不匹配"):
        transition("completed", lease_token=second["lease_token"])
    with pytest.raises(ValueError, match="租约令牌缺失或不匹配"):
        transition("completed")
    assert transition("completed", lease_token=third["lease_token"])["state"] == "completed"


def test_repository_policy_controls_issue_writes(repo, tmp_path, monkeypatch):
    title = "[VL][DELIVERY] demo"
    requests = []

    def api(method, url, *, payload=None, token=None):
        requests.append((method, url, payload))
        if method == "GET":
            return [{"number": 4, "title": title, "pull_request": {}}, {"number": 5, "title": title + "/extra"}]
        if url.endswith("/issues"):
            return {"number": 6, "title": title}
        return {"id": 7, "html_url": "https://github.com/owner/example/issues/6#issuecomment-7"}

    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    monkeypatch.setattr(handoff, "_github_api_request", api)
    report = handoff.recover_from_issue(repo, 1, issue_json=_snapshot(repo, tmp_path))
    summary = report["security"]["policy_authorization"]
    assert not summary["issue_comments_grant_authorization"]
    assert not any(summary["effective_grants"][action] for action in ("execution", "branch_publication", "issue_delivery"))
    assert handoff.find_or_create_delivery_issue(repo, "demo")["status"] == "blocked"
    assert handoff.publish_issue_comment(repo, 1, "正文")["status"] == "blocked"
    assert requests == []

    policy.grant_trusted_policy(repo, grants={"issue_delivery": True}, actor="owner")
    assert handoff.find_or_create_delivery_issue(repo, "demo", dry_run=True)["status"] == "dry_run"
    assert [request[0] for request in requests] == ["GET"]
    created = handoff.find_or_create_delivery_issue(repo, "demo", parent_issue=1)
    assert created["status"] == "created"
    assert created["issue_number"] == 6
    assert requests[-1][2] == {"title": title, "body": f"{title}\n\n关联 Issue #1"}
    assert handoff.publish_issue_comment(repo, 6, "正文", message_type="DECISION")["status"] == "published"
    before = list(requests)
    assert handoff.publish_issue_comment(repo, 6, "正文", message_type="DECISION")["status"] == "already_published"
    assert handoff.publish_issue_comment(repo, 6, "password=example-secret")["reason"] == "sensitive_issue_body"
    assert handoff.publish_issue_comment(repo, 6, "其他正文", authorized=False)["status"] == "blocked"
    assert requests == before


def test_find_exact_title_ignores_pr_and_paginates(monkeypatch):
    title = "[VL][DELIVERY] demo/task1"
    expected = {"number": 102, "title": title}
    calls = []

    def api(method, url, *, payload=None, token=None):
        calls.append((method, url))
        if len(calls) == 1:
            return [{"number": 1, "title": title, "pull_request": {}}] + [{"title": title + " updated"}] * 99
        return [expected]

    monkeypatch.setattr(handoff, "_github_api_request", api)
    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    assert handoff.find_delivery_issue(GITHUB_REPO, "demo", task_id="task1") == expected
    assert [url.split("&page=")[-1] for _, url in calls] == ["1", "2"]


def test_real_branch_push_and_independent_issue_retry(repo, tmp_path, monkeypatch):
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))
    _git(repo, "remote", "add", "local", str(bare))
    calls = []
    fail = True

    def api(method, url, *, payload=None, token=None):
        if method == "GET":
            assert url.endswith("/issues/9/comments?per_page=100&page=1")
            return []
        calls.append((method, url, payload))
        assert method == "POST"
        assert url.endswith("/issues/9/comments")
        if fail:
            raise urllib.error.HTTPError(url, 503, "服务暂不可用", {}, None)
        return {"id": 23, "html_url": "https://github.com/owner/example/issues/9#issuecomment-23"}

    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    monkeypatch.setattr(handoff, "_github_api_request", api)
    denied = handoff.deliver_project_to_issue(
        repo, "demo", issue_number=9, remote="local", authorized_push=False, authorized_issue=True,
    )
    assert denied["stage"] == "branch_publication"
    assert calls == []
    kwargs = {"issue_number": 9, "remote": "local", "authorized_push": True, "authorized_issue": True}
    result = handoff.deliver_project_to_issue(repo, "demo", **kwargs)
    assert result["status"] == "publish_failed", result
    assert result["push_succeeded"] and not result["issue_published"] and result["retryable_issue_publish"]
    assert _git(bare, "rev-parse", "refs/heads/feat/demo") == _git(repo, "rev-parse", "HEAD")
    key = result["issue_publication"]["idempotency_key"]
    outbox = next((repo / ".verilantern/local/handoff/outbox").glob("*.json"))
    saved = storage.read_doc(outbox)["entries"][key]
    assert saved["status"] == "publish_failed"
    assert saved["attempt_count"] == 1
    assert saved["error"] == "github_api_http_error:503"
    assert saved["body"] == calls[0][2]["body"]

    def unexpected_push(*args, **kwargs):
        pytest.fail("重试 Issue 评论时再次调用了分支发布")

    monkeypatch.setattr(publication, "publish_candidate_branch", unexpected_push)
    assert handoff.retry_issue_publish(repo, 9)["status"] == "blocked"
    fail = False
    retry = handoff.retry_issue_publish(repo, 9, authorized=True)
    assert retry["status"] == "published"
    assert retry["comment_id"] == 23 and retry["attempt_count"] == 2
    assert handoff.retry_issue_publish(repo, 9, idempotency_key=key, authorized=True)["status"] == "already_published"
    assert handoff.retry_issue_publish(repo, 9, authorized=True)["status"] == "already_published"
    assert len(calls) == 2
    assert calls[0] == calls[1]


@pytest.mark.parametrize("crash", [False, True])
def test_retry_reconciles_ambiguous_comment_post(repo, monkeypatch, crash):
    key, body = "publish-key", "原始评论"
    marker = "\n\n<!-- verilantern:idempotency:publish-key -->"
    comment_url = "https://github.com/owner/example/issues/9#issuecomment-23"
    outbox = handoff._outbox_path(repo, GITHUB_REPO, 9)
    calls = []
    remote = []

    def api(method, url, *, payload=None, token=None):
        calls.append(method)
        if method == "GET":
            if url.endswith("?per_page=100&page=1"):
                return [{"id": i, "user": {"login": "outsider"}, "body": f"引用 {marker}"} for i in range(100, 200)]
            assert url.endswith("?per_page=100&page=2")
            return remote
        saved = storage.read_doc(outbox)["entries"][key]
        assert saved["status"] == "in_flight"
        assert saved["payload_sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
        assert payload == {"body": body + marker}
        remote.append({"id": 23, "user": {"login": "owner"}, "html_url": comment_url, **payload})
        if crash:
            raise RuntimeError("模拟 POST 后进程退出")
        raise TimeoutError("模拟 POST 回执超时")

    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    monkeypatch.setattr(handoff, "_github_api_request", api)
    kwargs = {"authorized": True, "idempotency_key": key}
    if crash:
        with pytest.raises(RuntimeError, match="进程退出"):
            handoff.publish_issue_comment(repo, 9, body, **kwargs)
    else:
        assert handoff.publish_issue_comment(repo, 9, body, **kwargs)["status"] == "publish_failed"
    with pytest.raises(ValueError, match="同一 idempotency_key 不允许复用不同评论正文"):
        handoff.publish_issue_comment(repo, 9, body + marker, **kwargs)
    retried = handoff.retry_issue_publish(repo, 9, **kwargs)
    assert retried["status"] == "already_published"
    assert (retried["comment_id"], retried["comment_url"], retried["attempt_count"]) == (23, comment_url, 1)
    assert storage.read_doc(outbox)["entries"][key]["status"] == "published"
    with pytest.raises(ValueError, match="同一 idempotency_key 不允许复用不同评论正文"):
        handoff.publish_issue_comment(repo, 9, "另一条评论", **kwargs)
    assert calls == ["POST", "GET", "GET"]
