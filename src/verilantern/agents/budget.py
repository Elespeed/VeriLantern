"""与模型供应商解耦的 Agent 用量记录、配额预留、能力适配、任务/项目级预算门禁与安全停止恢复。

设计原则：
1. 本模块不硬编码任何具体模型名称或单价表，所有模型标识与费率由外部配置或供应商回执提供。
2. 无法获取真实 Token 用量或费用时，必须显式记为 `"unknown"`，严禁伪造精确数字；
   `prompt_tokens`、`completion_tokens`、`total_tokens`、`cost_usd` 各自独立统计完整性。
3. 支持任务级与项目级预算上限及重试上限；配置了正数 Token/费用上限时，未知用量默认阻断而不可绕过。
4. 通过 `reserve_call` + `record_usage` 提供原子配额预留，防止并发调用同时绕过余额检查。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..core import storage


UNKNOWN = "unknown"


@dataclass(frozen=True)
class BackendCapabilities:
    """描述不同 Agent 后端的能力特征，供路由与预算系统解耦适配。"""

    backend: str
    supports_token_usage: bool
    supports_cost_reporting: bool
    supports_reasoning_effort: bool
    supports_structured_output: bool
    supports_read_only_sandbox: bool


_ADAPTERS: dict[str, tuple[BackendCapabilities, Callable[[dict], dict]]] = {}


def _as_nonneg_int_or_unknown(value) -> int | str:
    if type(value) is int and value >= 0:
        return value
    return UNKNOWN


def _as_nonneg_float_or_unknown(value) -> float | str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return round(float(value), 6)
    return UNKNOWN


def _generic_usage_parser(raw: dict) -> dict:
    """通用用量提取器：仅提取明确给出的非负数值，其余一律标记为 unknown。"""
    if not isinstance(raw, dict):
        return {
            "prompt_tokens": UNKNOWN,
            "completion_tokens": UNKNOWN,
            "total_tokens": UNKNOWN,
            "cost_usd": UNKNOWN,
        }
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else raw
    prompt = _as_nonneg_int_or_unknown(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _as_nonneg_int_or_unknown(usage.get("completion_tokens", usage.get("output_tokens")))
    total = _as_nonneg_int_or_unknown(usage.get("total_tokens"))
    if total == UNKNOWN and isinstance(prompt, int) and isinstance(completion, int):
        total = prompt + completion
    cost = _as_nonneg_float_or_unknown(usage.get("cost_usd", raw.get("cost_usd")))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cost_usd": cost,
    }


def register_backend_adapter(capabilities: BackendCapabilities,
                             usage_parser: Callable[[dict], dict] | None = None) -> None:
    """注册自定义 Agent 后端能力与用量解析器，避免硬编码特定供应商。"""
    if not isinstance(capabilities, BackendCapabilities) or not capabilities.backend.strip():
        raise ValueError("capabilities 必须是有效的 BackendCapabilities")
    _ADAPTERS[capabilities.backend] = (capabilities, usage_parser or _generic_usage_parser)


def get_backend_adapter(backend: str) -> tuple[BackendCapabilities, Callable[[dict], dict]]:
    """查询已注册的后端适配器；未知后端返回保守的 unknown 能力描述。"""
    if backend in _ADAPTERS:
        return _ADAPTERS[backend]
    return (
        BackendCapabilities(
            backend=backend or UNKNOWN,
            supports_token_usage=False,
            supports_cost_reporting=False,
            supports_reasoning_effort=False,
            supports_structured_output=False,
            supports_read_only_sandbox=False,
        ),
        _generic_usage_parser,
    )


def list_backend_adapters() -> list[dict]:
    return [
        {
            "backend": cap.backend,
            "supports_token_usage": cap.supports_token_usage,
            "supports_cost_reporting": cap.supports_cost_reporting,
            "supports_reasoning_effort": cap.supports_reasoning_effort,
            "supports_structured_output": cap.supports_structured_output,
            "supports_read_only_sandbox": cap.supports_read_only_sandbox,
        }
        for _, (cap, _) in sorted(_ADAPTERS.items())
    ]


# 预注册通用类别适配器（不含任何具体模型名或价格）
register_backend_adapter(BackendCapabilities(
    backend="generic_cli",
    supports_token_usage=False,
    supports_cost_reporting=False,
    supports_reasoning_effort=False,
    supports_structured_output=True,
    supports_read_only_sandbox=False,
))
register_backend_adapter(BackendCapabilities(
    backend="codex",
    supports_token_usage=True,
    supports_cost_reporting=False,
    supports_reasoning_effort=True,
    supports_structured_output=True,
    supports_read_only_sandbox=True,
))
register_backend_adapter(BackendCapabilities(
    backend="provider_api",
    supports_token_usage=True,
    supports_cost_reporting=True,
    supports_reasoning_effort=True,
    supports_structured_output=True,
    supports_read_only_sandbox=False,
))
register_backend_adapter(BackendCapabilities(
    backend="fake",
    supports_token_usage=False,
    supports_cost_reporting=False,
    supports_reasoning_effort=False,
    supports_structured_output=True,
    supports_read_only_sandbox=True,
))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ledger_and_lock(repo: Path, project_id: str, *, create: bool = True) -> tuple[Path, Path]:
    """托管项目的预算账本与锁始终固定在仓库 `.verilantern/local/budget/<project>/`，不受 workspace 参数分裂。"""
    pid = storage._id(project_id)
    ledger = storage.safe_path(repo, f".verilantern/local/budget/{pid}/ledger.json")
    lock = storage.safe_path(repo, f".verilantern/local/budget/{pid}/.vl-budget.lock")
    if create:
        ledger.parent.mkdir(parents=True, exist_ok=True)
    return ledger, lock


def _default_ledger(project_id: str) -> dict:
    return {
        "schema_version": 1,
        "project_id": project_id,
        "project_limits": {},
        "task_limits": {},
        "stopped_tasks": {},
        "reservations": {},
        "entries": [],
    }


def _validate_limits(limits: dict) -> dict:
    allowed = {
        "max_agent_calls": int,
        "max_total_tokens": int,
        "max_cost_usd": (int, float),
        "max_wall_seconds": (int, float),
        "max_retries": int,
    }
    if not isinstance(limits, dict):
        raise ValueError("预算限制必须是对象")
    cleaned: dict = {}
    for key, val in limits.items():
        if key not in allowed:
            raise ValueError(f"不支持的预算字段: {key!r}")
        if val is None:
            continue
        expected = allowed[key]
        if isinstance(val, bool) or not isinstance(val, expected) or val < 0:
            raise ValueError(f"预算字段 {key!r} 必须是非负数值")
        cleaned[key] = float(val) if expected == (int, float) else int(val)
    return cleaned


def set_budget_limits(repo, project_id: str, *, project_limits: dict | None = None,
                      task_id: str | None = None, task_limits: dict | None = None,
                      workspace=None) -> dict:
    """设置项目级或任务级预算上限（并发安全原子写入）。"""
    del workspace  # 统一使用仓库级单一账本命名空间，避免双账本分裂。
    repo_path = Path(repo).expanduser().resolve(strict=True)
    path, lock = _ledger_and_lock(repo_path, project_id, create=True)
    with storage.file_lock_retry(lock):
        ledger = storage.read_doc(path) if path.is_file() else _default_ledger(project_id)
        if project_limits is not None:
            ledger["project_limits"] = _validate_limits(project_limits)
        if task_id is not None and task_limits is not None:
            ledger.setdefault("task_limits", {})[storage._id(task_id)] = _validate_limits(task_limits)
        storage.write_doc(path, ledger)
        return ledger


def _aggregate_entries(entries: list[dict], active_reservations: int = 0,
                       active_retry_reservations: int = 0) -> dict:
    calls = len(entries)
    retries = sum(1 for e in entries if int(e.get("retry_index", 0)) > 0 or e.get("status") == "retry")
    elapsed = round(sum(float(e.get("elapsed_seconds", 0.0)) for e in entries), 3)

    known_prompt = 0
    known_completion = 0
    known_total = 0
    unknown_prompt_calls = 0
    unknown_completion_calls = 0
    unknown_total_calls = 0
    known_cost = 0.0
    unknown_cost_calls = 0

    by_role: dict[str, dict] = {}
    for entry in entries:
        role = str(entry.get("role", UNKNOWN))
        bucket = by_role.setdefault(role, {
            "calls": 0, "retries": 0, "elapsed_seconds": 0.0,
            "known_total_tokens": 0, "unknown_token_calls": 0,
            "known_cost_usd": 0.0, "unknown_cost_calls": 0,
        })
        bucket["calls"] += 1
        if int(entry.get("retry_index", 0)) > 0 or entry.get("status") == "retry":
            bucket["retries"] += 1
        bucket["elapsed_seconds"] = round(bucket["elapsed_seconds"] + float(entry.get("elapsed_seconds", 0.0)), 3)

        pt = entry.get("prompt_tokens", UNKNOWN)
        ct = entry.get("completion_tokens", UNKNOWN)
        tt = entry.get("total_tokens", UNKNOWN)
        if isinstance(pt, int):
            known_prompt += pt
        else:
            unknown_prompt_calls += 1
        if isinstance(ct, int):
            known_completion += ct
        else:
            unknown_completion_calls += 1
        if isinstance(tt, int):
            known_total += tt
            bucket["known_total_tokens"] += tt
        else:
            unknown_total_calls += 1
            bucket["unknown_token_calls"] += 1

        cost = entry.get("cost_usd", UNKNOWN)
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            known_cost = round(known_cost + float(cost), 6)
            bucket["known_cost_usd"] = round(bucket["known_cost_usd"] + float(cost), 6)
        else:
            unknown_cost_calls += 1
            bucket["unknown_cost_calls"] += 1

    token_completeness = (
        "complete" if calls > 0 and unknown_total_calls == 0
        else ("unknown" if known_total == 0 else "partial")
    )
    cost_completeness = (
        "complete" if calls > 0 and unknown_cost_calls == 0
        else ("unknown" if known_cost == 0.0 and unknown_cost_calls > 0 else ("partial" if unknown_cost_calls > 0 else "unknown"))
    )

    return {
        "calls": calls,
        "active_reservations": active_reservations,
        "active_retry_reservations": active_retry_reservations,
        "effective_calls": calls + active_reservations,
        "retries": retries,
        "effective_retries": retries + active_retry_reservations,
        "elapsed_seconds": elapsed,
        "prompt_tokens": known_prompt if (calls > 0 and unknown_prompt_calls == 0) else UNKNOWN,
        "completion_tokens": known_completion if (calls > 0 and unknown_completion_calls == 0) else UNKNOWN,
        "total_tokens": known_total if token_completeness == "complete" else UNKNOWN,
        "known_total_tokens": known_total,
        "unknown_token_calls": unknown_total_calls,
        "token_completeness": token_completeness,
        "cost_usd": known_cost if cost_completeness == "complete" else UNKNOWN,
        "known_cost_usd": known_cost,
        "unknown_cost_calls": unknown_cost_calls,
        "cost_completeness": cost_completeness,
        "by_role": by_role,
    }


def _evaluate_violations(scope_name: str, usage: dict, limits: dict, *,
                         is_retry: bool = False,
                         allow_unknown_usage: bool = False) -> list[str]:
    violations: list[str] = []
    if not limits:
        return violations
    if "max_agent_calls" in limits and usage["effective_calls"] >= limits["max_agent_calls"]:
        violations.append(f"{scope_name}:max_agent_calls({usage['effective_calls']}/{limits['max_agent_calls']})")
    if "max_retries" in limits:
        eff_retries = usage.get("effective_retries", usage["retries"])
        if is_retry and eff_retries >= limits["max_retries"]:
            violations.append(f"{scope_name}:max_retries({eff_retries}/{limits['max_retries']})")
        elif not is_retry and eff_retries > limits["max_retries"]:
            violations.append(f"{scope_name}:max_retries({eff_retries}/{limits['max_retries']})")
    if "max_wall_seconds" in limits and usage["elapsed_seconds"] >= limits["max_wall_seconds"]:
        violations.append(f"{scope_name}:max_wall_seconds({usage['elapsed_seconds']}/{limits['max_wall_seconds']})")
    if "max_total_tokens" in limits:
        if usage["known_total_tokens"] >= limits["max_total_tokens"]:
            violations.append(f"{scope_name}:max_total_tokens({usage['known_total_tokens']}/{limits['max_total_tokens']})")
        elif not allow_unknown_usage and usage["unknown_token_calls"] > 0:
            violations.append(f"{scope_name}:unknown_token_usage_blocks_cap(unknown_calls={usage['unknown_token_calls']})")
        elif usage.get("active_reservations", 0) > 0:
            violations.append(f"{scope_name}:in_flight_reservation_blocks_token_cap(active={usage['active_reservations']})")
    if "max_cost_usd" in limits:
        if usage["known_cost_usd"] >= limits["max_cost_usd"]:
            violations.append(f"{scope_name}:max_cost_usd({usage['known_cost_usd']}/{limits['max_cost_usd']})")
        elif not allow_unknown_usage and usage["unknown_cost_calls"] > 0:
            violations.append(f"{scope_name}:unknown_cost_usage_blocks_cap(unknown_calls={usage['unknown_cost_calls']})")
        elif usage.get("active_reservations", 0) > 0:
            violations.append(f"{scope_name}:in_flight_reservation_blocks_cost_cap(active={usage['active_reservations']})")
    return violations


def check_budget(repo, project_id: str, task_id: str | None = None, *,
                 project_limits: dict | None = None,
                 task_limits: dict | None = None,
                 is_retry: bool = False,
                 allow_unknown_usage: bool = False,
                 include_reservations: bool = True,
                 workspace=None) -> dict:
    """只读评估项目级与任务级预算状态，返回是否允许继续调用及安全停止原因。"""
    del workspace
    repo_path = Path(repo).expanduser().resolve(strict=True)
    path, _ = _ledger_and_lock(repo_path, project_id, create=False)
    ledger = storage.read_doc(path) if path.is_file() else _default_ledger(project_id)

    eff_project_limits = _validate_limits(project_limits) if project_limits is not None else ledger.get("project_limits", {})
    eff_task_limits = (
        _validate_limits(task_limits) if task_limits is not None
        else (ledger.get("task_limits", {}).get(task_id, {}) if task_id else {})
    )

    all_entries = ledger.get("entries", [])
    reservations = (
        ledger.get("reservations", {})
        if include_reservations and isinstance(ledger.get("reservations"), dict)
        else {}
    )
    proj_res = len(reservations)
    proj_retry_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("is_retry"))
    project_usage = _aggregate_entries(all_entries, active_reservations=proj_res, active_retry_reservations=proj_retry_res)
    task_entries = [e for e in all_entries if e.get("task_id") == task_id] if task_id else []
    task_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == task_id) if task_id else 0
    task_retry_res = sum(
        1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == task_id and r.get("is_retry")
    ) if task_id else 0
    task_usage = _aggregate_entries(
        task_entries, active_reservations=task_res, active_retry_reservations=task_retry_res,
    ) if task_id else None

    violations = _evaluate_violations(
        "project", project_usage, eff_project_limits,
        is_retry=is_retry, allow_unknown_usage=allow_unknown_usage,
    )
    if task_id and task_usage is not None:
        violations.extend(_evaluate_violations(
            f"task:{task_id}", task_usage, eff_task_limits,
            is_retry=is_retry, allow_unknown_usage=allow_unknown_usage,
        ))

    stopped_record = ledger.get("stopped_tasks", {}).get(task_id) if task_id else None
    if stopped_record is not None and not violations:
        violations.append(f"task:{task_id}:safe_stopped({stopped_record.get('reason')})")

    exhausted = bool(violations)
    return {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "allowed": not exhausted,
        "exhausted": exhausted,
        "reason": violations[0] if violations else None,
        "violations": violations,
        "project_limits": eff_project_limits,
        "task_limits": eff_task_limits,
        "project_usage": project_usage,
        "task_usage": task_usage,
        "safe_stopped": stopped_record,
    }


def reserve_call(repo, project_id: str, task_id: str, *,
                 role: str, backend: str, model: str | None = None,
                 is_retry: bool = False, allow_unknown_usage: bool = False,
                 workspace=None) -> dict:
    """在发起 Agent 调用前原子预留配额，防止多 Agent 并发同时通过余额检查。"""
    del workspace
    if not isinstance(role, str) or not role.strip():
        raise ValueError("role 必须是非空字符串")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    tid = storage._id(task_id)
    path, lock = _ledger_and_lock(repo_path, project_id, create=True)

    with storage.file_lock_retry(lock):
        ledger = storage.read_doc(path) if path.is_file() else _default_ledger(project_id)
        reservations = ledger.setdefault("reservations", {})
        all_entries = ledger.get("entries", [])
        proj_retry_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("is_retry"))
        project_usage = _aggregate_entries(all_entries, active_reservations=len(reservations), active_retry_reservations=proj_retry_res)
        task_entries = [e for e in all_entries if e.get("task_id") == tid]
        task_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == tid)
        task_retry_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == tid and r.get("is_retry"))
        task_usage = _aggregate_entries(task_entries, active_reservations=task_res, active_retry_reservations=task_retry_res)

        violations = _evaluate_violations(
            "project", project_usage, ledger.get("project_limits", {}),
            is_retry=is_retry, allow_unknown_usage=allow_unknown_usage,
        )
        violations.extend(_evaluate_violations(
            f"task:{tid}", task_usage, ledger.get("task_limits", {}).get(tid, {}),
            is_retry=is_retry, allow_unknown_usage=allow_unknown_usage,
        ))
        stopped = ledger.get("stopped_tasks", {}).get(tid)
        if stopped is not None and not violations:
            violations.append(f"task:{tid}:safe_stopped({stopped.get('reason')})")

        if violations:
            return {"allowed": False, "reservation_id": None, "reason": violations[0], "violations": violations}

        rid = uuid.uuid4().hex
        reservations[rid] = {
            "reservation_id": rid,
            "task_id": tid,
            "role": role,
            "backend": backend,
            "model": model if (isinstance(model, str) and model.strip()) else UNKNOWN,
            "is_retry": bool(is_retry),
            "reserved_at": _now_iso(),
        }
        storage.write_doc(path, ledger)
        return {"allowed": True, "reservation_id": rid, "reason": None, "violations": []}


def release_reservation(repo, project_id: str, reservation_id: str, *, workspace=None) -> bool:
    """在调用未真正执行时释放已预留配额。"""
    del workspace
    repo_path = Path(repo).expanduser().resolve(strict=True)
    path, lock = _ledger_and_lock(repo_path, project_id, create=True)
    with storage.file_lock_retry(lock):
        if not path.is_file():
            return False
        ledger = storage.read_doc(path)
        removed = ledger.setdefault("reservations", {}).pop(reservation_id, None) is not None
        if removed:
            storage.write_doc(path, ledger)
        return removed


def record_usage(repo, project_id: str, task_id: str, *,
                 role: str,
                 backend: str,
                 model: str | None = None,
                 requested_model: str | None = None,
                 actual_model: str | None = None,
                 reasoning_effort: str | None = None,
                 actual_reasoning_effort: str | None = None,
                 task_scope: str | None = None,
                 raw_usage: dict | None = None,
                 elapsed_seconds: float = 0.0,
                 retry_index: int = 0,
                 status: str = "ok",
                 reservation_id: str | None = None,
                 allow_unknown_usage: bool = False,
                 workspace=None) -> dict:
    """记录一次 Agent 模型调用的实际用量（缺省记为 unknown），结算预留并在超限时标记安全停止。"""
    del workspace
    if not isinstance(role, str) or not role.strip():
        raise ValueError("role 必须是非空字符串")
    if isinstance(elapsed_seconds, bool) or not isinstance(elapsed_seconds, (int, float)) or elapsed_seconds < 0:
        raise ValueError("elapsed_seconds 必须是非负数值")
    if type(retry_index) is not int or retry_index < 0:
        raise ValueError("retry_index 必须是非负整数")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    path, lock = _ledger_and_lock(repo_path, project_id, create=True)
    capabilities, parser = get_backend_adapter(backend)
    parsed = parser(raw_usage or {})

    if not capabilities.supports_token_usage and not raw_usage:
        parsed["prompt_tokens"] = UNKNOWN
        parsed["completion_tokens"] = UNKNOWN
        parsed["total_tokens"] = UNKNOWN
    if not capabilities.supports_cost_reporting and (not raw_usage or "cost_usd" not in raw_usage):
        parsed["cost_usd"] = UNKNOWN

    def observed(value: str | None, fallback: str = UNKNOWN) -> str:
        return value if isinstance(value, str) and value.strip() else fallback

    tid = storage._id(task_id)
    entry = {
        "call_id": uuid.uuid4().hex,
        "timestamp": _now_iso(),
        "project_id": project_id,
        "task_id": tid,
        "role": role,
        "backend": capabilities.backend,
        "model": observed(model),
        "requested_model": observed(requested_model, observed(model)),
        "actual_model": observed(actual_model),
        "reasoning_effort": observed(reasoning_effort),
        "actual_reasoning_effort": observed(actual_reasoning_effort),
        "task_scope": observed(task_scope),
        "prompt_tokens": parsed["prompt_tokens"],
        "completion_tokens": parsed["completion_tokens"],
        "total_tokens": parsed["total_tokens"],
        "cost_usd": parsed["cost_usd"],
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "retry_index": retry_index,
        "status": status,
    }

    with storage.file_lock_retry(lock):
        ledger = storage.read_doc(path) if path.is_file() else _default_ledger(project_id)
        if reservation_id is not None:
            res_map = ledger.setdefault("reservations", {})
            reserved = res_map.get(reservation_id)
            if not isinstance(reserved, dict) or reserved.get("task_id") != tid:
                raise ValueError(f"无效、已结算或不属于当前任务的预算预留 ID: {reservation_id!r}")
            res_map.pop(reservation_id)
        ledger.setdefault("entries", []).append(entry)

        reservations = ledger.get("reservations", {})
        proj_retry_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("is_retry"))
        project_usage = _aggregate_entries(ledger["entries"], active_reservations=len(reservations), active_retry_reservations=proj_retry_res)
        task_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == tid)
        task_retry_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == tid and r.get("is_retry"))
        task_usage = _aggregate_entries(
            [e for e in ledger["entries"] if e.get("task_id") == tid],
            active_reservations=task_res, active_retry_reservations=task_retry_res,
        )

        violations = _evaluate_violations(
            "project", project_usage, ledger.get("project_limits", {}),
            is_retry=False, allow_unknown_usage=allow_unknown_usage,
        )
        violations.extend(_evaluate_violations(
            f"task:{tid}", task_usage, ledger.get("task_limits", {}).get(tid, {}),
            is_retry=False, allow_unknown_usage=allow_unknown_usage,
        ))
        safe_stop = None
        if violations:
            safe_stop = {
                "stopped_at": _now_iso(),
                "reason": violations[0],
                "violations": violations,
                "last_call_id": entry["call_id"],
            }
            ledger.setdefault("stopped_tasks", {})[tid] = safe_stop
        storage.write_doc(path, ledger)

    return {
        "entry": entry,
        "budget_exhausted": bool(violations),
        "safe_stop": safe_stop,
        "violations": violations,
        "task_usage": task_usage,
        "project_usage": project_usage,
    }


def resume_after_budget_increase(repo, project_id: str, task_id: str, *,
                                 new_task_limits: dict | None = None,
                                 new_project_limits: dict | None = None,
                                 allow_unknown_usage: bool = False,
                                 workspace=None) -> dict:
    """合并提高后的预算上限（禁止通过空字典或漏字段删除既有上限），校验存在余量后解除安全停止。"""
    del workspace
    repo_path = Path(repo).expanduser().resolve(strict=True)
    path, lock = _ledger_and_lock(repo_path, project_id, create=True)
    tid = storage._id(task_id)

    with storage.file_lock_retry(lock):
        ledger = storage.read_doc(path) if path.is_file() else _default_ledger(project_id)

        def _merge_increase(existing: dict, updates: dict | None, scope_label: str) -> dict:
            if updates is None:
                return dict(existing)
            validated = _validate_limits(updates)
            if not validated:
                raise ValueError(f"{scope_label} 扩容必须提供至少一个预算字段，禁止用空对象清除既有上限")
            merged = dict(existing)
            for k, v in validated.items():
                if k in existing and v < existing[k]:
                    raise ValueError(f"{scope_label} 扩容不得降低既有上限 {k}: {v} < {existing[k]}")
                merged[k] = v
            return merged

        merged_project = _merge_increase(ledger.get("project_limits", {}), new_project_limits, "project")
        merged_task = _merge_increase(ledger.get("task_limits", {}).get(tid, {}), new_task_limits, f"task:{tid}")

        reservations = ledger.get("reservations", {})
        project_usage = _aggregate_entries(ledger.get("entries", []), active_reservations=len(reservations))
        task_res = sum(1 for r in reservations.values() if isinstance(r, dict) and r.get("task_id") == tid)
        task_usage = _aggregate_entries([e for e in ledger.get("entries", []) if e.get("task_id") == tid], active_reservations=task_res)

        violations = _evaluate_violations(
            "project", project_usage, merged_project,
            is_retry=False, allow_unknown_usage=allow_unknown_usage,
        )
        violations.extend(_evaluate_violations(
            f"task:{tid}", task_usage, merged_task,
            is_retry=False, allow_unknown_usage=allow_unknown_usage,
        ))
        if violations:
            return {"resumed": False, "reason": violations[0], "violations": violations}

        ledger["project_limits"] = merged_project
        ledger.setdefault("task_limits", {})[tid] = merged_task
        previous_stop = ledger.get("stopped_tasks", {}).pop(tid, None)
        storage.write_doc(path, ledger)
        return {"resumed": True, "previous_stop": previous_stop, "task_usage": task_usage, "project_usage": project_usage}
