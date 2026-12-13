"""多层级托管 Project/Task 状态的确定性递归聚合与自动索引。

权威来源与派生关系：
- 权威来源（本模块只读，绝不修改）：
  1. `.verilantern/managed.yaml`
  2. 各项目 `project.yaml` 与可选 `plan.yaml`（嵌套关系、里程碑/维护索引与直属任务注册）
  3. 各任务 `task.yaml`、`plan.yaml`、`state.json` 及可选 `binding.json` / 运行时回执
- 派生输出（可随时从子级权威记录完全重建）：
  1. 各项目 `status.json`（状态索引、统计汇总、阻塞与证据索引、完整性问题列表）
  2. 各项目 `README.md` 中的独立成行 `<!-- verilantern:auto:start -->` 至 `<!-- verilantern:auto:end -->` 区域
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from pathlib import Path, PurePosixPath

from . import doc_bridge, storage
from .task_status import runtime_task_status


AUTO_START = "<!-- verilantern:auto:start -->"
AUTO_END = "<!-- verilantern:auto:end -->"

VALID_TASK_STATUSES = frozenset({
    "draft",
    "planned",
    "created",
    "running",
    "pending_acceptance",
    "blocked",
    "failed",
    "interrupted",
    "stale",
    "completed",
})

BLOCKED_STATUSES = frozenset({"blocked", "failed", "interrupted", "stale"})


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_json(data) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _sha_bytes(raw)


def _issue(severity: str, code: str, message: str, *, project: str | None = None,
           task: str | None = None, path: str | None = None) -> dict:
    return {
        "severity": severity,
        "code": code,
        "project": project,
        "task": task,
        "path": path,
        "message": message,
    }


def _safe_child(root: Path, relative: str) -> Path:
    """从可信根目录解析相对路径，拒绝符号链接、Windows junction 及路径越界。"""
    return storage.safe_path(root, relative)


def _read_doc_and_sha(root: Path, relative: str) -> tuple[dict, str]:
    """通过 safe_path 单次读取字节并同时计算 SHA-256 与严格解析，避免并发撕裂。"""
    path = _safe_child(root, relative)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取 {path}: {exc}") from exc
    return storage.parse_doc_bytes(raw, path.suffix, str(path)), _sha_bytes(raw)


def _write_bytes_atomic(path: Path, raw: bytes) -> bool:
    """仅在字节内容变化时原子写入，保留调用方精确字节与换行符。"""
    if path.is_file():
        try:
            if path.read_bytes() == raw:
                return False
        except OSError:
            pass
    import tempfile

    fd, name = tempfile.mkstemp(prefix=".vl-atomic-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        storage._sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)
    return True


def _serialize_json(data: dict) -> bytes:
    storage._validate_value(data)
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")


def _normalize_nodes(raw_nodes, plan_doc: dict | None, *, project_id: str,
                     task_id: str, state_rel: str, issues: list[dict]) -> dict:
    """兼容托管简写字符串节点与运行时对象节点，并与 plan.yaml 对照统计。"""
    parsed: dict[str, str] = {}
    if raw_nodes is None:
        raw_nodes = {}
    if not isinstance(raw_nodes, dict):
        issues.append(_issue(
            "error", "invalid_nodes_field", "state.json 中的 nodes 必须是对象映射",
            project=project_id, task=task_id, path=state_rel,
        ))
        raw_nodes = {}
    for node_id, value in sorted(raw_nodes.items()):
        if isinstance(value, str):
            parsed[node_id] = value
        elif isinstance(value, dict) and isinstance(value.get("status"), str):
            parsed[node_id] = value["status"]
        else:
            issues.append(_issue(
                "error", "invalid_node_status", f"节点 {node_id!r} 的状态格式无效",
                project=project_id, task=task_id, path=state_rel,
            ))
            parsed[node_id] = "corrupted"

    plan_node_ids: list[str] = []
    if isinstance(plan_doc, dict) and isinstance(plan_doc.get("nodes"), list):
        for entry in plan_doc["nodes"]:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                plan_node_ids.append(entry["id"])

    effective = dict(parsed)
    for node_id in plan_node_ids:
        effective.setdefault(node_id, "pending")

    counts: Counter[str] = Counter()
    completed_ids = []
    incomplete_ids = []
    for node_id in sorted(effective):
        st = effective[node_id]
        if st == "completed":
            counts["completed"] += 1
            completed_ids.append(node_id)
        elif st in {"pending", "planned", "draft", "created"}:
            counts["pending"] += 1
            incomplete_ids.append(node_id)
        elif st in {"running", "submitted", "checking"}:
            counts["running"] += 1
            incomplete_ids.append(node_id)
        elif st in {"blocked", "failed", "interrupted"}:
            counts["blocked"] += 1
            incomplete_ids.append(node_id)
        elif st == "stale":
            counts["stale"] += 1
            incomplete_ids.append(node_id)
        else:
            counts["other"] += 1
            incomplete_ids.append(node_id)

    return {
        "total": len(effective),
        "completed": counts["completed"],
        "pending": counts["pending"],
        "running": counts["running"],
        "blocked": counts["blocked"],
        "stale": counts["stale"],
        "other": counts["other"],
        "completed_ids": completed_ids,
        "incomplete_ids": incomplete_ids,
        "by_id": effective,
    }


def _resolve_runtime_observation(binding_doc: dict | None, workspace: Path | None,
                                 *, project_id: str, task_id: str, binding_rel: str,
                                 issues: list[dict]) -> tuple[dict | None, dict | None]:
    """只读观测绑定运行时状态；仅返回已核验精确回链文档作为托管维度采信依据。"""
    if not binding_doc or workspace is None:
        return None, None
    try:
        ws = storage.resolve_workspace(workspace)
        marker = storage.safe_path(ws, ".vl-workspace-id")
        if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != binding_doc.get("workspace_identity"):
            return None, None
        rt = binding_doc.get("runtime", {})
        runtime_dir = storage.task_path(ws, rt["project_id"], rt["task_id"])
        obs = runtime_task_status(runtime_dir)
    except (ValueError, KeyError, OSError) as exc:
        issues.append(_issue(
            "warning", "runtime_overlay_unavailable", f"无法读取绑定运行时状态: {exc}",
            project=project_id, task=task_id, path=binding_rel,
        ))
        return None, None

    verified_doc: dict | None = None
    linked = binding_doc.get("runtime_result")
    if isinstance(linked, dict) and isinstance(linked.get("path"), str):
        try:
            result_path = storage.safe_path(ws, linked["path"])
            actual, _ = doc_bridge._verified_result(ws, runtime_dir, result_path)
            if actual == linked:
                raw_doc = storage.read_doc(result_path)
                verified_doc = {
                    "path": linked["path"],
                    "acceptance": raw_doc.get("acceptance"),
                    "integration": (
                        {**raw_doc.get("integration", {}), "status": raw_doc.get("integration_status", "unknown")}
                        if isinstance(raw_doc.get("integration"), dict)
                        else {"status": raw_doc.get("integration_status", "unknown")}
                    ),
                }
            else:
                issues.append(_issue(
                    "warning", "runtime_result_drift",
                    "绑定记录中的 runtime_result 哈希与当前运行时验收回执不一致",
                    project=project_id, task=task_id, path=binding_rel,
                ))
        except (ValueError, KeyError, OSError) as exc:
            issues.append(_issue(
                "warning", "runtime_result_unverified",
                f"绑定 runtime_result 核验未通过: {exc}",
                project=project_id, task=task_id, path=binding_rel,
            ))

    compact_obs = {
        "status": obs.get("status"),
        "reason": obs.get("execution", {}).get("reason"),
        "verified_link": verified_doc is not None,
    }
    return compact_obs, verified_doc


def _check_evidence_paths(managed_root: Path, task_rel_dir: str, raw_evidence,
                          *, project_id: str, task_id: str, state_rel: str,
                          issues: list[dict]) -> tuple[list[str], list[tuple[str, bool]]]:
    if raw_evidence is None:
        return [], []
    if not isinstance(raw_evidence, list) or any(not isinstance(item, str) or not item.strip() for item in raw_evidence):
        issues.append(_issue(
            "error", "invalid_evidence_field", "state.json 中的 evidence 必须是非空路径字符串列表",
            project=project_id, task=task_id, path=state_rel,
        ))
        return [], []

    resolved_paths: list[str] = []
    existence_vector: list[tuple[str, bool]] = []
    base_parts = list(PurePosixPath(task_rel_dir).parts)
    for rel in raw_evidence:
        if os.path.isabs(rel) or "\\" in rel or "\x00" in rel:
            issues.append(_issue(
                "error", "invalid_evidence_path", f"非法证据路径: {rel!r}",
                project=project_id, task=task_id, path=state_rel,
            ))
            continue
        # 纯词法规范化相对路径，再由 safe_path(managed_root, ...) 拒绝越界及重解析点。
        parts = list(base_parts)
        escaped = False
        for seg in PurePosixPath(rel).parts:
            if seg in ("", "."):
                continue
            if seg == "..":
                if not parts:
                    escaped = True
                    break
                parts.pop()
            else:
                parts.append(seg)
        if escaped or not parts:
            issues.append(_issue(
                "error", "evidence_path_out_of_scope", f"证据路径超出托管目录: {rel!r}",
                project=project_id, task=task_id, path=state_rel,
            ))
            continue
        managed_rel = "/".join(parts)
        try:
            candidate = _safe_child(managed_root, managed_rel)
        except ValueError as exc:
            issues.append(_issue(
                "error", "reparse_or_unsafe_path", f"证据路径不安全或为重解析点 ({rel!r}): {exc}",
                project=project_id, task=task_id, path=state_rel,
            ))
            continue
        exists = candidate.exists()
        resolved_paths.append(managed_rel)
        existence_vector.append((managed_rel, exists))
        if not exists:
            issues.append(_issue(
                "warning", "missing_evidence_file", f"声明的证据文件不存在: {rel}",
                project=project_id, task=task_id, path=managed_rel,
            ))
    return resolved_paths, existence_vector


def _inspect_task(managed_root: Path, project_id: str, task_rel_dir: str,
                  *, workspace: Path | None = None) -> dict:
    """只读解析单个托管任务的权威记录，全程经由 safe_path 防护并显式汇报缺失、冲突或损坏。"""
    task_id = PurePosixPath(task_rel_dir).name
    issues: list[dict] = []
    fingerprint_parts: dict[str, object] = {"task_id": task_id, "rel_dir": task_rel_dir}

    try:
        task_dir = _safe_child(managed_root, task_rel_dir)
    except ValueError as exc:
        issues.append(_issue(
            "error", "reparse_or_unsafe_path", f"任务目录为符号链接、重解析点或路径非法: {exc}",
            project=project_id, task=task_id, path=task_rel_dir,
        ))
        return {
            "project_id": project_id, "task_id": task_id, "title": task_id, "depends_on": [],
            "status": "corrupted",
            "execution": {"status": "corrupted", "source": "state.json", "binding": "unbound"},
            "acceptance": {"verdict": "unknown", "gate_ids": []},
            "integration": {"status": "unknown"},
            "resources": {"status": "unrecorded"},
            "nodes": {"total": 0, "completed": 0, "pending": 0, "running": 0, "blocked": 0,
                      "stale": 0, "other": 0, "completed_ids": [], "incomplete_ids": [], "by_id": {}},
            "blockers": [str(exc)], "remaining": [], "evidence": [], "updated_at": None,
            "runtime_observation": None, "healthy": False, "issues": issues,
            "fingerprint": _sha_json({"unsafe": task_rel_dir, "error": str(exc)}),
        }

    task_rel = f"{task_rel_dir}/task.yaml"
    state_rel = f"{task_rel_dir}/state.json"
    plan_rel = f"{task_rel_dir}/plan.yaml"
    binding_rel = f"{task_rel_dir}/binding.json"

    task_doc = None
    try:
        task_yaml_path = _safe_child(managed_root, task_rel)
        if not task_yaml_path.is_file():
            issues.append(_issue(
                "error", "missing_task_definition", f"缺少任务定义文件 task.yaml: {task_id}",
                project=project_id, task=task_id, path=task_rel,
            ))
        else:
            task_doc, digest = _read_doc_and_sha(managed_root, task_rel)
            fingerprint_parts["task.yaml"] = digest
            if task_doc.get("id") != task_id:
                issues.append(_issue(
                    "error", "task_id_mismatch",
                    f"task.yaml 中的 id ({task_doc.get('id')!r}) 与目录名 {task_id!r} 不一致",
                    project=project_id, task=task_id, path=task_rel,
                ))
            if task_doc.get("project_id") and task_doc.get("project_id") != project_id:
                issues.append(_issue(
                    "error", "task_project_mismatch",
                    f"task.yaml 中的 project_id ({task_doc.get('project_id')!r}) 与所属项目 {project_id!r} 不一致",
                    project=project_id, task=task_id, path=task_rel,
                ))
    except ValueError as exc:
        code = "reparse_or_unsafe_path" if "符号链接" in str(exc) or "重解析点" in str(exc) else "corrupted_task_definition"
        issues.append(_issue("error", code, f"task.yaml 无法安全读取: {exc}", project=project_id, task=task_id, path=task_rel))

    plan_doc = None
    try:
        plan_yaml_path = _safe_child(managed_root, plan_rel)
        if plan_yaml_path.is_file():
            plan_doc, digest = _read_doc_and_sha(managed_root, plan_rel)
            fingerprint_parts["plan.yaml"] = digest
            if plan_doc.get("task_id") and plan_doc.get("task_id") != task_id:
                issues.append(_issue(
                    "error", "plan_task_id_mismatch",
                    f"plan.yaml 中的 task_id ({plan_doc.get('task_id')!r}) 与目录名 {task_id!r} 不一致",
                    project=project_id, task=task_id, path=plan_rel,
                ))
    except ValueError as exc:
        code = "reparse_or_unsafe_path" if "符号链接" in str(exc) or "重解析点" in str(exc) else "corrupted_plan"
        issues.append(_issue("error", code, f"plan.yaml 无法安全读取: {exc}", project=project_id, task=task_id, path=plan_rel))

    state_doc = None
    try:
        state_json_path = _safe_child(managed_root, state_rel)
        if not state_json_path.is_file():
            issues.append(_issue(
                "error", "missing_task_state", f"缺少权威任务状态文件 state.json: {task_id}",
                project=project_id, task=task_id, path=state_rel,
            ))
        else:
            state_doc, digest = _read_doc_and_sha(managed_root, state_rel)
            fingerprint_parts["state.json"] = digest
            if state_doc.get("schema_version") != 1:
                issues.append(_issue(
                    "error", "invalid_state_schema",
                    f"state.json schema_version 无效: {state_doc.get('schema_version')!r}",
                    project=project_id, task=task_id, path=state_rel,
                ))
            if state_doc.get("task_id") != task_id:
                issues.append(_issue(
                    "error", "state_task_id_mismatch",
                    f"state.json 中的 task_id ({state_doc.get('task_id')!r}) 与目录名 {task_id!r} 不一致",
                    project=project_id, task=task_id, path=state_rel,
                ))
    except ValueError as exc:
        code = "reparse_or_unsafe_path" if "符号链接" in str(exc) or "重解析点" in str(exc) else "corrupted_task_state"
        issues.append(_issue("error", code, f"state.json 无法安全读取: {exc}", project=project_id, task=task_id, path=state_rel))

    binding_doc = None
    try:
        binding_path = _safe_child(managed_root, binding_rel)
        if binding_path.is_file():
            binding_doc, digest = _read_doc_and_sha(managed_root, binding_rel)
            fingerprint_parts["binding.json"] = digest
    except ValueError as exc:
        code = "reparse_or_unsafe_path" if "符号链接" in str(exc) or "重解析点" in str(exc) else "corrupted_binding"
        issues.append(_issue("error", code, f"binding.json 无法安全读取: {exc}", project=project_id, task=task_id, path=binding_rel))

    runtime_obs, verified_doc = _resolve_runtime_observation(
        binding_doc, workspace, project_id=project_id, task_id=task_id, binding_rel=binding_rel, issues=issues,
    )
    if runtime_obs is not None:
        fingerprint_parts["runtime_observation"] = runtime_obs
    if verified_doc is not None:
        fingerprint_parts["verified_runtime_result"] = verified_doc

    # 提取四维状态（绝不将 pending_acceptance 静默升级为 completed 或 pass）
    raw_status = state_doc.get("status") if isinstance(state_doc, dict) else None
    if state_doc is None:
        exec_status = "corrupted"
    elif not isinstance(raw_status, str) or raw_status not in VALID_TASK_STATUSES:
        exec_status = "corrupted"
        issues.append(_issue(
            "error", "invalid_task_status", f"无效任务状态值: {raw_status!r}",
            project=project_id, task=task_id, path=state_rel,
        ))
    else:
        exec_status = raw_status

    binding_kind = (
        "bound" if binding_doc is not None else (
            "unbound_history" if exec_status in {"completed", "pending_acceptance"} else "unbound"
        )
    )

    execution: dict = {
        "status": exec_status,
        "source": "state.json",
        "binding": binding_kind,
    }
    if isinstance(state_doc, dict) and isinstance(state_doc.get("reason"), str) and state_doc["reason"].strip():
        execution["reason"] = state_doc["reason"].strip()

    # 验收维度：仅信任权威 state.json 或精确通过 doc_bridge._verified_result 核验的那份回链文档。
    explicit_acceptance = state_doc.get("acceptance") if isinstance(state_doc, dict) else None
    if isinstance(explicit_acceptance, dict) and isinstance(explicit_acceptance.get("verdict"), str):
        acceptance = {
            "verdict": explicit_acceptance["verdict"],
            "gate_ids": list(explicit_acceptance.get("gate_ids", []))
            if isinstance(explicit_acceptance.get("gate_ids"), list) else [],
        }
    elif verified_doc is not None and isinstance(verified_doc.get("acceptance"), dict):
        acceptance = {
            "verdict": verified_doc["acceptance"].get("verdict", "unknown"),
            "gate_ids": list(verified_doc["acceptance"].get("gate_ids", [])),
        }
    elif exec_status == "pending_acceptance":
        acceptance = {"verdict": "pending", "gate_ids": []}
    elif exec_status == "completed":
        acceptance = {"verdict": "recorded_completed", "gate_ids": []}
    elif exec_status in {"failed", "blocked"}:
        acceptance = {"verdict": "not_passed", "gate_ids": []}
    else:
        acceptance = {"verdict": "unknown", "gate_ids": []}

    # 状态冲突检测：pending_acceptance 不得声称 acceptance.verdict == "pass"，冲突项绝不计入 pass。
    if exec_status == "pending_acceptance" and acceptance.get("verdict") == "pass":
        issues.append(_issue(
            "error", "status_acceptance_conflict",
            "任务执行状态为 pending_acceptance，但验收结论声明为 pass，存在状态冲突",
            project=project_id, task=task_id, path=state_rel,
        ))
        acceptance = {"verdict": "conflict", "gate_ids": acceptance.get("gate_ids", [])}

    explicit_integration = state_doc.get("integration") if isinstance(state_doc, dict) else None
    if isinstance(explicit_integration, dict) and isinstance(explicit_integration.get("status"), str):
        integration = dict(explicit_integration)
    elif verified_doc is not None and isinstance(verified_doc.get("integration"), dict):
        integration = dict(verified_doc["integration"])
    else:
        integration = {"status": "unknown"}

    explicit_resources = state_doc.get("resources") if isinstance(state_doc, dict) else None
    if isinstance(explicit_resources, dict) and isinstance(explicit_resources.get("status"), str):
        resources = dict(explicit_resources)
    else:
        resources = {"status": "unrecorded"}

    nodes = _normalize_nodes(
        state_doc.get("nodes") if isinstance(state_doc, dict) else None,
        plan_doc,
        project_id=project_id,
        task_id=task_id,
        state_rel=state_rel,
        issues=issues,
    )

    raw_remaining = state_doc.get("remaining", []) if isinstance(state_doc, dict) else []
    if not isinstance(raw_remaining, list) or any(not isinstance(item, str) for item in raw_remaining):
        issues.append(_issue(
            "error", "invalid_remaining_field", "state.json 中的 remaining 必须是字符串列表",
            project=project_id, task=task_id, path=state_rel,
        ))
        remaining: list[str] = []
    else:
        remaining = [item.strip() for item in raw_remaining if item.strip()]

    if exec_status == "completed" and remaining:
        issues.append(_issue(
            "warning", "completed_with_remaining",
            f"任务标记为 completed 但仍有 {len(remaining)} 条未完成事项",
            project=project_id, task=task_id, path=state_rel,
        ))

    evidence, evidence_existence = _check_evidence_paths(
        managed_root, task_rel_dir,
        state_doc.get("evidence") if isinstance(state_doc, dict) else None,
        project_id=project_id, task_id=task_id, state_rel=state_rel, issues=issues,
    )
    fingerprint_parts["evidence_existence"] = evidence_existence

    blockers: list[str] = []
    if exec_status in BLOCKED_STATUSES:
        blockers.append(execution.get("reason") or f"任务处于 {exec_status} 状态")
    for err in issues:
        if err["severity"] == "error":
            blockers.append(err["message"])

    depends_on = []
    if isinstance(task_doc, dict) and isinstance(task_doc.get("depends_on"), list):
        depends_on = [item for item in task_doc["depends_on"] if isinstance(item, str)]

    healthy = not any(item["severity"] == "error" for item in issues)
    if not healthy and acceptance.get("verdict") == "pass":
        # 损坏任务绝不对外统计为验收通过。
        acceptance = {"verdict": "conflict", "gate_ids": acceptance.get("gate_ids", [])}

    return {
        "project_id": project_id,
        "task_id": task_id,
        "title": task_doc.get("title", task_id) if isinstance(task_doc, dict) else task_id,
        "depends_on": depends_on,
        "status": exec_status if healthy else "corrupted",
        "execution": execution,
        "acceptance": acceptance,
        "integration": integration,
        "resources": resources,
        "runtime_observation": runtime_obs,
        "nodes": nodes,
        "blockers": blockers,
        "remaining": remaining,
        "evidence": evidence,
        "updated_at": state_doc.get("updated_at") if isinstance(state_doc, dict) else None,
        "healthy": healthy,
        "issues": issues,
        "fingerprint": _sha_json(fingerprint_parts),
    }


def _rollup_status(total_tasks: int, execution_counts: dict[str, int], healthy: bool) -> str:
    if not healthy:
        return "corrupted"
    if total_tasks == 0:
        return "empty"
    if any(execution_counts.get(st, 0) > 0 for st in ("corrupted", "blocked", "failed", "interrupted", "stale")):
        return "blocked"
    if execution_counts.get("running", 0) > 0:
        return "running"
    if execution_counts.get("pending_acceptance", 0) > 0:
        return "pending_acceptance"
    if any(execution_counts.get(st, 0) > 0 for st in ("draft", "planned", "created")):
        return "planned"
    if execution_counts.get("completed", 0) == total_tasks:
        return "completed"
    return "unknown"


def _render_readme_auto_section(project_result: dict, newline: str = "\n") -> str:
    """生成确定性的 README 自动维护区域，不包含会引发无意义 Diff 的动态时间戳。"""
    summary = project_result["summary"]
    lines = [
        AUTO_START,
        "## 自动状态汇总",
        "",
        f"- 项目状态：`{project_result['status']}`（健康：`{'是' if project_result['healthy'] else '否'}`）",
        f"- 任务总数：{summary['total_tasks']}（直属 {summary['direct_tasks']}，子项目 {summary['descendant_projects']}）",
        f"- 执行分布：{', '.join(f'{k}={v}' for k, v in sorted(summary['execution_counts'].items())) or '无'}",
        f"- 验收分布：{', '.join(f'{k}={v}' for k, v in sorted(summary['acceptance_counts'].items())) or '无'}",
        f"- 集成分布：{', '.join(f'{k}={v}' for k, v in sorted(summary['integration_counts'].items())) or '无'}",
        f"- 资源分布：{', '.join(f'{k}={v}' for k, v in sorted(summary['resource_counts'].items())) or '无'}",
        f"- 执行节点：{summary['nodes']['completed']}/{summary['nodes']['total']} 已完成",
    ]
    if summary["children"]:
        lines.extend(["", "| 子项目 | 状态 | 任务数 | 已完成 | 待验收 | 阻塞 |", "| --- | --- | --- | --- | --- | --- |"])
        for child_id in sorted(summary["children"]):
            child = summary["children"][child_id]
            ec = child["execution_counts"]
            blocked = sum(ec.get(st, 0) for st in ("blocked", "failed", "interrupted", "stale", "corrupted"))
            lines.append(
                f"| `{child_id}` | `{child['status']}` | {child['total_tasks']} | "
                f"{ec.get('completed', 0)} | {ec.get('pending_acceptance', 0)} | {blocked} |"
            )
    if summary["tasks"]:
        lines.extend(["", "| 任务 | 执行 | 验收 | 集成 | 资源 | 节点 | 剩余事项 |", "| --- | --- | --- | --- | --- | --- | --- |"])
        for task_id in sorted(summary["tasks"]):
            task = summary["tasks"][task_id]
            node_text = f"{task['nodes']['completed']}/{task['nodes']['total']}"
            lines.append(
                f"| `{task_id}` | `{task['execution']['status']}` | `{task['acceptance']['verdict']}` | "
                f"`{task['integration'].get('status', 'unknown')}` | `{task['resources'].get('status', 'unrecorded')}` | "
                f"{node_text} | {len(task['remaining'])} |"
            )
    if summary["blocked_reasons"]:
        lines.extend(["", "### 阻塞原因", ""])
        for item in summary["blocked_reasons"]:
            lines.append(f"- `{item['project']}/{item['task']}`: {item['reason']}")
    error_issues = [item for item in project_result["issues"] if item["severity"] == "error"]
    if error_issues:
        lines.extend(["", "### 状态完整性错误", ""])
        for item in error_issues:
            lines.append(f"- `{item['code']}`: {item['message']}")
    lines.append(AUTO_END)
    return newline.join(lines)


_START_LINE_RE = re.compile(rb"(?m)^" + re.escape(AUTO_START.encode("utf-8")) + rb"\r?$")
_END_LINE_RE = re.compile(rb"(?m)^" + re.escape(AUTO_END.encode("utf-8")) + rb"\r?$")


def _inspect_readme(managed_root: Path, project_rel_dir: str, project_id: str) -> tuple[dict, list[dict]]:
    """只读检查 README 安全性与独立成行的自动区标记，供 status/doctor 与写回共享。"""
    readme_rel = f"{project_rel_dir}/README.md"
    issues: list[dict] = []
    try:
        readme_path = _safe_child(managed_root, readme_rel)
    except ValueError as exc:
        issues.append(_issue(
            "error", "reparse_or_unsafe_path", f"README.md 路径不安全或为重解析点: {exc}",
            project=project_id, path=readme_rel,
        ))
        return {"exists": False, "state": "unsafe", "raw": None, "path": None}, issues

    if not readme_path.is_file():
        return {"exists": False, "state": "missing", "raw": None, "path": readme_path}, issues

    try:
        raw = readme_path.read_bytes()
    except OSError as exc:
        issues.append(_issue(
            "error", "corrupted_readme", f"无法读取 README.md: {exc}",
            project=project_id, path=readme_rel,
        ))
        return {"exists": True, "state": "unreadable", "raw": None, "path": readme_path}, issues

    starts = list(_START_LINE_RE.finditer(raw))
    ends = list(_END_LINE_RE.finditer(raw))
    start_tokens = raw.count(AUTO_START.encode("utf-8"))
    end_tokens = raw.count(AUTO_END.encode("utf-8"))
    if start_tokens == 0 and end_tokens == 0:
        return {"exists": True, "state": "no_markers", "raw": raw, "path": readme_path}, issues

    if (len(starts) != 1 or len(ends) != 1
            or start_tokens != 1 or end_tokens != 1
            or starts[0].end() > ends[0].start()):
        issues.append(_issue(
            "error", "malformed_readme_markers",
            "README.md 中的自动区域标记必须独立成行且恰好成对出现一次，拒绝覆写",
            project=project_id, path=readme_rel,
        ))
        return {"exists": True, "state": "malformed", "raw": raw, "path": readme_path}, issues

    return {
        "exists": True,
        "state": "valid_markers",
        "raw": raw,
        "path": readme_path,
        "start_span": starts[0].span(),
        "end_span": ends[0].span(),
    }, issues


def _update_readme_from_info(readme_info: dict, project_result: dict, *,
                             create_section: bool = False) -> bool:
    """按原始字节原子更新 README 自动区，完整保留人工区字节和原有换行风格。"""
    state = readme_info["state"]
    readme_path: Path | None = readme_info["path"]
    if readme_path is None or state in {"unsafe", "unreadable", "malformed"}:
        return False

    if state == "missing":
        if not create_section:
            return False
        title = project_result.get("title") or project_result["project_id"]
        block = _render_readme_auto_section(project_result, "\n")
        return _write_bytes_atomic(readme_path, f"# {title}\n\n{block}\n".encode("utf-8"))

    raw: bytes = readme_info["raw"]
    newline_bytes = b"\r\n" if b"\r\n" in raw else b"\n"
    newline = "\r\n" if newline_bytes == b"\r\n" else "\n"
    block_bytes = _render_readme_auto_section(project_result, newline).encode("utf-8")

    if state == "no_markers":
        if not create_section:
            return False
        sep = newline_bytes if raw.endswith(newline_bytes) else (newline_bytes * 2)
        updated = raw + sep + block_bytes + newline_bytes
        return _write_bytes_atomic(readme_path, updated)

    # state == "valid_markers": 仅替换开始标记到结束标记之间的字节，人工区一字节不变。
    start_pos = readme_info["start_span"][0]
    end_pos = readme_info["end_span"][1]
    # 若结束标记所在行尾原本带有 \r，保留该 \r 之后的 \n
    suffix = raw[end_pos:]
    if raw[readme_info["end_span"][0]:end_pos].endswith(b"\r"):
        block_bytes = block_bytes + b"\r"
    updated = raw[:start_pos] + block_bytes + suffix
    return _write_bytes_atomic(readme_path, updated)


def _derive_plan_index(managed_root: Path, project_rel_dir: str, project_doc: dict | None,
                       existing_status: dict | None, *, rebuild: bool) -> tuple[dict, str | None]:
    """从权威 plan.yaml/project.yaml 重建里程碑与维护索引，并返回 plan.yaml 摘要以纳入指纹。"""
    derived: dict = {}
    plan_sha: str | None = None
    if isinstance(project_doc, dict) and isinstance(project_doc.get("plan"), str):
        plan_rel = f"{project_rel_dir}/{project_doc['plan']}"
        try:
            plan_doc, plan_sha = _read_doc_and_sha(managed_root, plan_rel)
            milestones = plan_doc.get("milestones")
            if isinstance(milestones, list) and milestones:
                ms_states = []
                for item in milestones:
                    if isinstance(item, dict) and isinstance(item.get("task"), str):
                        task_dir_rel = str(PurePosixPath(item["task"]).parent)
                        ms_states.append(f"{task_dir_rel}/state.json")
                if ms_states:
                    derived["milestone_states"] = ms_states
                    last_report_rel = f"{str(PurePosixPath(ms_states[-1]).parent)}/report.md"
                    try:
                        if _safe_child(managed_root, f"{project_rel_dir}/{last_report_rel}").is_file():
                            derived["acceptance_report"] = last_report_rel
                    except ValueError:
                        pass
            maint = plan_doc.get("maintenance_tasks")
            if isinstance(maint, list) and maint:
                mt_states = []
                for item in maint:
                    if isinstance(item, str):
                        mt_states.append(f"{str(PurePosixPath(item).parent)}/state.json")
                if mt_states:
                    derived["maintenance_states"] = mt_states
        except ValueError:
            pass
    if isinstance(project_doc, dict) and isinstance(project_doc.get("acceptance_report"), str):
        derived["acceptance_report"] = project_doc["acceptance_report"]
    # 不回填派生文件里的任意 updated_at，防止外部篡改 updated_at 被静默忽略。
    if not rebuild and isinstance(existing_status, dict):
        for key in ("acceptance_report", "milestone_states", "maintenance_states"):
            if key in existing_status and key not in derived:
                derived[key] = existing_status[key]
    return derived, plan_sha


def _aggregate_project_rel(managed_root: Path, project_rel_dir: str, *,
                           expected_parent_id: str | None = None,
                           workspace: Path | None = None,
                           write: bool = False,
                           rebuild: bool = False,
                           update_readme: bool = False,
                           create_readme_section: bool = False,
                           visiting: frozenset[str] = frozenset()) -> dict:
    project_id = PurePosixPath(project_rel_dir).name
    issues: list[dict] = []

    def _empty_corrupted(errs: list[dict]) -> dict:
        return {
            "schema_version": 1,
            "project_id": project_id,
            "parent_id": expected_parent_id,
            "title": project_id,
            "path": project_rel_dir,
            "status": "corrupted",
            "healthy": False,
            "source_fingerprint": _sha_json({"corrupted": project_rel_dir, "errors": [e["code"] for e in errs]}),
            "child_projects": [],
            "task_states": [],
            "summary": {
                "total_tasks": 0, "direct_tasks": 0, "descendant_projects": 0,
                "execution_counts": {}, "acceptance_counts": {}, "integration_counts": {},
                "resource_counts": {},
                "nodes": {"total": 0, "completed": 0, "pending": 0, "running": 0, "blocked": 0, "stale": 0, "other": 0},
                "blocked_reasons": [], "remaining_items": [], "evidence_index": [],
                "tasks": {}, "children": {},
            },
            "issues": errs,
            "written": [],
            "stale_derived_projects": [project_id],
        }

    if project_rel_dir in visiting:
        return _empty_corrupted([_issue(
            "error", "project_cycle", f"检测到嵌套项目循环引用: {project_id}",
            project=project_id, path=project_rel_dir,
        )])

    try:
        project_dir = _safe_child(managed_root, project_rel_dir)
    except ValueError as exc:
        return _empty_corrupted([_issue(
            "error", "reparse_or_unsafe_path", f"项目目录为符号链接、重解析点或路径非法: {exc}",
            project=project_id, path=project_rel_dir,
        )])

    if not project_dir.is_dir():
        return _empty_corrupted([_issue(
            "error", "missing_project_dir", f"项目目录不存在: {project_rel_dir}",
            project=project_id, path=project_rel_dir,
        )])

    next_visiting = visiting | {project_rel_dir}
    manifest_rel = f"{project_rel_dir}/project.yaml"
    project_doc: dict | None = None
    fingerprint_inputs: dict[str, object] = {"project_id": project_id, "rel_dir": project_rel_dir}

    try:
        manifest_path = _safe_child(managed_root, manifest_rel)
        if not manifest_path.is_file():
            issues.append(_issue(
                "error", "missing_project_manifest", f"缺少项目定义文件 project.yaml: {project_id}",
                project=project_id, path=manifest_rel,
            ))
        else:
            project_doc, digest = _read_doc_and_sha(managed_root, manifest_rel)
            fingerprint_inputs["project.yaml"] = digest
            if project_doc.get("id") and project_doc["id"] != project_id:
                issues.append(_issue(
                    "error", "project_id_mismatch",
                    f"project.yaml 中的 id ({project_doc['id']!r}) 与目录名 {project_id!r} 不一致",
                    project=project_id, path=manifest_rel,
                ))
    except ValueError as exc:
        code = "reparse_or_unsafe_path" if "符号链接" in str(exc) or "重解析点" in str(exc) else "corrupted_project_manifest"
        issues.append(_issue("error", code, f"project.yaml 无法安全读取: {exc}", project=project_id, path=manifest_rel))

    title = project_doc.get("title", project_id) if isinstance(project_doc, dict) else project_id
    parent_id = project_doc.get("parent_id") if isinstance(project_doc, dict) else None
    if expected_parent_id is not None and parent_id != expected_parent_id:
        issues.append(_issue(
            "error", "parent_id_mismatch",
            f"project.yaml 中的 parent_id ({parent_id!r}) 与实际目录父项目 ({expected_parent_id!r}) 不一致",
            project=project_id, path=manifest_rel,
        ))

    # 只读阶段即校验 README 标记，使 status/doctor 与写回保持一致的健康视图。
    readme_info, readme_issues = _inspect_readme(managed_root, project_rel_dir, project_id)
    issues.extend(readme_issues)
    fingerprint_inputs["readme_state"] = readme_info["state"]

    # 1. 收集并校验子项目（注册列表唯一性 + 磁盘目录安全校验）
    child_rels_by_id: dict[str, str] = {}
    if isinstance(project_doc, dict) and project_doc.get("projects") is not None:
        raw_children = project_doc["projects"]
        if not isinstance(raw_children, list) or any(not isinstance(item, str) for item in raw_children):
            issues.append(_issue(
                "error", "invalid_projects_field", "project.yaml 中的 projects 必须是相对路径列表",
                project=project_id, path=manifest_rel,
            ))
        else:
            for rel in raw_children:
                try:
                    target = _safe_child(project_dir, rel)
                    child_rel_dir = target.parent.relative_to(managed_root.resolve(strict=True)).as_posix()
                    _safe_child(managed_root, child_rel_dir)
                except ValueError as exc:
                    issues.append(_issue(
                        "error", "invalid_child_project_path", f"非法子项目路径 {rel!r}: {exc}",
                        project=project_id, path=manifest_rel,
                    ))
                    continue
                if target.name != "project.yaml" or not target.is_file():
                    issues.append(_issue(
                        "error", "missing_child_project", f"已登记子项目不存在: {rel}",
                        project=project_id, path=manifest_rel,
                    ))
                    continue
                cid = target.parent.name
                if cid in child_rels_by_id:
                    issues.append(_issue(
                        "error", "duplicate_child_project",
                        f"project.yaml 重复登记了同名子项目: {cid}",
                        project=project_id, path=manifest_rel,
                    ))
                    continue
                child_rels_by_id[cid] = child_rel_dir

    projects_sub_rel = f"{project_rel_dir}/projects"
    try:
        projects_subdir = _safe_child(managed_root, projects_sub_rel)
        if projects_subdir.is_dir():
            for entry in sorted(projects_subdir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".vl-"):
                    continue
                entry_rel = f"{projects_sub_rel}/{entry.name}"
                try:
                    checked_entry = _safe_child(managed_root, entry_rel)
                except ValueError as exc:
                    issues.append(_issue(
                        "error", "reparse_or_unsafe_path",
                        f"子项目入口为符号链接或重解析点 ({entry.name}): {exc}",
                        project=project_id, path=entry_rel,
                    ))
                    continue
                if checked_entry.is_dir():
                    try:
                        has_manifest = _safe_child(managed_root, f"{entry_rel}/project.yaml").is_file()
                    except ValueError as exc:
                        issues.append(_issue(
                            "error", "reparse_or_unsafe_path",
                            f"子项目 project.yaml 为符号链接或重解析点: {exc}",
                            project=project_id, path=f"{entry_rel}/project.yaml",
                        ))
                        continue
                    if has_manifest and entry.name not in child_rels_by_id:
                        issues.append(_issue(
                            "warning", "unregistered_child_project",
                            f"发现未在 project.yaml 中登记的子项目目录: {entry.name}",
                            project=project_id, path=entry_rel,
                        ))
                        child_rels_by_id[entry.name] = entry_rel
    except ValueError as exc:
        issues.append(_issue(
            "error", "reparse_or_unsafe_path", f"projects 子目录为符号链接或重解析点: {exc}",
            project=project_id, path=projects_sub_rel,
        ))

    # 2. 收集并校验直属任务（注册列表唯一性 + 磁盘目录安全校验）
    task_rels_by_id: dict[str, str] = {}
    registered_task_ids: set[str] = set()
    if isinstance(project_doc, dict) and project_doc.get("tasks") is not None:
        raw_tasks = project_doc["tasks"]
        if not isinstance(raw_tasks, list) or any(not isinstance(item, str) for item in raw_tasks):
            issues.append(_issue(
                "error", "invalid_tasks_field", "project.yaml 中的 tasks 必须是相对路径列表",
                project=project_id, path=manifest_rel,
            ))
        else:
            for rel in raw_tasks:
                try:
                    target = _safe_child(project_dir, rel)
                    task_rel_dir = target.parent.relative_to(managed_root.resolve(strict=True)).as_posix()
                    _safe_child(managed_root, task_rel_dir)
                except ValueError as exc:
                    issues.append(_issue(
                        "error", "invalid_task_path", f"非法任务路径 {rel!r}: {exc}",
                        project=project_id, path=manifest_rel,
                    ))
                    continue
                if target.name != "task.yaml" or not target.parent.is_dir():
                    issues.append(_issue(
                        "error", "missing_registered_task", f"已登记任务目录不存在: {rel}",
                        project=project_id, path=manifest_rel,
                    ))
                    continue
                tid = target.parent.name
                if tid in task_rels_by_id:
                    issues.append(_issue(
                        "error", "duplicate_task_registration",
                        f"project.yaml 重复登记了同名任务: {tid}",
                        project=project_id, task=tid, path=manifest_rel,
                    ))
                    continue
                task_rels_by_id[tid] = task_rel_dir
                registered_task_ids.add(tid)

    tasks_sub_rel = f"{project_rel_dir}/tasks"
    try:
        tasks_subdir = _safe_child(managed_root, tasks_sub_rel)
        if tasks_subdir.is_dir():
            for entry in sorted(tasks_subdir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".vl-"):
                    continue
                entry_rel = f"{tasks_sub_rel}/{entry.name}"
                try:
                    checked_entry = _safe_child(managed_root, entry_rel)
                except ValueError as exc:
                    issues.append(_issue(
                        "error", "reparse_or_unsafe_path",
                        f"任务入口为符号链接或重解析点 ({entry.name}): {exc}",
                        project=project_id, task=entry.name, path=entry_rel,
                    ))
                    continue
                if checked_entry.is_dir() and entry.name not in task_rels_by_id:
                    if registered_task_ids:
                        issues.append(_issue(
                            "warning", "unregistered_task_dir",
                            f"发现未在 project.yaml 中登记的任务目录: {entry.name}",
                            project=project_id, task=entry.name, path=entry_rel,
                        ))
                    task_rels_by_id[entry.name] = entry_rel
    except ValueError as exc:
        issues.append(_issue(
            "error", "reparse_or_unsafe_path", f"tasks 子目录为符号链接或重解析点: {exc}",
            project=project_id, path=tasks_sub_rel,
        ))

    # 3. 递归聚合子项目（自底向上）
    child_results: dict[str, dict] = {}
    written_files: list[str] = []
    for cid in sorted(child_rels_by_id):
        child = _aggregate_project_rel(
            managed_root,
            child_rels_by_id[cid],
            expected_parent_id=project_id,
            workspace=workspace,
            write=write,
            rebuild=rebuild,
            update_readme=update_readme,
            create_readme_section=create_readme_section,
            visiting=next_visiting,
        )
        child_results[cid] = child
        written_files.extend(child.get("written", []))

    # 4. 读取并检验直属任务权威状态
    direct_tasks: dict[str, dict] = {}
    for tid in sorted(task_rels_by_id):
        direct_tasks[tid] = _inspect_task(managed_root, project_id, task_rels_by_id[tid], workspace=workspace)

    # 5. 计算聚合指纹与统计汇总（将权威 plan.yaml 摘要一并纳入指纹）
    preserved_index, plan_sha = _derive_plan_index(managed_root, project_rel_dir, project_doc, None, rebuild=True)
    if plan_sha is not None:
        fingerprint_inputs["plan.yaml"] = plan_sha
    fingerprint_inputs["children"] = {cid: child_results[cid]["source_fingerprint"] for cid in sorted(child_results)}
    fingerprint_inputs["tasks"] = {tid: direct_tasks[tid]["fingerprint"] for tid in sorted(direct_tasks)}
    fingerprint_inputs["direct_issues"] = [item["code"] + ":" + item["message"] for item in issues]
    source_fingerprint = _sha_json(fingerprint_inputs)

    exec_counts: Counter[str] = Counter()
    acc_counts: Counter[str] = Counter()
    int_counts: Counter[str] = Counter()
    res_counts: Counter[str] = Counter()
    node_totals: Counter[str] = Counter()
    blocked_reasons: list[dict] = []
    remaining_items: list[dict] = []
    evidence_index: list[dict] = []
    all_issues: list[dict] = list(issues)

    task_summaries: dict[str, dict] = {}
    for tid in sorted(direct_tasks):
        t = direct_tasks[tid]
        exec_counts[t["status"]] += 1
        acc_counts[t["acceptance"]["verdict"]] += 1
        int_counts[t["integration"].get("status", "unknown")] += 1
        res_counts[t["resources"].get("status", "unrecorded")] += 1
        for key in ("total", "completed", "pending", "running", "blocked", "stale", "other"):
            node_totals[key] += t["nodes"][key]
        for reason in t["blockers"]:
            blocked_reasons.append({"project": project_id, "task": tid, "reason": reason})
        for item in t["remaining"]:
            remaining_items.append({"project": project_id, "task": tid, "item": item})
        if t["evidence"]:
            evidence_index.append({"project": project_id, "task": tid, "paths": t["evidence"]})
        all_issues.extend(t["issues"])
        task_entry = {
            "title": t["title"],
            "status": t["status"],
            "depends_on": t["depends_on"],
            "execution": t["execution"],
            "acceptance": t["acceptance"],
            "integration": t["integration"],
            "resources": t["resources"],
            "nodes": {
                "total": t["nodes"]["total"],
                "completed": t["nodes"]["completed"],
                "completed_ids": t["nodes"]["completed_ids"],
                "incomplete_ids": t["nodes"]["incomplete_ids"],
            },
            "blockers": t["blockers"],
            "remaining": t["remaining"],
            "evidence": t["evidence"],
            "updated_at": t["updated_at"],
            "healthy": t["healthy"],
        }
        if t.get("runtime_observation") is not None:
            task_entry["runtime_observation"] = t["runtime_observation"]
        task_summaries[tid] = task_entry

    child_summaries: dict[str, dict] = {}
    descendant_projects = len(child_results)
    for cid in sorted(child_results):
        c = child_results[cid]
        cs = c["summary"]
        descendant_projects += cs["descendant_projects"]
        exec_counts.update(cs["execution_counts"])
        acc_counts.update(cs["acceptance_counts"])
        int_counts.update(cs["integration_counts"])
        res_counts.update(cs["resource_counts"])
        for key in ("total", "completed", "pending", "running", "blocked", "stale", "other"):
            node_totals[key] += cs["nodes"][key]
        blocked_reasons.extend(cs["blocked_reasons"])
        remaining_items.extend(cs["remaining_items"])
        evidence_index.extend(cs["evidence_index"])
        all_issues.extend(c["issues"])
        child_summaries[cid] = {
            "title": c["title"],
            "status": c["status"],
            "healthy": c["healthy"],
            "total_tasks": cs["total_tasks"],
            "execution_counts": cs["execution_counts"],
            "acceptance_counts": cs["acceptance_counts"],
            "integration_counts": cs["integration_counts"],
            "resource_counts": cs["resource_counts"],
            "nodes": cs["nodes"],
        }

    total_tasks = sum(exec_counts.values())
    healthy = not any(item["severity"] == "error" for item in all_issues)
    project_status = _rollup_status(total_tasks, dict(exec_counts), healthy)

    summary = {
        "total_tasks": total_tasks,
        "direct_tasks": len(direct_tasks),
        "descendant_projects": descendant_projects,
        "execution_counts": dict(sorted(exec_counts.items())),
        "acceptance_counts": dict(sorted(acc_counts.items())),
        "integration_counts": dict(sorted(int_counts.items())),
        "resource_counts": dict(sorted(res_counts.items())),
        "nodes": {key: node_totals[key] for key in ("total", "completed", "pending", "running", "blocked", "stale", "other")},
        "blocked_reasons": blocked_reasons,
        "remaining_items": remaining_items,
        "evidence_index": evidence_index,
        "tasks": task_summaries,
        "children": child_summaries,
    }

    child_projects_list = [f"projects/{cid}/status.json" for cid in sorted(child_results)]
    task_states_list = [f"tasks/{tid}/state.json" for tid in sorted(direct_tasks)]

    # 6. 构造完整规范化派生 status.json，并与现有磁盘内容做完整对比（防止篡改漏检）
    status_rel = f"{project_rel_dir}/status.json"
    existing_status = None
    existing_status_bytes = None
    status_path = None
    try:
        status_path = _safe_child(managed_root, status_rel)
        if status_path.is_file():
            existing_status_bytes = status_path.read_bytes()
            existing_status = storage.parse_doc_bytes(existing_status_bytes, ".json", str(status_path))
    except ValueError as exc:
        if "符号链接" in str(exc) or "重解析点" in str(exc):
            all_issues.append(_issue(
                "error", "reparse_or_unsafe_path", f"status.json 为符号链接或重解析点: {exc}",
                project=project_id, path=status_rel,
            ))
            healthy = False
            project_status = "corrupted"
            status_path = None
        else:
            existing_status = None

    preserved_index, _ = _derive_plan_index(managed_root, project_rel_dir, project_doc, existing_status, rebuild=rebuild)
    expected_doc: dict = {
        "schema_version": 1,
        "project_id": project_id,
    }
    if parent_id is not None:
        expected_doc["parent_id"] = parent_id
    for key in ("acceptance_report", "milestone_states", "maintenance_states"):
        if key in preserved_index:
            expected_doc[key] = preserved_index[key]
    if child_projects_list:
        expected_doc["child_projects"] = child_projects_list
    if task_states_list:
        expected_doc["task_states"] = task_states_list
    expected_doc["status"] = project_status
    expected_doc["healthy"] = healthy
    expected_doc["source_fingerprint"] = source_fingerprint
    expected_doc["summary"] = summary
    expected_doc["issues"] = all_issues

    expected_bytes = _serialize_json(expected_doc)
    derived_stale = existing_status_bytes != expected_bytes

    stale_projects = [cid for c in child_results.values() for cid in c.get("stale_derived_projects", [])]
    if derived_stale:
        stale_projects.append(project_id)

    result = {
        "schema_version": 1,
        "project_id": project_id,
        "parent_id": parent_id,
        "title": title,
        "path": project_rel_dir,
        "status": project_status,
        "healthy": healthy,
        "source_fingerprint": source_fingerprint,
        "child_projects": child_projects_list,
        "task_states": task_states_list,
        "summary": summary,
        "issues": all_issues,
        "written": written_files,
        "stale_derived_projects": sorted(set(stale_projects)),
    }

    # 7. 派生输出写入（原子、幂等、全内容比对）
    if write:
        if status_path is not None and (rebuild or derived_stale):
            if _write_bytes_atomic(status_path, expected_bytes):
                written_files.append(status_rel)
            result["stale_derived_projects"] = [p for p in result["stale_derived_projects"] if p != project_id]
        if update_readme:
            if _update_readme_from_info(readme_info, result, create_section=create_readme_section):
                written_files.append(f"{project_rel_dir}/README.md")

    return result


def _discover_root_project_rels(managed_root: Path, repo: Path) -> tuple[list[str], list[dict]]:
    """安全发现所有顶层托管项目相对路径，拒绝符号链接并记录完整性错误。"""
    roots: list[str] = []
    issues: list[dict] = []
    try:
        projects_dir = _safe_child(managed_root, "projects")
    except ValueError as exc:
        return [], [_issue("error", "reparse_or_unsafe_path", f"managed/projects 为重解析点: {exc}", path="projects")]

    if projects_dir.is_dir():
        for entry in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".vl-"):
                continue
            rel = f"projects/{entry.name}"
            try:
                checked = _safe_child(managed_root, rel)
                if checked.is_dir() and _safe_child(managed_root, f"{rel}/project.yaml").is_file():
                    roots.append(rel)
            except ValueError as exc:
                issues.append(_issue(
                    "error", "reparse_or_unsafe_path", f"顶层项目入口不安全 ({entry.name}): {exc}",
                    project=entry.name, path=rel,
                ))

    manifest = storage.managed_manifest(repo)
    for pid, rel in sorted(manifest.get("projects", {}).items()):
        try:
            target = _safe_child(managed_root, rel)
        except ValueError as exc:
            issues.append(_issue("error", "reparse_or_unsafe_path", f"managed.yaml 指向不安全路径: {exc}", project=pid, path=rel))
            continue
        if not target.is_file():
            issues.append(_issue("error", "missing_manifest_project", f"managed.yaml 指向的项目文件不存在: {pid} -> {rel}", project=pid, path=rel))
            continue
        p_rel = str(PurePosixPath(rel).parent)
        if not any(p_rel == r or p_rel.startswith(f"{r}/") for r in roots):
            roots.append(p_rel)
    return roots, issues


def aggregate_repository(repo, *, workspace=None, write: bool = False,
                         rebuild: bool = False, update_readme: bool = False,
                         create_readme_section: bool = False) -> dict:
    """对整个仓库的托管项目树执行确定性递归聚合。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    lock_path = storage.safe_path(managed.parent, ".vl-managed-init.lock")

    def _run() -> dict:
        roots, root_issues = _discover_root_project_rels(managed, repo_path)
        ws = Path(workspace).expanduser().resolve() if workspace else None
        projects = [
            _aggregate_project_rel(
                managed,
                root_rel,
                workspace=ws,
                write=write,
                rebuild=rebuild,
                update_readme=update_readme,
                create_readme_section=create_readme_section,
            )
            for root_rel in roots
        ]
        all_issues = list(root_issues) + [item for proj in projects for item in proj["issues"]]
        written = [item for proj in projects for item in proj["written"]]
        healthy = not any(item["severity"] == "error" for item in all_issues)
        return {
            "schema_version": 1,
            "repository": str(repo_path),
            "managed": str(managed),
            "healthy": healthy,
            "roots": projects,
            "issues": all_issues,
            "written": written,
        }

    if write:
        with storage.file_lock_retry(lock_path):
            return _run()
    # 只读路径绝不创建锁文件，避免 status/doctor 产生副作用。
    return _run()


