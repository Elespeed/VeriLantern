"""Agent Communication v2 协议解析、定向消息路由、只读收件箱与跨会话恢复。

设计边界：
- 仅提供人工触发的只读查询与确定性路由，不引入后台轮询、Webhook、消息服务器或自动唤醒。
- 复用 ``handoff.py`` 的 GitHub Issue 读取、可信作者过滤、本地事务锁/租约与 ``policy.py`` 授权隔离，
  不建立平行状态机；查询阶段（``query_agent_inbox``）严格只读，不修改任何本地状态或授权。
- 逻辑身份（``sender`` / ``recipient`` / ``role``）仅用于路由与协作分工，绝不作为认证凭据或权限升级依据；
  Issue 评论绝不授予执行、修改、推送、发布或合并授权。
- 保持 v1 无身份消息独立兼容路径；在定向模式中不会静默把无法归属的 v1 消息视为给自己的新指令。
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import agent_identity, context_builder, handoff, lifecycle, policy, scheduler
from . import state_aggregator as agg, storage

V1_MESSAGE_TYPES = frozenset({"DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION"})
V2_MESSAGE_TYPES = frozenset({"TASK", "DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION"})
_CANDIDATE_REQUIRED_TYPES = frozenset({"DELIVERY", "REVIEW", "CHANGE_REQUEST"})

V2_ALLOWED_STATUSES: dict[str, frozenset[str]] = {
    "TASK": frozenset({"assigned", "in_progress", "cancelled", "superseded", "expired", "completed"}),
    "DELIVERY": frozenset({
        "ready_for_review", "review_requested", "incomplete", "blocked", "merged",
        "superseded", "cancelled", "withdrawn",
    }),
    "REVIEW": frozenset({"approved", "pass", "approve_with_limitations", "change_requested", "fail", "rejected"}),
    "CHANGE_REQUEST": frozenset({"change_requested", "open", "superseded", "cancelled", "resolved"}),
    "QUESTION": frozenset({"open", "pending", "answered", "cancelled", "superseded"}),
    "DECISION": frozenset({"approved", "rejected", "cancelled", "superseded", "closed", "completed", "accepted", "decided"}),
}

_V2_ALLOWED_FIELDS = frozenset({
    "schema_version", "message_type", "message_id", "sender", "recipient", "role",
    "project_id", "task_id", "delivery_id", "candidate_commit", "frozen_source_commit",
    "branch", "remote_sha", "reply_to", "status", "reply_required", "reviewer",
    "supersedes", "cancels", "expires_at", "objective_sha256", "reassignment_id",
})

_FORBIDDEN_AUTHORITY_FIELDS = frozenset({
    "execution", "branch_publication", "issue_delivery", "main_integration",
    "branch_delete", "force_push", "authorized", "allow_execution",
    "allow_branch_publication", "allow_issue_delivery", "allow_main_integration",
    "bypass_gates", "skip_review", "grants", "permissions", "auto_merge",
})

_CANCELLED_STATUSES = frozenset({"cancelled", "withdrawn"})
_COMPLETED_DECISION_STATUSES = frozenset({"approved", "closed", "completed", "accepted"})
_COMPLETED_REVIEW_STATUSES = frozenset({"approved", "pass"})


def _scalar_str(val) -> str | None:
    return val.strip() if isinstance(val, str) and val.strip() else None


def _parse_iso_utc(value: str) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def _valid_v2_reply_to(value) -> bool:
    if value is None:
        return True
    if value == "issue_body":
        return True
    return type(value) is int and value > 0


def _looks_like_protocol_block(block: str) -> bool:
    return ("schema_version:" in block) or ("message_type:" in block)


def _extract_protocol_message(
    body: str,
    *,
    comment_id: int | str,
    author: str | None,
    created_at: str | None,
    is_body: bool = False,
    registry: dict | None = None,
) -> dict | None:
    """从 Issue 正文或评论中解析 v1/v2 结构化协议消息；发现非法版本/身份/字段时显式记录错误而非静默跳过。"""
    if not isinstance(body, str) or not body.strip():
        return None
    for match in handoff._YAML_BLOCK_RE.finditer(body):
        block = match.group(1)
        try:
            doc = storage.parse_doc_bytes(block.encode("utf-8"), ".yaml", f"issue:{comment_id}")
        except ValueError:
            if _looks_like_protocol_block(block):
                return {
                    "comment_id": comment_id,
                    "is_body": is_body,
                    "author": author,
                    "created_at": created_at,
                    "schema_version": None,
                    "message_type": None,
                    "directed": False,
                    "validation_errors": ["malformed_protocol_yaml_block"],
                    "raw_header": {},
                    "headings": [],
                    "body_excerpt": "",
                    "body_truncated": False,
                }
            continue

        if "schema_version" not in doc and "message_type" not in doc:
            continue

        headings = [
            context_builder.redact_sensitive(line.lstrip("#").strip())
            for line in body.splitlines()
            if line.strip().startswith("### ")
        ][:20]
        after_yaml = body[match.end():].strip()
        sanitized_body = context_builder.redact_sensitive(after_yaml)
        truncated = len(sanitized_body) > handoff._MAX_BODY_EXCERPT_CHARS
        body_excerpt = (
            sanitized_body[:handoff._MAX_BODY_EXCERPT_CHARS] + "\n...[TRUNCATED_FOR_HANDOFF]"
            if truncated
            else sanitized_body
        )
        redacted_doc = context_builder._redact_obj(doc)
        ver = doc.get("schema_version")

        if type(ver) is not int or ver not in (1, 2):
            return {
                "comment_id": comment_id,
                "is_body": is_body,
                "author": author,
                "created_at": created_at,
                "schema_version": ver if isinstance(ver, (int, str)) else str(type(ver).__name__),
                "message_type": _scalar_str(redacted_doc.get("message_type")),
                "message_id": _scalar_str(redacted_doc.get("message_id")),
                "project_id": _scalar_str(redacted_doc.get("project_id")),
                "task_id": _scalar_str(redacted_doc.get("task_id")),
                "directed": False,
                "validation_errors": [f"unsupported_schema_version:{ver!r}"],
                "headings": headings,
                "body_excerpt": body_excerpt,
                "body_truncated": truncated,
                "raw_header": redacted_doc,
            }

        if ver == 1:
            mtype = doc.get("message_type")
            errors: list[str] = []
            if not isinstance(mtype, str) or mtype not in V1_MESSAGE_TYPES:
                errors.append(f"invalid_v1_message_type:{mtype!r}")
            raw_reply = redacted_doc.get("reply_to")
            reply_val = raw_reply if handoff._valid_reply_to(raw_reply) else None
            if raw_reply is not None and reply_val is None:
                errors.append("invalid_reply_to_reference:invalid_type_or_value")

            def _exact_commit(val) -> str | None:
                if val is None:
                    return None
                if isinstance(val, str):
                    return val
                return f"__invalid_type__:{type(val).__name__}"

            return {
                "comment_id": comment_id,
                "is_body": is_body,
                "author": author,
                "created_at": created_at,
                "schema_version": 1,
                "directed": False,
                "message_type": mtype if isinstance(mtype, str) else None,
                "message_id": _scalar_str(redacted_doc.get("message_id")),
                "delivery_id": _scalar_str(redacted_doc.get("delivery_id")),
                "project_id": _scalar_str(redacted_doc.get("project_id")),
                "task_id": _scalar_str(redacted_doc.get("task_id")),
                "sender": None,
                "recipient": None,
                "role": None,
                "reply_required": None,
                "candidate_commit": _exact_commit(redacted_doc.get("candidate_commit")),
                "frozen_source_commit": _exact_commit(redacted_doc.get("frozen_source_commit")),
                "branch": _scalar_str(redacted_doc.get("branch")),
                "reply_to": reply_val,
                "invalid_reply_to": raw_reply is not None and reply_val is None,
                "status": _scalar_str(redacted_doc.get("status")),
                "reviewer": _scalar_str(redacted_doc.get("reviewer")),
                "supersedes": None,
                "cancels": None,
                "expires_at": None,
                "validation_errors": errors,
                "headings": headings,
                "body_excerpt": body_excerpt,
                "body_truncated": truncated,
                "raw_header": redacted_doc,
            }

        # schema_version == 2 严格校验
        errors = []
        for key in sorted(doc.keys()):
            if key in _FORBIDDEN_AUTHORITY_FIELDS:
                errors.append(f"forbidden_authority_field:{key}")
            elif key not in _V2_ALLOWED_FIELDS:
                errors.append(f"unknown_field:{key}")

        mtype = doc.get("message_type")
        if not isinstance(mtype, str) or mtype not in V2_MESSAGE_TYPES:
            errors.append(f"invalid_message_type:{mtype!r}")
            mtype_clean = None
        else:
            mtype_clean = mtype

        message_id = _scalar_str(redacted_doc.get("message_id"))
        sender = _scalar_str(redacted_doc.get("sender"))
        recipient = _scalar_str(redacted_doc.get("recipient"))
        role = _scalar_str(redacted_doc.get("role"))
        project_id = _scalar_str(redacted_doc.get("project_id"))
        task_id = _scalar_str(redacted_doc.get("task_id"))
        status_val = _scalar_str(redacted_doc.get("status"))
        delivery_id = _scalar_str(redacted_doc.get("delivery_id"))
        branch = _scalar_str(redacted_doc.get("branch"))
        reviewer = _scalar_str(redacted_doc.get("reviewer"))
        supersedes = _scalar_str(redacted_doc.get("supersedes"))
        cancels = _scalar_str(redacted_doc.get("cancels"))
        expires_at = _scalar_str(redacted_doc.get("expires_at"))

        for fname, fval in (
            ("message_id", message_id),
            ("sender", sender),
            ("recipient", recipient),
            ("role", role),
            ("project_id", project_id),
            ("status", status_val),
        ):
            if fval is None:
                errors.append(f"missing_or_invalid_required_field:{fname}")

        raw_reply_required = doc.get("reply_required")
        if type(raw_reply_required) is not bool:
            errors.append("missing_or_invalid_required_field:reply_required")
            reply_required = None
        else:
            reply_required = raw_reply_required

        if mtype_clean and status_val is not None:
            if status_val not in V2_ALLOWED_STATUSES[mtype_clean]:
                errors.append(f"invalid_status_for_type:{mtype_clean}:{status_val}")

        # 校验逻辑身份与角色（基于仓库级注册表）
        if registry is not None:
            if not registry.get("present"):
                errors.append("agent_registry_missing")
            elif not registry.get("healthy"):
                errors.append("agent_registry_unhealthy")
            else:
                if sender is not None:
                    ok_s, err_s = agent_identity.validate_agent_role(registry, sender, role)
                    if not ok_s and err_s:
                        if err_s.startswith("unknown_agent_identity:"):
                            errors.append(f"unknown_sender:{sender}")
                        else:
                            errors.append(err_s)
                if recipient is not None:
                    ok_r, _ = agent_identity.validate_agent_role(registry, recipient)
                    if not ok_r:
                        errors.append(f"unknown_recipient:{recipient}")

        # 校验 candidate_commit / frozen_source_commit / branch / delivery_id
        raw_commit = doc.get("candidate_commit")
        if raw_commit is None:
            candidate_commit = None
            if mtype_clean in _CANDIDATE_REQUIRED_TYPES:
                errors.append(f"missing_candidate_commit_for_{mtype_clean}")
        elif isinstance(raw_commit, str) and handoff._FULL_SHA_RE.fullmatch(raw_commit):
            candidate_commit = raw_commit
        else:
            candidate_commit = raw_commit if isinstance(raw_commit, str) else f"__invalid_type__:{type(raw_commit).__name__}"
            errors.append(f"invalid_or_abbreviated_candidate_commit:{raw_commit!r}")

        raw_frozen = doc.get("frozen_source_commit")
        if raw_frozen is None:
            frozen_source_commit = None
        elif isinstance(raw_frozen, str) and handoff._FULL_SHA_RE.fullmatch(raw_frozen):
            frozen_source_commit = raw_frozen
        else:
            frozen_source_commit = raw_frozen if isinstance(raw_frozen, str) else f"__invalid_type__:{type(raw_frozen).__name__}"
            errors.append(f"invalid_or_abbreviated_frozen_source_commit:{raw_frozen!r}")

        if mtype_clean in _CANDIDATE_REQUIRED_TYPES and branch is None:
            errors.append(f"missing_branch_for_{mtype_clean}")
        if mtype_clean == "DELIVERY" and delivery_id is None:
            errors.append("missing_delivery_id_for_DELIVERY")

        # 校验 reply_to、expires_at、supersedes、cancels 类型合法性
        raw_reply = doc.get("reply_to")
        if not _valid_v2_reply_to(raw_reply):
            errors.append("invalid_reply_to_reference:invalid_type_or_value")
            reply_val = None
            invalid_reply = True
        else:
            reply_val = raw_reply
            invalid_reply = False

        if doc.get("expires_at") is not None:
            if expires_at is None or _parse_iso_utc(expires_at) is None:
                errors.append(f"invalid_expires_at:{doc.get('expires_at')!r}")

        if doc.get("supersedes") is not None and supersedes is None:
            errors.append("invalid_field_type:supersedes")
        if doc.get("cancels") is not None and cancels is None:
            errors.append("invalid_field_type:cancels")
        if doc.get("task_id") is not None and task_id is None:
            errors.append("invalid_field_type:task_id")
        reassignment_id = doc.get("reassignment_id")
        if "reassignment_id" in doc and (
            mtype_clean != "DELIVERY" or reply_val is None or _scalar_str(reassignment_id) != reassignment_id
            or reassignment_id is None or supersedes is not None or cancels is not None
        ):
            errors.append("invalid_reassignment_delivery")

        return {
            "comment_id": comment_id,
            "is_body": is_body,
            "author": author,
            "created_at": created_at,
            "schema_version": 2,
            "directed": True,
            "source_fingerprint": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "message_type": mtype_clean,
            "message_id": message_id,
            "delivery_id": delivery_id,
            "project_id": project_id,
            "task_id": task_id,
            "sender": sender,
            "recipient": recipient,
            "role": role,
            "reply_required": reply_required,
            "candidate_commit": candidate_commit,
            "frozen_source_commit": frozen_source_commit,
            "branch": branch,
            "reply_to": reply_val,
            "reassignment_id": _scalar_str(reassignment_id),
            "invalid_reply_to": invalid_reply,
            "status": status_val,
            "reviewer": reviewer,
            "supersedes": supersedes,
            "cancels": cancels,
            "expires_at": expires_at,
            "validation_errors": errors,
            "headings": headings,
            "body_excerpt": body_excerpt,
            "body_truncated": truncated,
            "raw_header": redacted_doc,
        }
    return None


def _msg_order_key(msg: dict) -> tuple[int, str, int]:
    if msg.get("is_body"):
        return (0, "", 0)
    return (1, *handoff._comment_sort_key({"created_at": msg.get("created_at"), "id": msg.get("comment_id")}))


def _task_binding(task: dict) -> dict:
    return {
        **{key: task.get(key) for key in (
            "message_id", "project_id", "task_id", "sender", "recipient", "author", "candidate_commit",
            "delivery_id", "branch",
        )},
        "comment_id": str(task["comment_id"]),
        "fingerprint": task.get("source_fingerprint"),
    }


def _reassigned_delivery_errors(msg: dict, task: dict, tx: dict) -> list[str]:
    event = tx["reassignments"][-1]
    errors = []
    if (msg.get("schema_version") != 2 or msg.get("message_type") != "DELIVERY"
            or msg.get("sender") != event["to_agent"] or msg.get("recipient") != task.get("sender")
            or msg.get("role") != "executor" or msg.get("reassignment_id") != event["event_id"]):
        errors.append("reply_to_identity_mismatch:active_reassignment_required")
    if any(msg.get(key) != task.get(key) for key in ("project_id", "task_id")):
        errors.append("reassignment_reply_scope_mismatch")
    if any(task.get(key) is not None and msg.get(key) != task[key] for key in (
        "candidate_commit", "branch", "delivery_id",
    )):
        errors.append("reassignment_reply_candidate_mismatch")
    if task.get("validation_errors") or tx["task_binding"] != _task_binding(task):
        errors.append("reassignment_task_binding_mismatch")
    return errors


def _validate_message_graph(
    trusted_messages: list[dict], sorted_comments: list[dict], transactions: dict | None = None,
) -> None:
    """对可信消息序列执行跨消息关联校验：唯一 message_id、reply_to、supersedes 与 cancels。"""
    seen_message_ids: dict[str, dict] = {}
    by_comment_id: dict[str, dict] = {}
    tx_map = transactions or {}
    # 全部已出现的评论 ID（含无协议块的普通评论），用于合法 reply_to 存在性与先后顺序判定
    all_comment_keys: list[tuple[tuple[int, str, int], str]] = [((0, "", 0), "issue_body")]
    for item in sorted_comments:
        cid = item.get("id")
        if cid is not None:
            all_comment_keys.append(((1, *handoff._comment_sort_key(item)), str(cid)))

    for msg in trusted_messages:
        errors = msg.setdefault("validation_errors", [])
        cid_str = str(msg["comment_id"])
        mkey = _msg_order_key(msg)
        own_tx = tx_map.get(cid_str, {})
        if own_tx.get("reassignments") and (
            msg.get("message_type") != "TASK" or own_tx["task_binding"] != _task_binding(msg)
        ):
            errors.append("reassignment_task_binding_mismatch")

        # 1. message_id 唯一性与冲突检测
        mid = msg.get("message_id")
        if mid is not None:
            if mid in seen_message_ids:
                prev = seen_message_ids[mid]
                same_core = (
                    prev.get("message_type") == msg.get("message_type")
                    and prev.get("sender") == msg.get("sender")
                    and prev.get("recipient") == msg.get("recipient")
                    and prev.get("project_id") == msg.get("project_id")
                )
                errors.append(f"duplicate_message_id:{mid}")
                if not same_core:
                    errors.append(f"conflicting_message_id:{mid}")
            else:
                seen_message_ids[mid] = msg

        # 2. reply_to 先后顺序、跨任务与身份一致性校验
        reply_to = msg.get("reply_to")
        target_tx = tx_map.get(str(reply_to), {})
        transferred_reply = bool(target_tx.get("reassignments")) and msg.get("message_type") == "DELIVERY"
        if msg.get("reassignment_id") and not transferred_reply:
            errors.append("reassignment_not_locally_confirmed")
        if reply_to is not None and not msg.get("invalid_reply_to"):
            target_cid = str(reply_to)
            earlier_ids = {
                eid for ekey, eid in all_comment_keys
                if ekey < mkey and eid != cid_str
            }
            if target_cid not in earlier_ids:
                errors.append(f"invalid_reply_to_reference:{reply_to}")
            else:
                target_msg = by_comment_id.get(target_cid)
                if transferred_reply and target_msg is None:
                    errors.append("reassignment_task_binding_mismatch")
                if target_msg is not None:
                    if (msg.get("project_id") and target_msg.get("project_id")
                            and msg["project_id"] != target_msg["project_id"]):
                        errors.append(
                            f"reply_to_project_mismatch:target={target_msg['project_id']},actual={msg['project_id']}"
                        )
                    if (msg.get("task_id") and target_msg.get("task_id")
                            and msg["task_id"] != target_msg["task_id"]):
                        errors.append(
                            f"reply_to_task_mismatch:target={target_msg['task_id']},actual={msg['task_id']}"
                        )
                    if transferred_reply:
                        errors.extend(_reassigned_delivery_errors(msg, target_msg, target_tx))
                    elif msg.get("schema_version") == 2 and target_msg.get("schema_version") == 2:
                        m_pair = (msg.get("sender"), msg.get("recipient"))
                        t_pair = (target_msg.get("sender"), target_msg.get("recipient"))
                        t_rev = (target_msg.get("recipient"), target_msg.get("sender"))
                        owner_decision = (
                            msg.get("message_type") == "DECISION"
                            and msg.get("role") == "owner"
                            and msg.get("recipient") in {target_msg.get("sender"), target_msg.get("recipient")}
                        )
                        if m_pair != t_rev and m_pair != t_pair and not owner_decision:
                            errors.append(
                                f"reply_to_identity_mismatch:msg={msg.get('sender')}->{msg.get('recipient')},"
                                f"target={target_msg.get('sender')}->{target_msg.get('recipient')}"
                            )
                    if target_msg.get("reassignment_id") and msg.get("message_type") in {"REVIEW", "CHANGE_REQUEST"}:
                        if target_msg.get("validation_errors"):
                            errors.append("unverified_reassignment_delivery_reference")
                        if (msg.get("sender"), msg.get("recipient"), msg.get("role")) != (
                            target_msg.get("recipient"), target_msg.get("sender"), "reviewer",
                        ):
                            errors.append("reassignment_review_identity_mismatch")
                        if any(msg.get(key) != target_msg.get(key) for key in (
                            "project_id", "task_id", "candidate_commit", "branch",
                        )) or msg.get("delivery_id") not in (None, target_msg.get("delivery_id")):
                            errors.append("reassignment_review_candidate_or_scope_mismatch")

        # 3. supersedes / cancels 引用校验（必须指向更早的有效消息且同项目/同任务）
        for rel_field in ("supersedes", "cancels"):
            ref_mid = msg.get(rel_field)
            if ref_mid is None:
                continue
            target_ref = seen_message_ids.get(ref_mid)
            if target_ref is None or str(target_ref["comment_id"]) == cid_str:
                errors.append(f"invalid_{rel_field}_reference:{ref_mid}")
            else:
                if (msg.get("project_id") and target_ref.get("project_id")
                        and msg["project_id"] != target_ref["project_id"]):
                    errors.append(f"{rel_field}_project_mismatch:{ref_mid}")
                if (msg.get("task_id") and target_ref.get("task_id")
                        and msg["task_id"] != target_ref["task_id"]):
                    errors.append(f"{rel_field}_task_mismatch:{ref_mid}")

        by_comment_id[cid_str] = msg


def _same_scope(a: dict, b: dict) -> bool:
    if a.get("project_id") != b.get("project_id"):
        return False
    ta, tb = a.get("task_id"), b.get("task_id")
    if ta is not None and tb is not None and ta != tb:
        return False
    return True


def route_messages_for_agent(
    trusted_messages: list[dict],
    agent_id: str,
    *,
    transactions: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """按本地 Agent 身份与消息图计算每条消息的路由状态，避免简单选择最新评论。"""
    current_time = now or datetime.now(timezone.utc)
    tx_map = transactions or {}

    valid_v2 = [
        m for m in trusted_messages
        if m.get("schema_version") == 2 and not m.get("validation_errors")
    ]

    routed: list[dict] = []
    actionable: list[dict] = []
    blocked: list[dict] = []
    legacy_v1: list[dict] = []
    reconciled: list[dict] = []
    state_counts: dict[str, int] = {}

    def _record(msg: dict, state: str, reason: str, **extra) -> dict:
        state_counts[state] = state_counts.get(state, 0) + 1
        item = {
            "comment_id": msg.get("comment_id"),
            "is_body": msg.get("is_body"),
            "schema_version": msg.get("schema_version"),
            "message_type": msg.get("message_type"),
            "message_id": msg.get("message_id"),
            "delivery_id": msg.get("delivery_id"),
            "sender": msg.get("sender"),
            "recipient": msg.get("recipient"),
            "role": msg.get("role"),
            "project_id": msg.get("project_id"),
            "task_id": msg.get("task_id"),
            "candidate_commit": msg.get("candidate_commit"),
            "frozen_source_commit": msg.get("frozen_source_commit"),
            "branch": msg.get("branch"),
            "reply_to": msg.get("reply_to"),
            "reassignment_id": msg.get("reassignment_id"),
            "status": msg.get("status"),
            **({"reassignment_candidate_error": msg["reassignment_candidate_error"]}
               if msg.get("reassignment_candidate_error") else {}),
            "reply_required": msg.get("reply_required"),
            "created_at": msg.get("created_at"),
            "author": msg.get("author"),
            "routing_state": state,
            "routing_reason": reason,
            "validation_errors": list(msg.get("validation_errors") or []),
            "headings": list(msg.get("headings") or []),
            "body_excerpt": msg.get("body_excerpt") or "",
            "body_truncated": bool(msg.get("body_truncated")),
            **extra,
        }
        routed.append(item)
        return item

    for msg in trusted_messages:
        cid_str = str(msg.get("comment_id"))
        if msg.get("validation_errors"):
            entry = _record(msg, "invalid", "; ".join(msg["validation_errors"]))
            blocked.append(entry)
            continue

        if msg.get("schema_version") == 1:
            entry = _record(
                msg,
                "legacy_v1_unassigned",
                "v1_message_has_no_logical_identity_requires_human_confirmation_or_legacy_handoff",
            )
            legacy_v1.append(entry)
            continue

        # schema_version == 2 且结构与关联均有效
        local_tx = tx_map.get(cid_str) or {}
        transfers = local_tx.get("reassignments") or []
        assignment = {}
        if transfers:
            assignment = {
                "effective_recipient": transfers[-1]["to_agent"],
                "reassignment_id": transfers[-1]["event_id"],
                "reassignment_history": transfers,
            }
        if msg.get("sender") == agent_id:
            _record(msg, "self_sent_context", "self_sent_message_is_context_only_never_actionable", **assignment)
            continue

        effective_recipient = assignment.get("effective_recipient", msg.get("recipient"))
        if effective_recipient != agent_id:
            state = "reassigned" if transfers and any(e["from_agent"] == agent_id for e in transfers) else "other_recipient"
            _record(msg, state, f"addressed_to_other_agent:{effective_recipient}", **assignment)
            continue

        later_valid = [
            cand for cand in valid_v2
            if _msg_order_key(cand) > _msg_order_key(msg)
        ]

        # 1. 撤销（cancelled / withdrawn）
        canceller = next(
            (
                cand for cand in later_valid
                if (
                    cand.get("cancels") == msg.get("message_id")
                    or (
                        str(cand.get("reply_to")) == cid_str
                        and cand.get("status") in _CANCELLED_STATUSES
                        and (cand.get("sender") == msg.get("sender") or cand.get("role") == "owner")
                    )
                )
            ),
            None,
        )
        if msg.get("status") in _CANCELLED_STATUSES or canceller is not None:
            reason = (
                f"cancelled_by_comment:{canceller['comment_id']}"
                if canceller is not None
                else f"message_status_{msg.get('status')}"
            )
            _record(msg, "cancelled", reason, **assignment)
            continue

        # 2. 替代（superseded）
        superseder = next(
            (
                cand for cand in later_valid
                if (
                    cand.get("supersedes") == msg.get("message_id")
                    or (
                        str(cand.get("reply_to")) == cid_str
                        and cand.get("status") == "superseded"
                    )
                    or (
                        msg.get("message_type") in {"DELIVERY", "CHANGE_REQUEST"}
                        and cand.get("message_type") == msg.get("message_type")
                        and cand.get("sender") == msg.get("sender")
                        and cand.get("recipient") == msg.get("recipient")
                        and _same_scope(msg, cand)
                        and (
                            cand.get("candidate_commit") != msg.get("candidate_commit")
                            or (
                                cand.get("delivery_id") is not None
                                and cand.get("delivery_id") != msg.get("delivery_id")
                            )
                        )
                    )
                )
            ),
            None,
        )
        if msg.get("status") == "superseded" or superseder is not None:
            reason = (
                f"superseded_by_comment:{superseder['comment_id']}"
                if superseder is not None
                else "message_status_superseded"
            )
            _record(msg, "superseded", reason, **assignment)
            continue

        # 3. 过期（仅依据显式 expires_at 或 status=expired，绝不凭时间猜测）
        exp_dt = _parse_iso_utc(msg["expires_at"]) if msg.get("expires_at") else None
        if msg.get("status") == "expired" or (exp_dt is not None and current_time >= exp_dt):
            reason = (
                f"explicit_expires_at_passed:{msg.get('expires_at')}"
                if exp_dt is not None and current_time >= exp_dt
                else "message_status_expired"
            )
            _record(msg, "expired", reason, **assignment)
            continue

        # 4. 绑定旧候选（存在更新的同范围有效 DELIVERY 且 candidate_commit 不同）
        if msg.get("candidate_commit") is not None:
            newer_delivery = next(
                (
                    cand for cand in later_valid
                    if cand.get("message_type") == "DELIVERY"
                    and _same_scope(msg, cand)
                    and cand.get("candidate_commit") is not None
                    and cand.get("candidate_commit") != msg.get("candidate_commit")
                ),
                None,
            )
            if newer_delivery is not None:
                _record(
                    msg,
                    "stale_candidate",
                    f"bound_to_older_candidate_superseded_by_delivery:{newer_delivery['comment_id']}",
                    **assignment,
                )
                continue

        # 5. 已完成（本地事务 completed、消息本身终态、或被后续有效 DECISION/REVIEW 关闭）
        local_tx = tx_map.get(cid_str)
        tx_state = local_tx.get("state") if isinstance(local_tx, dict) else "new"
        closer = next(
            (
                cand for cand in later_valid
                if str(cand.get("reply_to")) == cid_str
                and (
                    (cand.get("message_type") == "DECISION" and cand.get("status") in _COMPLETED_DECISION_STATUSES)
                    or (not transfers and cand.get("message_type") == "REVIEW"
                        and cand.get("status") in _COMPLETED_REVIEW_STATUSES)
                )
            ),
            None,
        )
        if transfers and closer is None:
            deliveries = {
                str(cand["comment_id"]) for cand in later_valid
                if cand.get("reassignment_id") == assignment["reassignment_id"]
                and str(cand.get("reply_to")) == cid_str
                and not cand.get("reassignment_candidate_error")
            }
            closer = next(
                (cand for cand in later_valid
                 if str(cand.get("reply_to")) in deliveries
                 and cand.get("message_type") == "REVIEW"
                 and cand.get("status") in _COMPLETED_REVIEW_STATUSES
                 and cand.get("sender") == msg.get("sender")
                 and cand.get("recipient") == effective_recipient),
                None,
            )
        if msg.get("status") in {"completed", "closed"} or tx_state == "completed" or closer is not None:
            if tx_state == "completed":
                reason = "local_handoff_transaction_completed"
            elif closer is not None:
                reason = f"closed_by_{closer['message_type'].lower()}:{closer['comment_id']}"
            else:
                reason = f"message_status_{msg.get('status')}"
            _record(msg, "completed", reason, tx_state=tx_state, **assignment)
            continue

        # 6. 已由本 Agent 回复（并检测本地确认缺失时的远端对账需求）
        my_reply = next(
            (
                cand for cand in later_valid
                if cand.get("sender") == agent_id
                and str(cand.get("reply_to")) == cid_str
                and _same_scope(msg, cand)
                and (not transfers or cand.get("reassignment_id") == assignment["reassignment_id"])
            ),
            None,
        )
        if my_reply is not None:
            reconcile_needed = tx_state != "completed"
            candidate_error = my_reply.get("reassignment_candidate_error")
            entry = _record(
                msg,
                "replied",
                f"replied_by_self_comment:{my_reply['comment_id']}",
                tx_state=tx_state,
                remote_reply_comment_id=my_reply["comment_id"],
                remote_reply_message_id=my_reply.get("message_id"),
                remote_reply_type=my_reply.get("message_type"),
                reconciliation_needed=reconcile_needed,
                **({"reassignment_candidate_error": candidate_error} if candidate_error else {}),
                **assignment,
            )
            if reconcile_needed:
                reconciled.append({
                    "comment_id": msg.get("comment_id"),
                    "message_id": msg.get("message_id"),
                    "project_id": msg.get("project_id"),
                    "task_id": msg.get("task_id"),
                    "local_tx_state": tx_state,
                    "remote_reply_comment_id": my_reply["comment_id"],
                    "remote_reply_message_id": my_reply.get("message_id"),
                    "remote_reply_type": my_reply.get("message_type"),
                    **({"reassignment_candidate_error": candidate_error} if candidate_error else {}),
                    "recommendation": (
                        "远端 Issue 已存在本 Agent 的有效回复，但本地交接事务未标记 completed；"
                        "请先核对远端回复并按需补齐本地事务记录，避免重复执行或重复发送。"
                    ),
                })
            continue

        # 7. 明确无需回复且属于纯告知类消息
        if msg.get("reply_required") is False and msg.get("message_type") in {"REVIEW", "DECISION", "QUESTION"}:
            _record(msg, "no_action_required", "reply_required_false_informational_message", tx_state=tx_state)
            continue

        # 8. 可处理（actionable）
        reply_target = {
            "reply_to": msg.get("comment_id"),
            "recipient": msg.get("sender"),
            "project_id": msg.get("project_id"),
            "task_id": msg.get("task_id"),
        }
        if transfers:
            reply_target["reassignment_id"] = assignment["reassignment_id"]
        entry = _record(
            msg,
            "actionable",
            "directed_to_active_agent_pending_action",
            tx_state=tx_state,
            tx_recoverable=bool(transfers) or tx_state in handoff._RECOVERABLE_STATES,
            reply_target=reply_target,
            **assignment,
        )
        actionable.append(entry)

    return {
        "routed_messages": routed,
        "actionable_messages": actionable,
        "blocked_messages": blocked,
        "legacy_v1_messages": legacy_v1,
        "reconciled_messages": reconciled,
        "state_counts": state_counts,
    }


def _verify_message_git(
    repo_path: Path,
    msg: dict,
    *,
    simulated: bool,
    git_info: dict,
) -> tuple[dict, list[str]]:
    """按消息类型核验候选提交与分支绑定：初始 TASK 不要求虚构候选 SHA，DELIVERY/REVIEW/CHANGE_REQUEST 严格核验。"""
    mtype = msg.get("message_type")
    expected_commit = msg.get("candidate_commit")
    expected_branch = msg.get("branch")
    local_branch = git_info.get("branch")
    local_head = git_info.get("head_commit")
    stop_reasons: list[str] = []

    if not git_info.get("status_ok") or not local_head:
        stop_reasons.append("git_head_or_status_probe_failed")

    require_candidate = mtype in _CANDIDATE_REQUIRED_TYPES or expected_commit is not None
    if not require_candidate:
        return {
            "candidate_binding": "not_required_for_initial_task" if mtype == "TASK" else "not_required",
            "expected_branch": expected_branch,
            "local_branch": local_branch,
            "expected_candidate_commit": None,
            "local_head": local_head,
            "remote_branch_commit": None,
            "remote_probe_mode": "not_required",
            "head_relation": "not_required",
            "source_clean": git_info.get("source_clean"),
            "dirty_source_paths": git_info.get("dirty_source_paths", []),
        }, stop_reasons

    commit_exists = False
    if not isinstance(expected_commit, str) or not handoff._FULL_SHA_RE.fullmatch(expected_commit):
        stop_reasons.append(f"invalid_or_abbreviated_candidate_commit:{expected_commit!r}")
    else:
        rc_c, resolved_c = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"{expected_commit}^{{commit}}")
        commit_exists = rc_c == 0 and resolved_c == expected_commit
        if not commit_exists:
            stop_reasons.append(f"candidate_commit_not_found_locally:{expected_commit}")

    if isinstance(expected_branch, str) and expected_branch.strip():
        if local_branch != expected_branch:
            stop_reasons.append(f"branch_mismatch:local={local_branch},expected={expected_branch}")
    elif mtype in _CANDIDATE_REQUIRED_TYPES:
        stop_reasons.append("missing_branch_in_issue_message")

    remote_ref_sha = None
    remote_probe_mode = "skipped_simulated" if simulated else "live_ls_remote"
    if isinstance(expected_branch, str) and expected_branch.strip():
        if simulated:
            rc_r, rsha = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"origin/{expected_branch}^{{commit}}")
            if rc_r == 0 and rsha:
                remote_ref_sha = rsha
        else:
            ok_remote, rsha, rerr = handoff._probe_remote_branch_sha(repo_path, expected_branch)
            if not ok_remote:
                stop_reasons.append(f"remote_branch_probe_failed:{rerr}")
            elif rsha is None:
                stop_reasons.append(f"remote_branch_not_found:{expected_branch}")
            else:
                remote_ref_sha = rsha
                if commit_exists and rsha != expected_commit:
                    stop_reasons.append(
                        f"remote_branch_mismatch:origin={rsha[:12]},issue={expected_commit[:12]}"
                    )

    head_relation = "unknown"
    if commit_exists and local_head:
        if local_head == expected_commit:
            head_relation = "exact_match"
        else:
            rc_anc, _ = lifecycle._git_run(repo_path, "merge-base", "--is-ancestor", expected_commit, local_head)
            if rc_anc == 0:
                head_relation = "local_ahead_of_issue_candidate"
                stop_reasons.append(
                    f"head_commit_ahead_of_issue_candidate:local={local_head[:12]},expected={expected_commit[:12]}"
                )
            else:
                head_relation = "diverged_or_behind"
                stop_reasons.append(
                    f"head_commit_mismatch:local={local_head[:12]},expected={expected_commit[:12]}"
                )

    if not git_info.get("source_clean"):
        stop_reasons.append(f"dirty_source_worktree:{git_info.get('dirty_source_paths')}")
    elif not git_info.get("clean"):
        stop_reasons.append(f"dirty_delivery_worktree:{git_info.get('dirty_paths')}")

    return {
        "candidate_binding": "verified" if not stop_reasons else "blocked",
        "expected_branch": expected_branch,
        "local_branch": local_branch,
        "expected_candidate_commit": expected_commit,
        "local_head": local_head,
        "remote_branch_commit": remote_ref_sha,
        "remote_probe_mode": remote_probe_mode,
        "head_relation": head_relation,
        "source_clean": git_info.get("source_clean"),
        "dirty_source_paths": git_info.get("dirty_source_paths", []),
    }, stop_reasons


def _build_minimal_project_context(
    repo_path: Path,
    project_id: str | None,
    *,
    task_id: str | None = None,
    workspace: Path | None = None,
    max_context_chars: int = 8000,
) -> tuple[dict | None, list[str]]:
    """按需构建受控项目/任务最小上下文，绝不修改托管状态。"""
    if not project_id:
        return None, []
    try:
        storage.managed_project_dir(repo_path, project_id)
    except ValueError:
        return {"project_exists": False, "project_id": project_id}, []

    warnings: list[str] = []
    proj_agg = agg.aggregate_project(repo_path, project_id, workspace=workspace, write=False)
    sched = scheduler.schedule_project(repo_path, project_id, workspace=workspace)
    target_tid = task_id if task_id else (sched.get("ready") or [None])[0]
    if target_tid is None:
        for tid in sched.get("order", []):
            if proj_agg["summary"]["tasks"].get(tid, {}).get("status") != "completed":
                target_tid = tid
                break

    next_ctx = None
    if target_tid:
        try:
            bundle = context_builder.build_context(
                repo_path, project_id, target_tid,
                workspace=workspace, max_chars=max_context_chars, use_cache=False,
            )
            next_ctx = {
                "task_id": target_tid,
                "compact_text": context_builder.render_compact_text(bundle),
                "used_chars": bundle.get("budget", {}).get("used_chars"),
            }
        except ValueError as exc:
            warnings.append(f"context_build_warning({target_tid}):{exc}")

    return {
        "project_exists": True,
        "project_id": project_id,
        "project_status": proj_agg.get("status"),
        "project_healthy": proj_agg.get("healthy"),
        "total_tasks": proj_agg["summary"]["total_tasks"],
        "ready_tasks": sched.get("ready", []),
        "completed_tasks": sched.get("completed", []),
        "next_task_context": next_ctx,
    }, warnings


def _load_issue_messages(issue_number, resolved_gh_repo, issue_json, allowed_authors, registry):
    payload = handoff.fetch_github_issue(resolved_gh_repo, issue_number, issue_json=issue_json)
    issue = payload["issue"]
    raw_comments = [c for c in payload["comments"] if isinstance(c, dict)]
    sorted_comments = sorted(raw_comments, key=handoff._comment_sort_key)

    all_messages: list[dict] = []
    body_msg = _extract_protocol_message(
        issue.get("body") or "",
        comment_id="issue_body",
        author=handoff._extract_login(issue.get("user")),
        created_at=issue.get("created_at"),
        is_body=True,
        registry=registry,
    )
    if body_msg:
        all_messages.append(body_msg)

    for item in sorted_comments:
        cid = item.get("id")
        msg = _extract_protocol_message(
            item.get("body") or "",
            comment_id=cid if cid is not None else "unknown",
            author=handoff._extract_login(item.get("user")),
            created_at=item.get("created_at"),
            is_body=False,
            registry=registry,
        )
        if msg:
            all_messages.append(msg)

    # 1. 先校验受信任 GitHub 作者（防止非信任作者干扰或伪造路由）
    repo_owner = resolved_gh_repo.split("/", 1)[0]
    trusted_set = (
        {a.strip().casefold() for a in allowed_authors if isinstance(a, str) and a.strip()}
        if allowed_authors
        else {repo_owner.casefold()}
    )
    trusted_messages: list[dict] = []
    untrusted_messages: list[dict] = []
    for msg in all_messages:
        author = msg.get("author")
        if author and author.casefold() in trusted_set:
            trusted_messages.append(msg)
        else:
            untrusted_messages.append({
                "comment_id": msg.get("comment_id"),
                "author": author or "unknown",
                "schema_version": msg.get("schema_version"),
                "message_type": msg.get("message_type"),
                "message_id": msg.get("message_id"),
            })

    return payload, sorted_comments, all_messages, trusted_messages, untrusted_messages, trusted_set


def _reassignment_issue(repo_path, github_repo, issue_json):
    origin = handoff.detect_github_repo(repo_path)
    gh_repo = github_repo or origin
    if not gh_repo:
        raise ValueError("转交须指定可核验的 GitHub 仓库")
    if issue_json is None and (not origin or origin.casefold() != gh_repo.casefold()):
        raise ValueError("转交仓库须与 GitHub origin 一致")
    return gh_repo


def _reassignment_candidate_error(repo_path, branch, candidate_commit, *, simulated):
    """以实际分支引用验证转交交付，离线快照仅检查本地 Git 引用。"""
    if simulated:
        rc, ref = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")
        if rc != 0:
            rc, ref = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
        if rc != 0:
            return "reassignment_candidate_branch_unavailable"
    else:
        ok, ref, _ = handoff._probe_remote_branch_sha(repo_path, branch)
        if not ok or ref is None:
            return "reassignment_candidate_branch_unavailable"
    if ref != candidate_commit:
        return "reassignment_candidate_branch_mismatch"
    return None


def _load_reassignment_task(repo_path, issue_number, gh_repo, issue_json, allowed_authors, comment_id, tx_map):
    registry = agent_identity.load_agent_registry(repo_path)
    payload, comments, _, trusted, _, _ = _load_issue_messages(
        issue_number, gh_repo, issue_json, allowed_authors, registry,
    )
    issue = payload["issue"]
    actual_number = issue.get("number", issue.get("issue_number"))
    if actual_number is not None and actual_number != issue_number:
        raise ValueError("转交 Issue 编号与消息来源不匹配")
    if issue_json is None and issue.get("state") != "open":
        raise ValueError("转交需要仍处于打开状态的 Issue")
    _validate_message_graph(trusted, comments, tx_map)
    tasks = [msg for msg in trusted if str(msg["comment_id"]) == str(comment_id)]
    if (len(tasks) != 1 or tasks[0].get("schema_version") != 2
            or tasks[0].get("message_type") != "TASK" or tasks[0].get("validation_errors")):
        raise ValueError("转交须引用唯一且有效的受信 v2 TASK")
    task = tasks[0]
    if sum(msg.get("message_id") == task["message_id"] for msg in trusted) != 1:
        raise ValueError("转交原任务的消息 ID 冲突")
    return registry, task, trusted


def confirm_task_reassignment(
    repo, issue_number: int, *, comment_id: int | str, message_id: str, project_id: str,
    from_agent: str, to_agent: str, event_id: str, reason: str, task_id: str | None = None,
    confirmed: bool = False, previous_stopped: bool = False, github_repo: str | None = None,
    allowed_authors: list[str] | tuple[str, ...] | None = None, issue_json: Path | str | None = None,
) -> dict:
    """在本地显式确认任务转交，沿用现有交接事务和租约锁。"""
    if confirmed is not True:
        raise ValueError("转交需要当前会话显式用户确认")
    if not _valid_v2_reply_to(comment_id) or comment_id is None:
        raise ValueError("转交须引用原 TASK 评论")
    if any(_scalar_str(value) is None or _scalar_str(value) != value for value in (
        message_id, project_id, from_agent, to_agent, event_id, reason,
    )) or from_agent == to_agent:
        raise ValueError("转交须提供有效的不同执行身份、任务范围、事件 ID 和原因")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    gh_repo = _reassignment_issue(repo_path, github_repo, issue_json)
    simulated = issue_json is not None
    state_file, lock_file = handoff._handoff_state_path(
        repo_path, gh_repo, issue_number, simulated=simulated, create=True,
    )
    with storage.file_lock_retry(lock_file):
        allowed, why = policy.is_action_authorized(repo_path, "execution")
        if not allowed:
            raise ValueError(f"转交需要受信任本地执行授权: {why}")
        current, corrupted = handoff._read_handoff_state_locked(
            state_file, gh_repo, issue_number, simulated=simulated,
        )
        if corrupted or current is None:
            raise ValueError(f"交接状态记录已损坏: {state_file.name}")
        tx_map = current["transactions"]
        registry, task, trusted = _load_reassignment_task(
            repo_path, issue_number, gh_repo, issue_json, allowed_authors, comment_id, tx_map,
        )
        if (task["message_id"], task["project_id"], task.get("task_id")) != (message_id, project_id, task_id):
            raise ValueError("转交范围与原任务的消息、项目或任务 ID 不匹配")
        if (not all(agent_identity.validate_agent_role(registry, agent, "executor")[0]
                    for agent in (from_agent, to_agent)) or to_agent == task["sender"]):
            raise ValueError("转交要求已登记的 executor，且接手者须区别于原任务发送方")
        cid = str(comment_id)
        tx = tx_map.get(cid, {})
        history = tx.get("reassignments", [])
        event = {
            "event_id": event_id,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "reason": context_builder.redact_sensitive(reason),
        }
        for other_cid, other_tx in tx_map.items():
            for previous in other_tx.get("reassignments", []):
                if previous["event_id"] == event_id:
                    if other_cid != cid or any(previous.get(key) != value for key, value in event.items()):
                        raise ValueError("转交事件 ID 已存在且内容冲突")
                    return {**tx["task_binding"], **previous, "already_confirmed": True}
        active = history[-1]["to_agent"] if history else task["recipient"]
        if from_agent != active:
            raise ValueError(f"旧执行者与任务当前责任人不匹配: {active}")
        routing = route_messages_for_agent(trusted, from_agent, transactions=tx_map)
        if not any(str(item["comment_id"]) == cid for item in routing["actionable_messages"]):
            raise ValueError("原任务当前不可转交，请先核对终态或已有有效回复")
        event["confirmed_at"] = handoff._now_iso()
        binding = _task_binding(task)
        handoff._record_reassignment(
            current, comment_id, binding, event, previous_stopped=previous_stopped is True,
        )
        storage.write_doc(state_file, current)
    return {**binding, **event, "already_confirmed": False}


@contextmanager
def guard_reassignment_delivery(
    repo, issue_number: int, *, reply_to: int | str, reassignment_id: str | None,
    sender: str | None, recipient: str | None, role: str | None, project_id: str,
    task_id: str | None = None, candidate_commit: str | None = None, branch: str | None = None,
    delivery_id: str | None = None, github_repo: str | None = None,
    allowed_authors: list[str] | tuple[str, ...] | None = None, issue_json: Path | str | None = None,
):
    """使用同一交接锁围住回复发送，并验证转交回复的本地登记与原消息绑定。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    gh_repo = _reassignment_issue(repo_path, github_repo, issue_json)
    simulated = issue_json is not None
    state_file, lock_file = handoff._handoff_state_path(
        repo_path, gh_repo, issue_number, simulated=simulated, create=True,
    )
    with storage.file_lock_retry(lock_file):
        current, corrupted = handoff._read_handoff_state_locked(
            state_file, gh_repo, issue_number, simulated=simulated,
        )
        if corrupted or current is None:
            raise ValueError(f"交接状态记录已损坏: {state_file.name}")
        tx_map = current["transactions"]
        tx = tx_map.get(str(reply_to), {})
        if reassignment_id is None and not tx.get("reassignments"):
            yield
            return
        if not tx.get("reassignments"):
            raise ValueError("reassignment_not_locally_confirmed")
        registry, task, trusted = _load_reassignment_task(
            repo_path, issue_number, gh_repo, issue_json, allowed_authors, reply_to, tx_map,
        )
        if not agent_identity.validate_agent_role(registry, sender, role)[0]:
            raise ValueError("转交交付须使用已登记的执行者身份")
        if (not isinstance(candidate_commit, str) or not handoff._FULL_SHA_RE.fullmatch(candidate_commit)
                or not _scalar_str(branch) or not _scalar_str(delivery_id)):
            raise ValueError("转交交付须绑定完整提交 SHA、分支和交付 ID")
        errors = _reassigned_delivery_errors({
            "schema_version": 2, "message_type": "DELIVERY", "sender": sender, "recipient": recipient,
            "role": role, "project_id": project_id, "task_id": task_id, "candidate_commit": candidate_commit,
            "branch": branch, "delivery_id": delivery_id, "reassignment_id": reassignment_id,
        }, task, tx)
        if errors:
            raise ValueError("；".join(errors))
        routed = route_messages_for_agent(trusted, sender, transactions=tx_map)
        task_route = next(item for item in routed["routed_messages"] if str(item["comment_id"]) == str(reply_to))
        if task_route["routing_state"] in {"cancelled", "superseded", "expired", "stale_candidate", "invalid"}:
            raise ValueError(f"转交任务已失效: {task_route['routing_reason']}")
        candidate_error = _reassignment_candidate_error(repo_path, branch, candidate_commit, simulated=simulated)
        if candidate_error:
            raise ValueError(candidate_error)
        yield


