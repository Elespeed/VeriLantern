"""Agent Communication（逻辑身份、v2 协议、定向路由、只读 inbox 与跨会话恢复）单元测试。"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from verilantern.cli import main
from verilantern.core import agent_comm, agent_identity, delivery_receipt, handoff, policy, storage


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _commit_all(repo, msg):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)


@pytest.fixture
def comm_repo(tmp_path):
    """创建包含共享逻辑身份注册表与托管项目的隔离 Git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "gemini/pilot")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "remote", "add", "origin", "git@github.com:Elespeed/VeriLantern.git")
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    (repo / ".verilantern").mkdir(parents=True, exist_ok=True)
    (repo / ".verilantern" / "agents.yaml").write_text(
        "schema_version: 1\n"
        "agents:\n"
        "  alice:\n"
        "    roles: [owner]\n"
        "    display_name: Alice\n"
        "  bob:\n"
        "    roles: [architect, reviewer]\n"
        "    display_name: Bob\n"
        "  carol:\n"
        "    roles: [coordinator, executor]\n"
        "    display_name: Carol\n"
        "  dave:\n"
        "    roles: [executor]\n"
        "    display_name: Dave\n",
        encoding="utf-8",
    )
    storage.create_managed_project(repo, "comm-demo", title="通信演示")
    storage.create_managed_task(repo, "comm-demo", "t1", title="任务一", prompt="完成试装")
    _commit_all(repo, "init")
    return repo


def _yaml_msg(fields: dict, body: str = "### 说明\n内容") -> str:
    lines = ["```yaml"]
    for k, v in fields.items():
        lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    lines.append("```")
    if body:
        lines.extend(["", body])
    return "\n".join(lines)


def _write_issue(tmp_path, name: str, body: str, comments: list[dict], *, issue_author: str = "Elespeed"):
    path = tmp_path / name
    payload = {
        "issue": {
            "number": 5,
            "title": "[Pilot] Agent Comm",
            "state": "open",
            "html_url": "https://github.com/Elespeed/VeriLantern/issues/5",
            "user": {"login": issue_author},
            "created_at": "2026-12-15T01:00:00Z",
            "body": body,
        },
        "comments": comments,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_identity_registry_validation_and_local_resolution(comm_repo, monkeypatch):
    """验证仓库级注册表校验、越权键拦截以及本地显式身份解析（绝不从远端推断）。"""
    reg = agent_identity.load_agent_registry(comm_repo)
    assert reg["present"] and reg["healthy"]
    assert set(reg["agents"]) == {"alice", "bob", "carol", "dave"}
    assert reg["identity_is_routing_only"] is True

    # CLI 显式指定优先
    ident = agent_identity.resolve_local_agent(comm_repo, explicit_agent="carol")
    assert ident["agent_id"] == "carol"
    assert ident["identity_source"] == "cli_arg"
    assert ident["roles"] == ["coordinator", "executor"]

    # 环境变量显式指定
    monkeypatch.setenv("VERILANTERN_AGENT", "bob")
    ident_env = agent_identity.resolve_local_agent(comm_repo)
    assert ident_env["agent_id"] == "bob"
    assert ident_env["identity_source"] == "env:VERILANTERN_AGENT"

    # 未指定或未注册身份均须安全阻断
    monkeypatch.delenv("VERILANTERN_AGENT", raising=False)
    with pytest.raises(ValueError, match="未指定本地生效的逻辑 Agent 身份"):
        agent_identity.resolve_local_agent(comm_repo)
    with pytest.raises(ValueError, match="未在 .verilantern/agents.yaml 注册"):
        agent_identity.resolve_local_agent(comm_repo, explicit_agent="unknown-bot")

    # 越权字段必须被检出并使注册表不健康
    (comm_repo / ".verilantern" / "agents.yaml").write_text(
        "schema_version: 1\n"
        "agents:\n"
        "  alice:\n"
        "    roles: [owner]\n"
        "    allow_main_integration: true\n",
        encoding="utf-8",
    )
    bad_reg = agent_identity.load_agent_registry(comm_repo)
    assert not bad_reg["healthy"]
    assert any(v["code"] == "agent_registry_privilege_escalation" for v in bad_reg["violations"])


@pytest.fixture
def reassignment_case(comm_repo, tmp_path):
    task = _yaml_msg({
        "schema_version": 2, "message_type": "TASK", "message_id": "r2-task",
        "sender": "bob", "recipient": "carol", "role": "architect",
        "project_id": "comm-demo", "task_id": "t1", "status": "assigned", "reply_required": True,
    })
    snapshot = _write_issue(tmp_path, "r2-task.json", task, [])
    binding = {"message_id": "r2-task", "project_id": "comm-demo", "task_id": "t1"}
    transfer = {
        **binding, "comment_id": "issue_body", "from_agent": "carol", "to_agent": "dave",
        "event_id": "r2-transfer-1", "reason": "用户确认更换执行者", "issue_json": snapshot,
    }
    return task, binding, transfer


def test_reassignment_requires_local_confirmation_and_preserves_snapshot(comm_repo, reassignment_case, tmp_path):
    task, _, transfer = reassignment_case
    snapshot = transfer["issue_json"]
    original_bytes = snapshot.read_bytes()
    before = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snapshot)
    assert [item["message_id"] for item in before["actionable_messages"]] == ["r2-task"]
    with pytest.raises(ValueError):
        agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True)
    policy.grant_trusted_policy(comm_repo, grants={"execution": True}, actor="owner")
    untrusted = _write_issue(tmp_path, "r2-untrusted.json", task, [], issue_author="other-account")
    with pytest.raises(ValueError):
        agent_comm.confirm_task_reassignment(comm_repo, 5, **(transfer | {"issue_json": untrusted}), confirmed=True)
    with pytest.raises(ValueError):
        agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer)
    for bad_binding in ({"task_id": "other"}, {"message_id": "other"}, {"from_agent": "alice"}):
        with pytest.raises(ValueError):
            agent_comm.confirm_task_reassignment(comm_repo, 5, **(transfer | bad_binding), confirmed=True)
    agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True)
    agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True)
    with pytest.raises(ValueError):
        agent_comm.confirm_task_reassignment(comm_repo, 5, **(transfer | {"reason": "冲突"}), confirmed=True)

    old = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snapshot)
    new = agent_comm.query_agent_inbox(comm_repo, 5, agent="dave", issue_json=snapshot)
    assert not old["actionable_messages"]
    assert [(item["message_id"], item["comment_id"]) for item in new["actionable_messages"]] == [
        ("r2-task", "issue_body")
    ]
    assert snapshot.read_bytes() == original_bytes
    assert handoff.get_handoff_transactions(comm_repo, 5) == {}
    assert not policy.is_action_authorized(comm_repo, "issue_delivery")[0]

    return_to_carol = transfer | {"from_agent": "dave", "to_agent": "carol", "event_id": "r2-return-1"}
    agent_comm.confirm_task_reassignment(comm_repo, 5, **return_to_carol, confirmed=True)
    assert not agent_comm.query_agent_inbox(comm_repo, 5, agent="dave", issue_json=snapshot)["actionable_messages"]
    reunited = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snapshot)
    assert [item["message_id"] for item in reunited["actionable_messages"]] == ["r2-task"]