def _expected_parent_from_rel(managed_root: Path, project_rel: str) -> str | None:
    parts = PurePosixPath(project_rel).parts
    if len(parts) >= 3 and parts[-2] == "projects":
        candidate = "/".join(parts[:-2])
        try:
            if _safe_child(managed_root, f"{candidate}/project.yaml").is_file():
                return PurePosixPath(candidate).name
        except ValueError:
            return None
    return None


def aggregate_project(repo, project_id: str, *, workspace=None, write: bool = False,
                      rebuild: bool = False, update_readme: bool = False,
                      create_readme_section: bool = False) -> dict:
    """对指定托管项目及其所有后代子项目执行确定性递归聚合。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    lock_path = storage.safe_path(managed.parent, ".vl-managed-init.lock")
    ws = Path(workspace).expanduser().resolve() if workspace else None

    def _run() -> dict:
        project_dir = storage.managed_project_dir(repo_path, project_id)
        project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()
        return _aggregate_project_rel(
            managed, project_rel,
            expected_parent_id=_expected_parent_from_rel(managed, project_rel),
            workspace=ws, write=write, rebuild=rebuild,
            update_readme=update_readme, create_readme_section=create_readme_section,
        )

    if write:
        with storage.file_lock_retry(lock_path):
            return _run()
    return _run()


def refresh_ancestors(repo, project_id: str, *, workspace=None, write: bool = True,
                      rebuild: bool = False, update_readme: bool = True,
                      create_readme_section: bool = False) -> dict:
    """从指定项目沿目录层级与 parent_id 链向上校验直至根项目，原子刷新全部祖先派生状态。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    lock_path = storage.safe_path(managed.parent, ".vl-managed-init.lock")
    ws = Path(workspace).expanduser().resolve() if workspace else None

    with storage.file_lock_retry(lock_path):
        managed_resolved = managed.resolve(strict=True)
        current_dir = storage.managed_project_dir(repo_path, project_id).resolve(strict=True)
        current_rel = current_dir.relative_to(managed_resolved).as_posix()
        chain: list[str] = []
        chain_issues: list[dict] = []
        seen: set[str] = set()

        while True:
            if current_rel in seen:
                chain_issues.append(_issue(
                    "error", "project_cycle", f"祖先刷新发现循环父子关系: {current_rel}",
                    project=PurePosixPath(current_rel).name, path=current_rel,
                ))
                break
            seen.add(current_rel)
            chain.append(PurePosixPath(current_rel).name)

            # 实际目录层级父项目（经由 safe_path 防护，绝不跟随重解析点）
            parts = PurePosixPath(current_rel).parts
            dir_parent_rel = None
            if len(parts) >= 3 and parts[-2] == "projects":
                candidate = "/".join(parts[:-2])
                try:
                    if _safe_child(managed, f"{candidate}/project.yaml").is_file():
                        dir_parent_rel = candidate
                except ValueError as exc:
                    chain_issues.append(_issue(
                        "error", "reparse_or_unsafe_path", f"父项目路径不安全或为重解析点: {exc}",
                        project=PurePosixPath(current_rel).name, path=candidate,
                    ))

            # 声明的 parent_id
            declared_parent_rel = None
            try:
                doc, _ = _read_doc_and_sha(managed, f"{current_rel}/project.yaml")
                pid = doc.get("parent_id")
                if isinstance(pid, str) and pid:
                    declared_dir = storage.managed_project_dir(repo_path, pid).resolve(strict=True)
                    declared_parent_rel = declared_dir.relative_to(managed_resolved).as_posix()
            except ValueError as exc:
                chain_issues.append(_issue(
                    "error", "parent_resolution_error", f"无法解析父项目关系: {exc}",
                    project=PurePosixPath(current_rel).name, path=f"{current_rel}/project.yaml",
                ))

            if dir_parent_rel is not None and declared_parent_rel is not None and dir_parent_rel != declared_parent_rel:
                chain_issues.append(_issue(
                    "error", "parent_id_mismatch",
                    f"项目 {PurePosixPath(current_rel).name} 声明的 parent_id 指向 {declared_parent_rel}，与实际目录父项目 {dir_parent_rel} 冲突",
                    project=PurePosixPath(current_rel).name, path=f"{current_rel}/project.yaml",
                ))
                # 冲突时沿着实际目录树继续至顶层，确保报错可见且不会静默切到另一棵树
                next_rel = dir_parent_rel
            else:
                next_rel = dir_parent_rel or declared_parent_rel

            if next_rel is None:
                top_rel = current_rel
                break
            current_rel = next_rel
        else:
            top_rel = current_rel

        aggregated = _aggregate_project_rel(
            managed, top_rel, workspace=ws, write=write, rebuild=rebuild,
            update_readme=update_readme, create_readme_section=create_readme_section,
        )
        all_issues = list(chain_issues) + list(aggregated["issues"])
        healthy = not any(item["severity"] == "error" for item in all_issues)
        return {
            "schema_version": 1,
            "origin_project": project_id,
            "refreshed_chain": chain,
            "root": aggregated,
            "healthy": healthy,
            "written": aggregated["written"],
            "issues": all_issues,
        }


def check_derived_freshness(repo, *, workspace=None) -> list[str]:
    """只读检查哪些项目的派生 status.json 缺失、过期或与权威计算结果不一致。"""
    report = aggregate_repository(repo, workspace=workspace, write=False)
    stale: list[str] = []
    for root in report["roots"]:
        stale.extend(root.get("stale_derived_projects", []))
    return sorted(set(stale))