def query_agent_inbox(
    repo: Path | str,
    issue_number: int,
    *,
    agent: str | None = None,
    github_repo: str | None = None,
    allowed_authors: list[str] | tuple[str, ...] | None = None,
    issue_json: Path | str | None = None,
    workspace: Path | str | None = None,
    max_context_chars: int = 8000,
    now: datetime | None = None,
) -> dict:
    """只读查询指定逻辑 Agent 在目标 GitHub Issue 中的定向待办、阻断原因与跨会话恢复上下文。

    本函数严格只读：不创建或修改任何交接状态/锁/缓存文件，也不授予任何执行或 Git 权限。
    """
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    current_time = now or datetime.now(timezone.utc)

    registry = agent_identity.load_agent_registry(repo_path)
    active_identity = agent_identity.resolve_local_agent(repo_path, explicit_agent=agent, registry=registry)
    agent_id = active_identity["agent_id"]

    resolved_gh_repo = github_repo or handoff.detect_github_repo(repo_path)
    if not resolved_gh_repo:
        raise ValueError("无法从 git origin 推断 GitHub 仓库，请显式传入 --github-repo OWNER/REPO")

    payload, sorted_comments, all_messages, trusted_messages, untrusted_messages, trusted_set = _load_issue_messages(
        issue_number, resolved_gh_repo, issue_json, allowed_authors, registry,
    )
    simulated = bool(payload.get("simulated", False))
    issue = payload["issue"]
    effective_policy = policy.resolve_effective_policy(repo_path)
    authorization_notice = (
        "逻辑身份仅用于定向消息路由，不是认证凭据；Issue 评论及 sender/role 字段绝不授予执行、"
        "修改、推送、发布或合并授权。查询阶段严格只读。"
    )
    policy_auth = {
        "healthy": effective_policy["healthy"],
        "effective_grants": effective_policy["effective_grants"],
        "issue_comments_grant_authorization": False,
        "identity_grants_authorization": False,
    }

    stop_reasons: list[str] = []
    warnings: list[str] = []
    if untrusted_messages:
        warnings.append(f"untrusted_structured_comments_ignored:{len(untrusted_messages)}")

    # 2. 在线模式校验 origin 与请求仓库一致
    origin_gh_repo = handoff.detect_github_repo(repo_path)
    if not simulated:
        if not origin_gh_repo:
            stop_reasons.append("origin_remote_not_github_or_missing")
        elif origin_gh_repo.casefold() != resolved_gh_repo.casefold():
            stop_reasons.append(f"github_repo_mismatch:requested={resolved_gh_repo},origin={origin_gh_repo}")

    # 3. 严格只读加载本地交接事务状态（不创建任何文件或锁）
    state_file, _ = handoff._handoff_state_path(
        repo_path, resolved_gh_repo, issue_number, simulated=simulated, create=False,
    )
    handoff_state, corrupted = handoff._read_handoff_state_locked(
        state_file, resolved_gh_repo, issue_number, simulated=simulated,
    )
    if corrupted or handoff_state is None:
        stop_reasons.append(f"corrupted_handoff_marker:{state_file.name}")
        tx_map: dict = {}
    else:
        tx_map = handoff_state.get("transactions") or {}

    # 4. 跨消息关联校验 + 按本地身份计算路由
    _validate_message_graph(trusted_messages, sorted_comments, tx_map)
    for msg in trusted_messages:
        if msg.get("reassignment_id") and not msg.get("validation_errors"):
            msg["reassignment_candidate_error"] = _reassignment_candidate_error(
                repo_path, msg["branch"], msg["candidate_commit"], simulated=simulated,
            )
    routing = route_messages_for_agent(
        trusted_messages, agent_id, transactions=tx_map, now=current_time,
    )

    # 5. 对每条 actionable 消息执行 Git 核验、租约状态核验与最小上下文构建
    git_info = lifecycle._git_info(repo_path)
    enriched_actionable: list[dict] = []
    for item in routing["actionable_messages"]:
        msg_stops: list[str] = []
        msg_warns: list[str] = []
        cid_str = str(item["comment_id"])
        tx = tx_map.get(cid_str)
        tx_state = tx.get("state") if isinstance(tx, dict) else "new"
        if tx_state in handoff._LEASED_STATES and isinstance(tx, dict):
            owner = tx.get("owner_id")
            if handoff._lease_deadline(tx) <= current_time:
                msg_warns.append(f"handoff_tx_interrupted_recoverable:{cid_str}")
            elif owner != agent_id:
                msg_stops.append(f"handoff_tx_active_by_other:{owner}")
        elif tx_state == "failed":
            msg_warns.append(f"handoff_tx_previous_failed:{cid_str}")

        git_v, git_stops = _verify_message_git(repo_path, item, simulated=simulated, git_info=git_info)
        msg_stops.extend(git_stops)
        if item.get("reassignment_candidate_error"):
            msg_stops.append(item["reassignment_candidate_error"])
        proj_ctx, ctx_warns = _build_minimal_project_context(
            repo_path,
            item.get("project_id"),
            task_id=item.get("task_id"),
            workspace=ws,
            max_context_chars=max_context_chars,
        )
        msg_warns.extend(ctx_warns)

        enriched_actionable.append({
            **item,
            "git_verification": git_v,
            "transaction": tx,
            "project_context": proj_ctx,
            "stop_reasons": msg_stops,
            "warnings": msg_warns,
            "ready_to_claim": not stop_reasons and not msg_stops,
        })

    if routing["legacy_v1_messages"]:
        warnings.append(
            f"legacy_v1_unassigned_messages_present:{len(routing['legacy_v1_messages'])}"
            "（定向模式不会自动认领无身份 v1 消息；请人工确认或使用 `verilantern handoff issue` 旧路径）"
        )
    if routing["blocked_messages"]:
        warnings.append(f"invalid_protocol_messages_detected:{len(routing['blocked_messages'])}")
    if routing["reconciled_messages"]:
        warnings.append(f"remote_replies_needing_local_reconciliation:{len(routing['reconciled_messages'])}")

    if stop_reasons:
        overall_status = "blocked"
    elif enriched_actionable:
        overall_status = "actionable" if any(m["ready_to_claim"] for m in enriched_actionable) else "blocked"
    elif routing["blocked_messages"]:
        overall_status = "blocked"
    elif routing["reconciled_messages"]:
        overall_status = "reconciled"
    else:
        overall_status = "idle"

    return {
        "schema_version": 2,
        "read_only": True,
        "status": overall_status,
        "simulated": simulated,
        "github_repo": resolved_gh_repo,
        "issue_number": issue_number,
        "issue_title": context_builder.redact_sensitive(str(issue.get("title") or "")),
        "issue_url": issue.get("html_url"),
        "issue_state": issue.get("state"),
        "fetch_source": payload["fetch_source"],
        "active_identity": active_identity,
        "message_count": len(all_messages),
        "trusted_message_count": len(trusted_messages),
        "actionable_messages": enriched_actionable,
        "blocked_messages": routing["blocked_messages"],
        "legacy_v1_messages": routing["legacy_v1_messages"],
        "reconciled_messages": routing["reconciled_messages"],
        "routed_messages": routing["routed_messages"],
        "state_counts": routing["state_counts"],
        "security": {
            "trusted_authors": sorted(trusted_set),
            "trust_mode": "simulated_offline_snapshot" if simulated else "online_verified_author",
            "untrusted_messages_ignored": untrusted_messages,
            "authorization_notice": authorization_notice,
            "policy_authorization": policy_auth,
        },
        "persistence_boundary": {
            "local_state_file": state_file.name,
            "local_state_dir": ".verilantern/local/handoff/",
            "simulated_isolated": simulated,
            "same_workspace_restart_recovery": True,
            "cross_device_exactly_once": "not_guaranteed_without_external_coordination",
            "boundary_note": (
                "同一本地克隆/Workspace 重启可通过 .verilantern/local/handoff/ 事务租约与远端对账恢复；"
                "不同克隆或不同设备间不共享本地锁与事务文件，不可无证据宣称跨设备 exactly-once。"
            ),
        },
        "stop_reasons": stop_reasons,
        "warnings": warnings,
    }