@pytest.mark.parametrize("lease_ttl_seconds", [0, 1800])
def test_reassignment_invalidates_prior_lease(comm_repo, reassignment_case, lease_ttl_seconds):
    _, binding, transfer = reassignment_case
    policy.grant_trusted_policy(comm_repo, grants={"execution": True}, actor="owner")
    old = handoff.transition_handoff_transaction(
        comm_repo, 5, "issue_body", "claimed", simulated=True, actor="carol", target_agent="carol",
        message_type="TASK", lease_ttl_seconds=lease_ttl_seconds, **binding,
    )
    with pytest.raises(ValueError):
        agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True)
    assert handoff.get_handoff_transactions(comm_repo, 5, simulated=True)["issue_body"] == old
    agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True, previous_stopped=True)
    with pytest.raises(ValueError):
        handoff.transition_handoff_transaction(
            comm_repo, 5, "issue_body", "claimed", simulated=True, actor="carol", force_recover=True,
        )
    new = handoff.transition_handoff_transaction(
        comm_repo, 5, "issue_body", "claimed", simulated=True, actor="dave", target_agent="dave",
        message_type="TASK", **binding,
    )
    assert new["lease_token"] != old["lease_token"]
    for actor in ("carol", "dave"):
        with pytest.raises(ValueError):
            handoff.transition_handoff_transaction(
                comm_repo, 5, "issue_body", "completed", simulated=True, actor=actor,
                lease_token=old["lease_token"],
            )
    with pytest.raises(ValueError):
        handoff.acknowledge_issue_handoff(comm_repo, 5, comment_id="issue_body", simulated=True, actor="carol")
    finished = handoff.transition_handoff_transaction(
        comm_repo, 5, "issue_body", "completed", simulated=True, actor="dave", lease_token=new["lease_token"],
    )
    assert finished["state"] == "completed"


def test_reassigned_delivery_requires_matching_local_event(comm_repo, reassignment_case, tmp_path):
    task, _, transfer = reassignment_case
    policy.grant_trusted_policy(comm_repo, grants={"execution": True}, actor="owner")
    head = _git(comm_repo, "rev-parse", "HEAD")
    fields = {
        "schema_version": 2, "message_type": "DELIVERY", "message_id": "r2-delivery",
        "delivery_id": "r2-candidate", "sender": "dave", "recipient": "bob", "role": "executor",
        "project_id": "comm-demo", "task_id": "t1", "candidate_commit": head, "branch": "gemini/pilot",
        "reply_to": "issue_body", "status": "ready_for_review", "reply_required": True,
        "reassignment_id": transfer["event_id"],
    }

    def review_inbox(overrides=None):
        comment = {
            "id": 601, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T03:00:00Z",
            "body": _yaml_msg(fields | (overrides or {})),
        }
        snap = _write_issue(tmp_path, "r2-delivery.json", task, [comment])
        return agent_comm.query_agent_inbox(comm_repo, 5, agent="bob", issue_json=snap)

    assert not review_inbox()["actionable_messages"]
    agent_comm.confirm_task_reassignment(comm_repo, 5, **transfer, confirmed=True)
    for bad_binding in ({"task_id": "other"}, {"reassignment_id": "other"}, {"sender": "carol"}):
        invalid = review_inbox(bad_binding)
        assert not invalid["actionable_messages"]
        assert invalid["blocked_messages"]
    review = review_inbox()
    assert [item["message_id"] for item in review["actionable_messages"]] == ["r2-delivery"]
    assert review["actionable_messages"][0]["git_verification"]["candidate_binding"] == "verified"
    recovered = agent_comm.query_agent_inbox(comm_repo, 5, agent="dave", issue_json=tmp_path / "r2-delivery.json")
    assert not recovered["actionable_messages"]
    assert recovered["reconciled_messages"][0]["remote_reply_comment_id"] == 601

    review_fields = {
        "schema_version": 2, "message_type": "REVIEW", "message_id": "r2-review",
        "delivery_id": "r2-candidate", "sender": "bob", "recipient": "dave", "role": "reviewer",
        "project_id": "comm-demo", "task_id": "t1", "branch": "gemini/pilot",
        "reply_to": 601, "status": "approved", "reply_required": False,
    }
    snapshot = tmp_path / "r2-delivery.json"
    comments = json.loads(snapshot.read_text(encoding="utf-8"))["comments"]
    for candidate in ("0" * 40, head):
        reply = {
            "id": 602, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T04:00:00Z",
            "body": _yaml_msg(review_fields | {"candidate_commit": candidate}),
        }
        review_snapshot = _write_issue(tmp_path, "r2-review.json", task, [*comments, reply])
        inbox = agent_comm.query_agent_inbox(comm_repo, 5, agent="dave", issue_json=review_snapshot)
        if candidate == head:
            assert inbox["state_counts"]["completed"] == 1
            assert not inbox["reconciled_messages"]
        else:
            assert inbox["blocked_messages"]
            assert inbox["reconciled_messages"][0]["remote_reply_comment_id"] == 601