def render_inbox_text(report: dict, *, include_history: bool = False) -> str:
    """将只读收件箱查询结果渲染为紧凑可读文本。"""
    ident = report.get("active_identity") or {}
    sec = report.get("security") or {}
    sim_tag = " [SIMULATED_OFFLINE]" if report.get("simulated") else ""
    lines = [
        f"# VeriLantern Agent Inbox{sim_tag}: {report.get('github_repo')}#{report.get('issue_number')} ({report.get('issue_title') or ''})",
        f"Status: {report.get('status')} | Read-Only: true | Fetch: {report.get('fetch_source')}",
        f"Active Agent: {ident.get('agent_id')} (source={ident.get('identity_source')}, "
        f"roles={','.join(ident.get('roles') or [])}, routing_only=true)",
        f"Messages: total={report.get('message_count')} trusted={report.get('trusted_message_count')} "
        f"counts={report.get('state_counts')}",
    ]
    if report.get("stop_reasons"):
        lines.append("")
        lines.append("STOP REASONS:")
        for r in report["stop_reasons"]:
            lines.append(f"  - {r}")
    if report.get("warnings"):
        lines.append("Warnings:")
        for w in report["warnings"]:
            lines.append(f"  - {w}")

    actionable = report.get("actionable_messages") or []
    lines.append("")
    lines.append(f"Actionable Messages ({len(actionable)}):")
    if not actionable:
        lines.append("  - none")
    for item in actionable:
        rt = item.get("reply_target") or {}
        gv = item.get("git_verification") or {}
        lines.append(
            f"  - [{item.get('message_type')}] comment_id={item.get('comment_id')} "
            f"message_id={item.get('message_id')} from={item.get('sender')}({item.get('role')}) "
            f"project={item.get('project_id')} task={item.get('task_id') or '-'} "
            f"status={item.get('status')} tx={item.get('tx_state')} ready_to_claim={item.get('ready_to_claim')}"
        )
        lines.append(
            f"    reply_target: reply_to={rt.get('reply_to')} recipient={rt.get('recipient')} | "
            f"candidate_binding={gv.get('candidate_binding')} commit={item.get('candidate_commit') or 'none'}"
        )
        if item.get("stop_reasons"):
            lines.append(f"    blocked_by: {'; '.join(item['stop_reasons'])}")
        if item.get("warnings"):
            lines.append(f"    warnings: {'; '.join(item['warnings'])}")
        if item.get("body_excerpt"):
            excerpt = item["body_excerpt"].splitlines()[:8]
            lines.append("    excerpt: " + " / ".join(line.strip() for line in excerpt if line.strip())[:240])

    reconciled = report.get("reconciled_messages") or []
    if reconciled:
        lines.append("")
        lines.append(f"Remote Reconciliation Needed ({len(reconciled)}):")
        for rec in reconciled:
            lines.append(
                f"  - comment_id={rec.get('comment_id')} message_id={rec.get('message_id')} "
                f"local_tx={rec.get('local_tx_state')} remote_reply={rec.get('remote_reply_comment_id')} "
                f"({rec.get('remote_reply_type')})"
            )

    blocked = report.get("blocked_messages") or []
    if blocked:
        lines.append("")
        lines.append(f"Invalid / Blocked Protocol Messages ({len(blocked)}):")
        for blk in blocked:
            lines.append(
                f"  - comment_id={blk.get('comment_id')} schema_version={blk.get('schema_version')} "
                f"errors={'; '.join(blk.get('validation_errors') or [])}"
            )

    legacy = report.get("legacy_v1_messages") or []
    if legacy:
        lines.append("")
        lines.append(f"Legacy v1 Unassigned Messages ({len(legacy)} — NOT auto-claimed in directed mode):")
        for lv in legacy:
            lines.append(
                f"  - comment_id={lv.get('comment_id')} type={lv.get('message_type')} "
                f"delivery_id={lv.get('delivery_id')} project={lv.get('project_id')}"
            )

    if include_history:
        lines.append("")
        lines.append("All Routed Messages:")
        for rm in report.get("routed_messages") or []:
            lines.append(
                f"  - comment_id={rm.get('comment_id')} v{rm.get('schema_version')} "
                f"{rm.get('message_type')} {rm.get('sender') or '-'}->{rm.get('recipient') or '-'} "
                f"[{rm.get('routing_state')}: {rm.get('routing_reason')}]"
            )

    pb = report.get("persistence_boundary") or {}
    lines.append("")
    lines.append(f"Persistence Boundary: {pb.get('boundary_note', '')}")
    lines.append(f"Authorization Policy: {sec.get('authorization_notice', '')}")
    return "\n".join(lines) + "\n"