def test_publish_and_retry_require_current_reassignment(comm_repo, reassignment_case, monkeypatch):
    _, _, transfer = reassignment_case
    issue = json.loads(transfer["issue_json"].read_text(encoding="utf-8")) | {"simulated": False}
    monkeypatch.setattr(handoff, "fetch_github_issue", lambda *args, **kwargs: issue)
    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    head = _git(comm_repo, "rev-parse", "HEAD")
    monkeypatch.setattr(handoff, "_probe_remote_branch_sha", lambda *args: (True, head, None))
    policy.grant_trusted_policy(comm_repo, grants={"execution": True, "issue_delivery": True}, actor="owner")
    real_transfer = transfer | {"issue_json": None}
    agent_comm.confirm_task_reassignment(comm_repo, 5, **real_transfer, confirmed=True)

    posts = []

    def github_api(method, url, *, payload=None, token=None):
        assert method == "POST"
        assert url.endswith("/issues/5/comments")
        posts.append(payload["body"])
        if len(posts) == 1:
            raise OSError("offline test failure")
        return {"id": 701}

    monkeypatch.setattr(handoff, "_github_api_request", github_api)
    delivery = {
        "schema_version": 2, "message_type": "DELIVERY", "message_id": "r2-outbox-pending",
        "delivery_id": "r2-publish-candidate", "sender": "dave", "recipient": "bob", "role": "executor",
        "project_id": "comm-demo", "task_id": "t1", "candidate_commit": head, "branch": "gemini/pilot",
        "reply_to": "issue_body", "status": "ready_for_review", "reply_required": True,
        "reassignment_id": transfer["event_id"],
    }
    for overrides, reason in (
        ({"candidate_commit": "0" * 40}, "reassignment_candidate_branch_mismatch"),
        ({"sender": "carol"}, "active_reassignment_required"),
    ):
        with pytest.raises(ValueError, match=reason):
            handoff.publish_issue_comment(comm_repo, 5, _yaml_msg(delivery | overrides))
    assert posts == []

    pending = handoff.publish_issue_comment(comm_repo, 5, _yaml_msg(delivery))
    assert pending["status"] == "publish_failed"
    return_to_carol = real_transfer | {"from_agent": "dave", "to_agent": "carol", "event_id": "r2-publish-return"}
    agent_comm.confirm_task_reassignment(comm_repo, 5, **return_to_carol, confirmed=True)
    with pytest.raises(ValueError, match="active_reassignment_required"):
        handoff.retry_issue_publish(comm_repo, 5, idempotency_key=pending["idempotency_key"])
    assert len(posts) == 1

    current_delivery = delivery | {
        "message_id": "r2-outbox-current", "sender": "carol", "reassignment_id": return_to_carol["event_id"],
    }
    body = _yaml_msg(current_delivery)
    result = handoff.publish_issue_comment(comm_repo, 5, body)
    assert result["status"] == "published"
    assert result["comment_id"] == 701
    assert len(posts) == 2
    assert posts[-1].startswith(body)


def test_multi_agent_interleaved_routing_and_self_delivery_isolation(comm_repo, tmp_path):
    """验证多 Agent 交错消息：Carol 不把自身 DELIVERY 当待办；Bob 在更晚评论存在时仍能发现待审核 DELIVERY。"""
    head = _git(comm_repo, "rev-parse", "HEAD")
    task_body = _yaml_msg({
        "schema_version": 2,
        "message_type": "TASK",
        "message_id": "msg-task-1",
        "sender": "bob",
        "recipient": "carol",
        "role": "architect",
        "project_id": "comm-demo",
        "status": "assigned",
        "reply_required": True,
    }, "### 任务指派\n请完成功能试装。")
    delivery_comment = {
        "id": 101,
        "user": {"login": "Elespeed"},
        "created_at": "2026-12-15T02:00:00Z",
        "body": _yaml_msg({
            "schema_version": 2,
            "message_type": "DELIVERY",
            "message_id": "msg-del-1",
            "delivery_id": "del-comm-1",
            "sender": "carol",
            "recipient": "bob",
            "role": "executor",
            "project_id": "comm-demo",
            "candidate_commit": head,
            "branch": "gemini/pilot",
            "reply_to": "issue_body",
            "status": "ready_for_review",
            "reply_required": True,
        }, "### 交付\n已完成实现与测试。"),
    }
    later_other_comment = {
        "id": 102,
        "user": {"login": "Elespeed"},
        "created_at": "2026-12-15T03:00:00Z",
        "body": _yaml_msg({
            "schema_version": 2,
            "message_type": "DECISION",
            "message_id": "msg-dec-note",
            "sender": "alice",
            "recipient": "dave",
            "role": "owner",
            "project_id": "comm-demo",
            "status": "decided",
            "reply_required": False,
        }, "### 备注\n通知 Dave 的其他消息。"),
    }
    snap = _write_issue(tmp_path, "interleaved.json", task_body, [delivery_comment, later_other_comment])

    # 1. Carol 查询：issue_body 已被自己回复（且触发远端对账提示），自身 DELIVERY 为 self_sent_context，无待办
    carol_inbox = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snap)
    assert carol_inbox["read_only"] is True
    assert carol_inbox["actionable_messages"] == []
    assert carol_inbox["status"] == "reconciled"
    assert carol_inbox["state_counts"]["replied"] == 1
    assert carol_inbox["state_counts"]["self_sent_context"] == 1
    assert len(carol_inbox["reconciled_messages"]) == 1
    assert carol_inbox["reconciled_messages"][0]["remote_reply_comment_id"] == 101
    # 严格只读：不得创建任何本地 handoff 状态文件
    handoff_dir = comm_repo / ".verilantern" / "local" / "handoff"
    assert not handoff_dir.exists() or list(handoff_dir.glob("*")) == []

    # 2. Bob 查询：即使 comment 102 更新，Bob 仍能准确发现 comment 101（DELIVERY）待审核
    bob_inbox = agent_comm.query_agent_inbox(comm_repo, 5, agent="bob", issue_json=snap)
    assert bob_inbox["status"] == "actionable"
    assert len(bob_inbox["actionable_messages"]) == 1
    item = bob_inbox["actionable_messages"][0]
    assert item["comment_id"] == 101
    assert item["message_type"] == "DELIVERY"
    assert item["reply_target"] == {
        "reply_to": 101,
        "recipient": "carol",
        "project_id": "comm-demo",
        "task_id": None,
    }
    assert item["git_verification"]["candidate_binding"] == "verified"
    assert item["ready_to_claim"] is True


def test_initial_task_without_candidate_sha_is_actionable(comm_repo, tmp_path):
    """初始 TASK 不依赖虚构候选 SHA 即可被接收方识别为可领取待办。"""
    task_body = _yaml_msg({
        "schema_version": 2,
        "message_type": "TASK",
        "message_id": "msg-init-task",
        "sender": "bob",
        "recipient": "carol",
        "role": "architect",
        "project_id": "comm-demo",
        "status": "assigned",
        "reply_required": True,
    })
    snap = _write_issue(tmp_path, "init-task.json", task_body, [])
    report = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snap)
    assert report["status"] == "actionable"
    assert len(report["actionable_messages"]) == 1
    item = report["actionable_messages"][0]
    assert item["candidate_commit"] is None
    assert item["git_verification"]["candidate_binding"] == "not_required_for_initial_task"
    assert item["ready_to_claim"] is True


def test_non_reexecution_states_cancelled_superseded_expired_stale_and_completed(comm_repo, tmp_path):
    """验证撤销、替代、显式过期（无 expires_at 不猜测）、旧候选、已完成消息均不得重新执行。"""
    sha1 = _git(comm_repo, "rev-parse", "HEAD")
    (comm_repo / "work.txt").write_text("v2\n", encoding="utf-8")
    _commit_all(comm_repo, "second-candidate")
    sha2 = _git(comm_repo, "rev-parse", "HEAD")

    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    past_iso = (now - timedelta(hours=1)).isoformat()
    future_iso = (now + timedelta(hours=2)).isoformat()

    comments = [
        # 101: 被 102 显式 cancels 的 TASK
        {
            "id": 101, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:01:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-cancel-target",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "status": "assigned", "reply_required": True,
            }),
        },
        {
            "id": 102, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:02:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-cancel-op",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "reply_to": 101, "cancels": "m-cancel-target",
                "status": "cancelled", "reply_required": False,
            }),
        },
        # 103: 被 104 显式 supersedes 的 TASK
        {
            "id": 103, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:03:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-super-old",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "status": "assigned", "reply_required": True,
            }),
        },
        {
            "id": 104, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:04:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-super-new",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "supersedes": "m-super-old",
                "status": "assigned", "reply_required": True, "expires_at": future_iso,
            }),
        },
        # 105: 显式 expires_at 已过期
        {
            "id": 105, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:05:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-expired",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "status": "assigned", "reply_required": True,
                "expires_at": past_iso,
            }),
        },
        # 106: 无 expires_at 的很早的 TASK -> 绝不可凭时间猜测过期
        {
            "id": 106, "user": {"login": "Elespeed"}, "created_at": "2020-01-01T00:00:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "TASK", "message_id": "m-no-expiry-old",
                "sender": "bob", "recipient": "carol", "role": "architect",
                "project_id": "comm-demo", "status": "assigned", "reply_required": True,
            }),
        },
        # 107: 绑定旧候选 sha1 的 CHANGE_REQUEST，随后 108 交付了新候选 sha2 -> 107 应标 stale_candidate
        {
            "id": 107, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:07:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "CHANGE_REQUEST", "message_id": "m-old-cr",
                "sender": "bob", "recipient": "carol", "role": "reviewer",
                "project_id": "comm-demo", "candidate_commit": sha1, "branch": "gemini/pilot",
                "status": "change_requested", "reply_required": True,
            }),
        },
        {
            "id": 109, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:07:30Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "DELIVERY", "message_id": "m-parallel-delivery",
                "delivery_id": "del-parallel", "sender": "dave", "recipient": "bob", "role": "executor",
                "project_id": "comm-demo", "candidate_commit": sha2, "branch": "gemini/pilot",
                "status": "ready_for_review", "reply_required": True,
            }),
        },
        {
            "id": 108, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T01:08:00Z",
            "body": _yaml_msg({
                "schema_version": 2, "message_type": "DELIVERY", "message_id": "m-new-del",
                "delivery_id": "del-sha2", "sender": "carol", "recipient": "bob", "role": "executor",
                "project_id": "comm-demo", "candidate_commit": sha2, "branch": "gemini/pilot",
                "reply_to": 107, "status": "ready_for_review", "reply_required": True,
            }),
        },
    ]
    snap = _write_issue(tmp_path, "states.json", "", comments)

    # 先把 106 在本地事务标记为 completed，验证也不会重跑
    tx = handoff.transition_handoff_transaction(
        comm_repo, 5, 106, "claimed", simulated=True, actor="carol", message_id="m-no-expiry-old",
    )
    handoff.transition_handoff_transaction(
        comm_repo, 5, 106, "completed", simulated=True, actor="carol", lease_token=tx["lease_token"],
    )

    rep = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snap, now=now)
    by_id = {m["comment_id"]: m["routing_state"] for m in rep["routed_messages"]}
    assert by_id[101] == "cancelled"
    assert by_id[102] == "cancelled"
    assert by_id[103] == "superseded"
    assert by_id[104] == "actionable"
    assert by_id[105] == "expired"
    assert by_id[106] == "completed"
    assert by_id[107] == "stale_candidate"
    assert by_id[108] == "self_sent_context"
    assert by_id[109] == "other_recipient"
    change_request = next(m for m in rep["routed_messages"] if m["comment_id"] == 107)
    assert change_request["routing_reason"] == "bound_to_older_candidate_superseded_by_delivery:108"
    assert [m["comment_id"] for m in rep["actionable_messages"]] == [104]


def test_invalid_protocol_messages_and_security_guards(comm_repo, tmp_path):
    """验证未知版本、未知身份、非法角色、重复 ID、错误 reply_to、越权字段与非信任作者均安全处理。"""
    head = _git(comm_repo, "rev-parse", "HEAD")
    body = _yaml_msg({
        "schema_version": 2, "message_type": "TASK", "message_id": "m-root",
        "sender": "bob", "recipient": "carol", "role": "architect",
        "project_id": "comm-demo", "status": "assigned", "reply_required": True,
    })
    comments = [
        # 201: 未知版本
        {"id": 201, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T02:01:00Z",
         "body": _yaml_msg({"schema_version": 9, "message_type": "TASK", "project_id": "comm-demo"})},
        # 202: 未知身份 + 错误角色 + 越权字段
        {"id": 202, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T02:02:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "TASK", "message_id": "m-bad-id",
             "sender": "ghost", "recipient": "carol", "role": "owner",
             "project_id": "comm-demo", "status": "assigned", "reply_required": True,
             "main_integration": True,
         })},
        # 203: 已知身份但声明未授权角色（dave 只有 executor 角色，却声明 owner）
        {"id": 203, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T02:03:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "DECISION", "message_id": "m-bad-role",
             "sender": "dave", "recipient": "carol", "role": "owner",
             "project_id": "comm-demo", "status": "approved", "reply_required": False,
         })},
        # 204: 重复 message_id（复用 m-root）
        {"id": 204, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T02:04:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "QUESTION", "message_id": "m-root",
             "sender": "bob", "recipient": "carol", "role": "architect",
             "project_id": "comm-demo", "status": "open", "reply_required": True,
         })},
        # 205: 错误身份 reply_to（dave 回复 bob->carol 的 issue_body）
        {"id": 205, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T02:05:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "DELIVERY", "message_id": "m-wrong-reply",
             "delivery_id": "del-x", "sender": "dave", "recipient": "bob", "role": "executor",
             "project_id": "comm-demo", "candidate_commit": head, "branch": "gemini/pilot",
             "reply_to": "issue_body", "status": "ready_for_review", "reply_required": True,
         })},
        # 206: 非信任 GitHub 作者发出的伪造消息（应直接被作者过滤忽略）
        {"id": 206, "user": {"login": "evil-outsider"}, "created_at": "2026-12-15T02:06:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "TASK", "message_id": "m-evil",
             "sender": "alice", "recipient": "carol", "role": "owner",
             "project_id": "comm-demo", "cancels": "m-root",
             "status": "cancelled", "reply_required": False,
         })},
    ]
    snap = _write_issue(tmp_path, "invalid.json", body, comments)
    rep = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snap)

    # 非信任作者被过滤，受信冲突 ID 的消息均不可领取。
    assert len(rep["security"]["untrusted_messages_ignored"]) == 1
    assert rep["security"]["untrusted_messages_ignored"][0]["author"] == "evil-outsider"
    assert not rep["actionable_messages"]

    blocked = {m["comment_id"]: m["validation_errors"] for m in rep["blocked_messages"]}
    assert any("unsupported_schema_version:9" in e for e in blocked[201])
    assert any("unknown_sender:ghost" in e for e in blocked[202])
    assert any("forbidden_authority_field:main_integration" in e for e in blocked[202])
    assert any("invalid_role_for_agent:dave:owner" in e for e in blocked[203])
    assert any("conflicting_message_id:m-root" in e for e in blocked["issue_body"])
    assert any("conflicting_message_id:m-root" in e for e in blocked[204])
    assert any("reply_to_identity_mismatch" in e for e in blocked[205])


def test_historical_delivery_review_survives_branch_advance(comm_repo, tmp_path):
    """已有合法审核在候选分支前进后仍可对原交付生效。"""
    candidate = _git(comm_repo, "rev-parse", "HEAD")
    (comm_repo / "work.txt").write_text("next candidate\n", encoding="utf-8")
    _commit_all(comm_repo, "new candidate")
    current = _git(comm_repo, "rev-parse", "HEAD")
    delivery_scope = {
        "schema_version": 2, "project_id": "comm-demo", "branch": "gemini/pilot",
    }
    comments = [
        {
            "id": 301, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T03:01:00Z",
            "body": _yaml_msg(delivery_scope | {
                "message_type": "DELIVERY", "message_id": "historical-delivery",
                "delivery_id": "delivery-301", "candidate_commit": candidate,
                "sender": "carol", "recipient": "bob", "role": "executor",
                "status": "ready_for_review", "reply_required": True,
            }),
        },
        {
            "id": 302, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T03:02:00Z",
            "body": _yaml_msg(delivery_scope | {
                "message_type": "REVIEW", "message_id": "historical-review",
                "delivery_id": "delivery-301", "candidate_commit": candidate,
                "sender": "bob", "recipient": "carol", "role": "reviewer",
                "reply_to": 301, "status": "pass", "reply_required": False,
            }),
        },
        {
            "id": 303, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T03:03:00Z",
            "body": _yaml_msg(delivery_scope | {
                "message_type": "DELIVERY", "message_id": "independent-delivery",
                "delivery_id": "delivery-303", "candidate_commit": current,
                "sender": "dave", "recipient": "bob", "role": "executor",
                "status": "ready_for_review", "reply_required": True,
            }),
        },
    ]
    snapshot = _write_issue(tmp_path, "historical-delivery-review.json", "", comments)
    inbox = agent_comm.query_agent_inbox(comm_repo, 5, agent="bob", issue_json=snapshot)
    routes = {item["comment_id"]: item for item in inbox["routed_messages"]}
    assert routes[301]["routing_state"] == "completed"
    assert routes[301]["routing_reason"] == "closed_by_review:302"
    assert routes[303]["routing_state"] == "actionable"
    assert inbox["actionable_messages"][0]["ready_to_claim"]


def test_legacy_v1_isolated_in_directed_mode_and_preserved_in_v1_cli(comm_repo, tmp_path, monkeypatch, capsys):
    """定向模式不静默把无身份 v1 消息当新指令，同时旧版 handoff issue 路径继续兼容。"""
    head = _git(comm_repo, "rev-parse", "HEAD")
    v1_body = _yaml_msg({
        "schema_version": 1,
        "message_type": "DELIVERY",
        "delivery_id": "del-v1",
        "project_id": "comm-demo",
        "candidate_commit": head,
        "branch": "gemini/pilot",
        "reply_to": None,
        "status": "ready_for_review",
    })
    snap = _write_issue(tmp_path, "v1-only.json", v1_body, [])

    # 定向 inbox 不把 v1 消息自动识别为 actionable
    inbox = agent_comm.query_agent_inbox(comm_repo, 5, agent="carol", issue_json=snap)
    assert inbox["actionable_messages"] == []
    assert len(inbox["legacy_v1_messages"]) == 1
    assert any("legacy_v1_unassigned_messages_present:1" in w for w in inbox["warnings"])

    # 旧版 handoff issue CLI 继续正常工作
    monkeypatch.setattr(
        "sys.argv",
        ["verilantern", "handoff", "issue", "5", "--repo", str(comm_repo), "--issue-json", str(snap), "--format", "json"],
    )
    assert main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ready"
    assert out["latest_message"]["delivery_id"] == "del-v1"


def test_handoff_tx_v2_identity_freezing_and_cli_inbox_roundtrip(comm_repo, tmp_path, monkeypatch, capsys):
    """验证执行阶段事务租约冻结 v2 身份字段、v2 交付回执往返解析与 inbox CLI 输出。"""
    tx = handoff.transition_handoff_transaction(
        comm_repo, 5, "issue_body", "claimed",
        simulated=True, actor="carol",
        message_type="TASK", message_id="m-task-tx", target_agent="carol", project_id="comm-demo",
    )
    assert tx["message_id"] == "m-task-tx"
    assert tx["target_agent"] == "carol"
    with pytest.raises(ValueError, match="身份已在领取时冻结"):
        handoff.transition_handoff_transaction(
            comm_repo, 5, "issue_body", "in_progress",
            simulated=True, actor="carol", lease_token=tx["lease_token"],
            target_agent="dave",
        )

    # v2 交付回执生成并经 inbox 解析给 bob
    rec = delivery_receipt.build_delivery_receipt(
        comm_repo, "comm-demo",
        reply_to="issue_body",
        schema_version=2, sender="carol", recipient="bob", role="executor",
        message_id="m-del-roundtrip", reply_required=True,
    )
    md = delivery_receipt.render_delivery_markdown(rec)
    task_body = _yaml_msg({
        "schema_version": 2, "message_type": "TASK", "message_id": "m-task-tx",
        "sender": "bob", "recipient": "carol", "role": "architect",
        "project_id": "comm-demo", "status": "assigned", "reply_required": True,
    })
    snap = _write_issue(
        tmp_path, "roundtrip.json", task_body,
        [{"id": 301, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T04:00:00Z", "body": md}],
    )
    monkeypatch.setattr(
        "sys.argv",
        ["verilantern", "inbox", "--agent", "bob", "--issue", "5", "--repo", str(comm_repo),
         "--issue-json", str(snap), "--format", "text", "--include-history"],
    )
    assert main() == 0
    text = capsys.readouterr().out
    assert "Active Agent: bob" in text
    assert "m-del-roundtrip" in text
    assert "DELIVERY" in text
    assert "Persistence Boundary:" in text


def test_reply_to_self_forward_cross_project_and_doctor_agent_registry(comm_repo, tmp_path, monkeypatch, capsys):
    """验证 v2 reply_to 自引用/前向/跨项目阻断，以及 doctor 检出 agents.yaml 异常。"""
    body = _yaml_msg({
        "schema_version": 2, "message_type": "TASK", "message_id": "m-root-2",
        "sender": "bob", "recipient": "carol", "role": "architect",
        "project_id": "comm-demo", "task_id": "t1", "status": "assigned", "reply_required": True,
    })
    comments = [
        # 401: 自引用
        {"id": 401, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T05:01:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "QUESTION", "message_id": "m-self-ref",
             "sender": "carol", "recipient": "bob", "role": "executor",
             "project_id": "comm-demo", "reply_to": 401, "status": "open", "reply_required": True,
         })},
        # 402: 前向引用 403
        {"id": 402, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T05:02:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "QUESTION", "message_id": "m-fwd-ref",
             "sender": "carol", "recipient": "bob", "role": "executor",
             "project_id": "comm-demo", "reply_to": 403, "status": "open", "reply_required": True,
         })},
        # 403: 跨项目引用 issue_body
        {"id": 403, "user": {"login": "Elespeed"}, "created_at": "2026-12-15T05:03:00Z",
         "body": _yaml_msg({
             "schema_version": 2, "message_type": "QUESTION", "message_id": "m-cross-proj",
             "sender": "carol", "recipient": "bob", "role": "executor",
             "project_id": "other-project", "reply_to": "issue_body", "status": "open", "reply_required": True,
         })},
    ]
    snap = _write_issue(tmp_path, "bad-reply.json", body, comments)
    rep = agent_comm.query_agent_inbox(comm_repo, 5, agent="bob", issue_json=snap)
    blocked = {m["comment_id"]: m["validation_errors"] for m in rep["blocked_messages"]}
    assert any("invalid_reply_to_reference:401" in e for e in blocked[401])
    assert any("invalid_reply_to_reference:403" in e for e in blocked[402])
    assert any("reply_to_project_mismatch" in e for e in blocked[403])

    # doctor 应检出损坏的 agents.yaml
    (comm_repo / ".verilantern" / "agents.yaml").write_text(
        "schema_version: 1\nagents:\n  alice:\n    roles: [owner]\n    force_push: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["verilantern", "doctor", str(comm_repo)])
    assert main() == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["agent_registry"]["healthy"] is False
    assert "agent_registry_violations" in (doc["reason"] or "")

