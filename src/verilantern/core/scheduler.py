"""确定性任务与执行节点依赖图校验、调度候选发现、上游失效检测与并发防重领取。

本模块复用：
- `state_aggregator`：读取权威四维任务状态与健康诊断
- `incremental`：复用托管 DAG 传递影响评估
- `storage`：`safe_path` 路径防护与 `file_lock_retry` 并发锁
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import state_aggregator as agg
from . import storage


VALID_REQUIREMENTS = frozenset({"execution", "acceptance", "integration"})
DEFAULT_REQUIREMENT = "acceptance"


def _now_ts() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _sha_json(data) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _find_cycle(graph: dict[str, list[str]]) -> list[str]:
    """确定性查找一个有向环路径，便于报错定位。"""
    state: dict[str, int] = {}  # 0=未访 1=访问中 2=已完成
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in graph.get(node, ()):
            if dep not in graph:
                continue
            st = state.get(dep, 0)
            if st == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if st == 0:
                found = dfs(dep)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for key in sorted(graph):
        if state.get(key, 0) == 0:
            found = dfs(key)
            if found:
                return found
    return []


def _parse_dependency_entries(raw_deps, *, default_requirement: str = DEFAULT_REQUIREMENT,
                              owner_id: str, errors: list[dict], kind: str) -> list[dict]:
    """解析字符串或结构化依赖项，支持 execution / acceptance / integration 前置级别。"""
    if raw_deps is None:
        return []
    if not isinstance(raw_deps, list):
        errors.append({
            "code": "invalid_dependency_list",
            "owner": owner_id,
            "kind": kind,
            "message": f"{kind} {owner_id!r} 的 depends_on 必须是列表",
        })
        return []
    parsed: list[dict] = []
    seen: set[str] = set()
    for item in raw_deps:
        if isinstance(item, str):
            dep_id = item
            req = default_requirement
        elif isinstance(item, dict) and set(item) <= {"task", "id", "require"}:
            dep_id = item.get("task") if kind == "task" else item.get("id", item.get("task"))
            req = item.get("require", default_requirement)
        else:
            errors.append({
                "code": "illegal_dependency_reference",
                "owner": owner_id,
                "kind": kind,
                "message": f"{kind} {owner_id!r} 包含非法依赖格式: {item!r}",
            })
            continue
        try:
            storage._id(dep_id)
        except ValueError:
            errors.append({
                "code": "illegal_dependency_reference",
                "owner": owner_id,
                "kind": kind,
                "message": f"{kind} {owner_id!r} 引用了非法标识符: {dep_id!r}",
            })
            continue
        if not isinstance(req, str) or req not in VALID_REQUIREMENTS:
            errors.append({
                "code": "invalid_dependency_requirement",
                "owner": owner_id,
                "kind": kind,
                "message": f"{kind} {owner_id!r} 对 {dep_id!r} 声明了未知前置级别: {req!r}",
            })
            continue
        if dep_id == owner_id:
            errors.append({
                "code": "self_dependency",
                "owner": owner_id,
                "kind": kind,
                "message": f"{kind} {owner_id!r} 不能依赖自身",
            })
            continue
        if dep_id in seen:
            errors.append({
                "code": "duplicate_dependency",
                "owner": owner_id,
                "kind": kind,
                "message": f"{kind} {owner_id!r} 重复声明依赖 {dep_id!r}",
            })
            continue
        seen.add(dep_id)
        parsed.append({"id": dep_id, "require": req})
    return parsed


def validate_node_dag(nodes: list[dict]) -> dict:
    """校验单个任务内执行节点的 DAG，返回拓扑顺序、并行波次与结构化错误。"""
    errors: list[dict] = []
    by_id: dict[str, dict] = {}
    deps_map: dict[str, list[dict]] = {}
    if not isinstance(nodes, list):
        return {"valid": False, "order": [], "waves": [], "errors": [{
            "code": "invalid_nodes_list", "owner": None, "kind": "node", "message": "nodes 必须是列表",
        }]}
    for entry in nodes:
        if not isinstance(entry, dict) or "id" not in entry:
            errors.append({
                "code": "invalid_node_entry", "owner": None, "kind": "node",
                "message": f"无效节点定义: {entry!r}",
            })
            continue
        nid = entry["id"]
        try:
            storage._id(nid)
        except ValueError:
            errors.append({
                "code": "illegal_node_id", "owner": str(nid), "kind": "node",
                "message": f"非法节点 ID: {nid!r}",
            })
            continue
        if nid in by_id:
            errors.append({
                "code": "duplicate_node_id", "owner": nid, "kind": "node",
                "message": f"重复节点 ID: {nid}",
            })
            continue
        by_id[nid] = entry
        deps_map[nid] = _parse_dependency_entries(
            entry.get("depends_on", []),
            default_requirement="execution",
            owner_id=nid,
            errors=errors,
            kind="node",
        )

    # 检查缺失依赖
    raw_graph: dict[str, list[str]] = {}
    for nid in sorted(by_id):
        valid_deps: list[str] = []
        for dep in deps_map[nid]:
            if dep["id"] not in by_id:
                errors.append({
                    "code": "missing_dependency",
                    "owner": nid,
                    "kind": "node",
                    "dependency": dep["id"],
                    "message": f"节点 {nid!r} 引用了不存在的依赖节点 {dep['id']!r}",
                })
            else:
                valid_deps.append(dep["id"])
        raw_graph[nid] = valid_deps

    if errors:
        return {"valid": False, "order": [], "waves": [], "errors": errors}

    sorter = TopologicalSorter({nid: raw_graph[nid] for nid in sorted(raw_graph)})
    try:
        sorter.prepare()
    except CycleError:
        cycle = _find_cycle(raw_graph)
        errors.append({
            "code": "dependency_cycle",
            "owner": cycle[0] if cycle else None,
            "kind": "node",
            "cycle": cycle,
            "message": f"节点依赖成环: {' -> '.join(cycle)}" if cycle else "节点依赖成环",
        })
        return {"valid": False, "order": [], "waves": [], "errors": errors}

    order: list[str] = []
    waves: list[list[str]] = []
    while sorter.is_active():
        ready = sorted(sorter.get_ready())
        waves.append(ready)
        order.extend(ready)
        for item in ready:
            sorter.done(item)
    return {"valid": True, "order": order, "waves": waves, "errors": [], "nodes": by_id, "deps": deps_map}


def schedule_task_nodes(plan_doc: dict, state_doc: dict) -> dict:
    """对单任务内部执行节点执行确定性 DAG 调度，返回 Ready/Blocked/Running/Completed 集合。"""
    nodes_list = plan_doc.get("nodes", []) if isinstance(plan_doc, dict) else []
    dag = validate_node_dag(nodes_list)
    if not dag["valid"]:
        return {
            "valid": False, "errors": dag["errors"],
            "ready": [], "blocked": {}, "running": [], "completed": [], "stale": [],
            "waves": [],
        }

    raw_states = state_doc.get("nodes", {}) if isinstance(state_doc, dict) else {}
    node_status: dict[str, str] = {}
    node_records: dict[str, dict] = {}
    for nid in dag["order"]:
        val = raw_states.get(nid, "pending")
        if isinstance(val, dict):
            node_status[nid] = str(val.get("status", "pending"))
            node_records[nid] = val
        elif isinstance(val, str):
            node_status[nid] = val
            node_records[nid] = {"status": val}
        else:
            node_status[nid] = "corrupted"
            node_records[nid] = {"status": "corrupted"}

    ready: list[str] = []
    blocked: dict[str, list[str]] = {}
    running: list[str] = []
    completed: list[str] = []
    stale: list[str] = []

    def _node_dep_satisfied(dep_id: str, require: str) -> tuple[bool, str | None]:
        dep_st = node_status[dep_id]
        rec = node_records[dep_id]
        if dep_st != "completed":
            return False, f"前置节点 {dep_id} 尚未完成（当前：{dep_st}）"
        if require == "execution":
            return True, None
        if require == "acceptance":
            acc = rec.get("acceptance")
            gates = rec.get("gates")
            acc_ok = (isinstance(acc, dict) and acc.get("verdict") == "pass") or (
                isinstance(gates, dict) and bool(gates) and all(v in {"pass", "mock_pass", "approve"} for v in gates.values())
            )
            if not acc_ok:
                return False, f"前置节点 {dep_id} 尚未记录验收通过（require=acceptance）"
            return True, None
        # require == "integration"
        integ = rec.get("integration")
        integ_ok = (isinstance(integ, dict) and integ.get("status") == "merged") or rec.get("integrated") is True
        if not integ_ok:
            return False, f"前置节点 {dep_id} 尚未记录集成完成（require=integration）"
        return True, None

    for nid in dag["order"]:
        st = node_status[nid]
        if st == "completed":
            completed.append(nid)
            continue
        if st in {"running", "submitted", "checking"}:
            running.append(nid)
            continue
        if st == "stale":
            stale.append(nid)
        reasons = []
        if st in {"blocked", "failed", "interrupted", "corrupted"}:
            reasons.append(f"节点自身处于 {st} 状态")
        for dep in dag["deps"][nid]:
            ok, msg = _node_dep_satisfied(dep["id"], dep["require"])
            if not ok and msg:
                reasons.append(msg)
        if reasons:
            blocked[nid] = reasons
        else:
            ready.append(nid)

    return {
        "valid": True,
        "errors": [],
        "order": dag["order"],
        "waves": dag["waves"],
        "ready": ready,
        "parallel_candidates": ready,
        "blocked": blocked,
        "running": running,
        "completed": completed,
        "stale": stale,
    }


def _task_version_fingerprint(managed_root: Path, task_rel_dir: str) -> str:
    """计算任务的确定性版本指纹（task.yaml 声明的 prompt 文件、task.yaml、plan.yaml、spec/** 及关键状态字段）。"""
    parts: dict[str, object] = {"task_rel_dir": task_rel_dir}
    prompt_name = "prompt.md"
    try:
        tpath = storage.safe_path(managed_root, f"{task_rel_dir}/task.yaml")
        if tpath.is_file():
            parts["task.yaml"] = _sha_file(tpath)
            tdoc = storage.read_doc(tpath)
            if isinstance(tdoc.get("prompt"), str) and tdoc["prompt"].strip():
                prompt_name = tdoc["prompt"]
    except ValueError:
        parts["task.yaml"] = "unsafe"
    for label, name in (("prompt", prompt_name), ("plan.yaml", "plan.yaml")):
        rel = f"{task_rel_dir}/{name}"
        try:
            p = storage.safe_path(managed_root, rel)
            if p.is_file():
                parts[label] = _sha_file(p)
        except ValueError:
            parts[label] = "unsafe"
    spec_rel = f"{task_rel_dir}/spec"
    try:
        spec_dir = storage.safe_path(managed_root, spec_rel)
        if spec_dir.is_dir():
            specs = {}
            for item in sorted(spec_dir.rglob("*")):
                rel_item = f"{spec_rel}/{item.relative_to(spec_dir).as_posix()}"
                checked = storage.safe_path(managed_root, rel_item)
                if checked.is_file():
                    specs[item.relative_to(spec_dir).as_posix()] = _sha_file(checked)
            parts["spec"] = specs
    except ValueError:
        parts["spec"] = "unsafe"
    try:
        state_path = storage.safe_path(managed_root, f"{task_rel_dir}/state.json")
        if state_path.is_file():
            state = storage.read_doc(state_path)
            parts["state_version"] = {
                "revision": state.get("revision"),
                "status": state.get("status"),
                "implementation_commit": state.get("implementation_commit"),
                "base_commit": state.get("base_commit"),
                "acceptance": state.get("acceptance"),
                "integration": state.get("integration"),
            }
    except ValueError:
        parts["state_version"] = "corrupted"
    return _sha_json(parts)


def _requirement_satisfied(dep_summary: dict, requirement: str) -> tuple[bool, str | None]:
    """根据前置级别（execution / acceptance / integration）判断上游任务是否满足条件。"""
    if not dep_summary.get("healthy", False):
        return False, f"前置任务状态损坏或冲突（{dep_summary.get('status')}）"
    exec_status = dep_summary["execution"]["status"]
    acc_verdict = dep_summary["acceptance"]["verdict"]
    int_status = dep_summary["integration"].get("status", "unknown")

    if exec_status != "completed":
        return False, f"前置任务执行未完成（当前：{exec_status}）"
    if requirement == "execution":
        return True, None
    if acc_verdict not in {"pass", "recorded_completed"}:
        return False, f"前置任务尚未验收通过（当前验收结论：{acc_verdict}）"
    if requirement == "acceptance":
        return True, None
    if int_status != "merged":
        return False, f"前置任务尚未完成集成（当前集成状态：{int_status}）"
    return True, None


def _claims_root(repo: Path, workspace: Path | None = None, *, create: bool = True) -> Path:
    """托管任务租约固定存放于仓库 `.verilantern/local/claims`，不受 workspace 参数分裂。"""
    del workspace
    root = storage.safe_path(repo, ".verilantern/local/claims")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _claim_file(repo: Path, project_id: str, task_id: str, workspace: Path | None = None, *, create: bool = True) -> Path:
    del workspace
    target = storage.safe_path(repo, f".verilantern/local/claims/{storage._id(project_id)}/{storage._id(task_id)}.json")
    if create:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _active_claim(claim_path: Path, *, now: float | None = None) -> dict | None:
    if not claim_path.is_file():
        return None
    try:
        doc = storage.read_doc(claim_path)
    except ValueError:
        return None
    expires = doc.get("expires_at_epoch")
    current = _now_ts() if now is None else now
    if isinstance(expires, (int, float)) and expires > current:
        return doc
    return None


def schedule_project(repo, project_id: str, *, workspace=None,
                     default_requirement: str = DEFAULT_REQUIREMENT,
                     max_parallel: int | None = None,
                     authorized: bool = False,
                     budget_status: dict | None = None,
                     now: float | None = None) -> dict:
    """构建并校验项目任务 DAG，计算 Ready/Blocked/Running/Completed、上游失效与下一批候选。"""
    if default_requirement not in VALID_REQUIREMENTS:
        raise ValueError(f"无效默认前置级别: {default_requirement!r}")
    if max_parallel is not None and (type(max_parallel) is not int or max_parallel < 1):
        raise ValueError("max_parallel 必须是正整数")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()

    aggregated = agg.aggregate_project(repo_path, project_id, workspace=ws, write=False)
    tasks_summary = aggregated["summary"]["tasks"]

    errors: list[dict] = []
    deps_map: dict[str, list[dict]] = {}
    task_docs: dict[str, dict] = {}
    state_docs: dict[str, dict] = {}
    node_schedules: dict[str, dict] = {}
    fingerprints: dict[str, str] = {}

    for tid in sorted(tasks_summary):
        task_rel_dir = f"{project_rel}/tasks/{tid}"
        fingerprints[tid] = _task_version_fingerprint(managed, task_rel_dir)
        try:
            tdoc = storage.read_doc(storage.safe_path(managed, f"{task_rel_dir}/task.yaml"))
            task_docs[tid] = tdoc
        except ValueError as exc:
            errors.append({
                "code": "corrupted_task_definition", "owner": tid, "kind": "task",
                "message": f"无法读取任务定义 {tid}: {exc}",
            })
            deps_map[tid] = []
            continue

        # 支持 task.yaml 中显式声明 dependency_requirements（按依赖 ID 覆盖前置级别）或结构化 depends_on
        req_overrides = tdoc.get("dependency_requirements")
        if req_overrides is not None and not isinstance(req_overrides, dict):
            errors.append({
                "code": "invalid_dependency_requirement", "owner": tid, "kind": "task",
                "message": f"任务 {tid!r} 的 dependency_requirements 必须是映射",
            })
            req_overrides = {}
        req_overrides = req_overrides or {}

        parsed_deps = _parse_dependency_entries(
            tdoc.get("depends_on", []),
            default_requirement=default_requirement,
            owner_id=tid,
            errors=errors,
            kind="task",
        )
        for dep in parsed_deps:
            if dep["id"] in req_overrides:
                override = req_overrides[dep["id"]]
                if not isinstance(override, str) or override not in VALID_REQUIREMENTS:
                    errors.append({
                        "code": "invalid_dependency_requirement", "owner": tid, "kind": "task",
                        "message": f"任务 {tid!r} 对 {dep['id']!r} 的覆盖前置级别无效: {override!r}",
                    })
                else:
                    dep["require"] = override
        for extra_id in sorted(set(req_overrides) - {d["id"] for d in parsed_deps}):
            errors.append({
                "code": "illegal_dependency_reference", "owner": tid, "kind": "task",
                "message": f"任务 {tid!r} 的 dependency_requirements 引用了未在 depends_on 中声明的 {extra_id!r}",
            })
        deps_map[tid] = parsed_deps

        try:
            sdoc = storage.read_doc(storage.safe_path(managed, f"{task_rel_dir}/state.json"))
            state_docs[tid] = sdoc
        except ValueError:
            state_docs[tid] = {}

        plan_path = storage.safe_path(managed, f"{task_rel_dir}/plan.yaml")
        if plan_path.is_file():
            try:
                pdoc = storage.read_doc(plan_path)
                nsched = schedule_task_nodes(pdoc, state_docs[tid])
                node_schedules[tid] = nsched
                if not nsched["valid"]:
                    for nerr in nsched["errors"]:
                        errors.append({**nerr, "task": tid})
            except ValueError as exc:
                errors.append({
                    "code": "corrupted_plan", "owner": tid, "kind": "node",
                    "message": f"任务 {tid!r} 的 plan.yaml 损坏: {exc}",
                })

    # 校验缺失任务依赖与非法跨引用
    raw_graph: dict[str, list[str]] = {}
    for tid in sorted(tasks_summary):
        valid_deps: list[str] = []
        for dep in deps_map.get(tid, []):
            if dep["id"] not in tasks_summary:
                errors.append({
                    "code": "missing_dependency",
                    "owner": tid,
                    "kind": "task",
                    "dependency": dep["id"],
                    "message": f"任务 {tid!r} 依赖了当前项目不存在的任务 {dep['id']!r}",
                })
            else:
                valid_deps.append(dep["id"])
        raw_graph[tid] = valid_deps

    # 校验项目级 plan.yaml（若存在）中的里程碑引用
    project_plan_path = storage.safe_path(managed, f"{project_rel}/plan.yaml")
    if project_plan_path.is_file():
        try:
            pplan = storage.read_doc(project_plan_path)
            for ms in pplan.get("milestones", []):
                if isinstance(ms, dict) and isinstance(ms.get("id"), str) and ms["id"] not in tasks_summary:
                    errors.append({
                        "code": "missing_plan_task",
                        "owner": project_id,
                        "kind": "task",
                        "message": f"项目 plan.yaml 引用了未登记任务: {ms['id']!r}",
                    })
        except ValueError as exc:
            errors.append({
                "code": "corrupted_project_plan", "owner": project_id, "kind": "task",
                "message": f"项目 plan.yaml 损坏: {exc}",
            })

    # 环检测与分层拓扑
    order: list[str] = []
    waves: list[list[str]] = []
    dag_valid = not errors
    if dag_valid:
        sorter = TopologicalSorter({tid: raw_graph[tid] for tid in sorted(raw_graph)})
        try:
            sorter.prepare()
            while sorter.is_active():
                wave = sorted(sorter.get_ready())
                waves.append(wave)
                order.extend(wave)
                for item in wave:
                    sorter.done(item)
        except CycleError:
            dag_valid = False
            cycle = _find_cycle(raw_graph)
            errors.append({
                "code": "dependency_cycle",
                "owner": cycle[0] if cycle else None,
                "kind": "task",
                "cycle": cycle,
                "message": f"任务依赖成环: {' -> '.join(cycle)}" if cycle else "任务依赖成环",
            })

    if not dag_valid:
        return {
            "schema_version": 1,
            "project_id": project_id,
            "valid": False,
            "healthy": False,
            "errors": errors,
            "order": [],
            "waves": [],
            "ready": [],
            "blocked": {},
            "running": [],
            "pending_acceptance": [],
            "completed": [],
            "stale_downstream": {},
            "parallel_candidates": [],
            "next_candidates": [],
            "executable_now": [],
            "gate_blocks": ["invalid_dependency_graph"],
            "active_claims": {},
            "fingerprints": fingerprints,
            "node_schedules": node_schedules,
        }

    # 上游版本变更与下游证据有效性检查（沿拓扑序传递传播）
    stale_downstream: dict[str, list[str]] = {}
    for tid in order:
        ts = tasks_summary[tid]
        sdoc = state_docs.get(tid, {})
        recorded_upstreams = sdoc.get("upstream_fingerprints")
        reasons: list[str] = []
        for dep in deps_map[tid]:
            dep_id = dep["id"]
            if dep_id in stale_downstream:
                reasons.append(f"上游任务 {dep_id} 的证据已失效（传递失效）")
            if isinstance(recorded_upstreams, dict) and dep_id in recorded_upstreams:
                if recorded_upstreams[dep_id] != fingerprints[dep_id]:
                    reasons.append(f"上游任务 {dep_id} 版本指纹已变化，下游证据失效")
            elif ts["execution"]["status"] in {"completed", "pending_acceptance"}:
                # 若下游宣称已完成/待验收，但上游已经不再满足前置门禁，下游证据失效。
                ok, reason = _requirement_satisfied(tasks_summary[dep_id], dep["require"])
                if not ok:
                    reasons.append(f"上游任务 {dep_id} 当前不满足 {dep['require']} 条件（{reason}），下游证据需重新验收")
        if reasons:
            stale_downstream[tid] = reasons

    # 读取活跃领取租约（只读，不创建目录）
    active_claims: dict[str, dict] = {}
    for tid in order:
        cfile = _claim_file(repo_path, project_id, tid, ws, create=False)
        claim = _active_claim(cfile, now=now)
        if claim is not None:
            active_claims[tid] = claim

    # 分类 Ready / Blocked / Running / Pending Acceptance / Completed
    ready: list[str] = []
    blocked: dict[str, list[str]] = {}
    running: list[str] = []
    pending_acceptance: list[str] = []
    completed: list[str] = []

    for tid in order:
        ts = tasks_summary[tid]
        st = ts["status"]
        if tid in active_claims or st == "running":
            running.append(tid)
            continue
        if tid in stale_downstream:
            blocked[tid] = list(stale_downstream[tid])
            continue
        if st == "completed":
            completed.append(tid)
            continue
        if st == "pending_acceptance":
            pending_acceptance.append(tid)
            continue
        reasons: list[str] = []
        if not ts["healthy"] or st in {"blocked", "failed", "interrupted", "stale", "corrupted"}:
            reasons.extend(ts["blockers"] or [f"任务当前处于 {st} 状态"])
        for dep in deps_map[tid]:
            ok, reason = _requirement_satisfied(tasks_summary[dep["id"]], dep["require"])
            if not ok and reason:
                reasons.append(f"{dep['id']}: {reason}")
        if reasons:
            blocked[tid] = reasons
        else:
            ready.append(tid)

    # 并行候选与执行门禁（绝不绕过执行授权或真实预算账本限制）
    from ..agents import budget as agent_budget

    parallel_candidates = list(ready)
    gate_blocks: list[str] = []
    if not authorized:
        gate_blocks.append("execution_not_authorized")

    effective_project_budget = budget_status
    if effective_project_budget is None:
        effective_project_budget = agent_budget.check_budget(repo_path, project_id)
    if isinstance(effective_project_budget, dict):
        if effective_project_budget.get("exhausted") or effective_project_budget.get("allowed") is False:
            gate_blocks.append(effective_project_budget.get("reason") or "budget_exhausted")

    # 按任务级预算过滤单个预算耗尽的任务，防止其进入 executable_now
    budget_filtered_candidates: list[str] = []
    task_budget_blocks: dict[str, str] = {}
    for tid in parallel_candidates:
        t_budget = agent_budget.check_budget(repo_path, project_id, tid)
        if t_budget.get("exhausted") or t_budget.get("allowed") is False:
            task_budget_blocks[tid] = t_budget.get("reason") or "task_budget_exhausted"
            blocked.setdefault(tid, []).append(f"预算门禁阻断：{task_budget_blocks[tid]}")
        else:
            budget_filtered_candidates.append(tid)

    next_candidates = (
        budget_filtered_candidates[:max_parallel] if max_parallel is not None else list(budget_filtered_candidates)
    )
    executable_now = [] if gate_blocks else list(next_candidates)

    return {
        "schema_version": 1,
        "project_id": project_id,
        "valid": True,
        "healthy": aggregated["healthy"],
        "errors": [],
        "order": order,
        "waves": waves,
        "ready": ready,
        "blocked": blocked,
        "running": running,
        "pending_acceptance": pending_acceptance,
        "completed": completed,
        "stale_downstream": stale_downstream,
        "parallel_candidates": parallel_candidates,
        "next_candidates": next_candidates,
        "executable_now": executable_now,
        "gate_blocks": gate_blocks,
        "active_claims": active_claims,
        "fingerprints": fingerprints,
        "node_schedules": node_schedules,
    }


def claim_task(repo, project_id: str, task_id: str, *, owner_id: str,
               ttl_seconds: int = 1800, workspace=None,
               authorized: bool = False, budget_status: dict | None = None,
               allow_completed_fresh: bool = False,
               default_requirement: str = DEFAULT_REQUIREMENT,
               now: float | None = None) -> dict:
    """并发安全的任务领取：默认未授权，持锁后实时核验预算账本与调用方预算，支持 --fresh 领取已完成任务。"""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id 必须是非空文本")
    if type(ttl_seconds) is not int or ttl_seconds < 1:
        raise ValueError("ttl_seconds 必须是正整数")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    claims_dir = _claims_root(repo_path, ws, create=True)
    lock_path = storage.safe_path(claims_dir, f".vl-claim-{storage._id(project_id)}.lock")

    from ..agents import budget as agent_budget

    with storage.file_lock_retry(lock_path):
        # 无论是否已有租约，均在锁内强制检查授权、调用方预算与实时预算账本
        if not authorized:
            return {"claimed": False, "duplicate_start": False, "reason": "execution_not_authorized",
                    "gate_blocks": ["execution_not_authorized"]}
        live_budget = agent_budget.check_budget(repo_path, project_id, task_id)
        for cand in (budget_status, live_budget):
            if isinstance(cand, dict) and (cand.get("exhausted") or cand.get("allowed") is False):
                reason = cand.get("reason") or "budget_exhausted"
                return {"claimed": False, "duplicate_start": False, "reason": reason, "gate_blocks": [reason]}

        current = _now_ts() if now is None else now
        cfile = _claim_file(repo_path, project_id, task_id, ws, create=True)
        existing = _active_claim(cfile, now=current)
        if existing is not None:
            if existing.get("owner_id") == owner_id:
                return {
                    "claimed": True,
                    "duplicate_start": True,
                    "reason": "already_claimed_by_same_owner",
                    "claim": existing,
                }
            return {
                "claimed": False,
                "duplicate_start": False,
                "reason": "already_claimed_by_other_agent",
                "holder": existing,
            }

        sched = schedule_project(
            repo_path, project_id, workspace=ws,
            default_requirement=default_requirement,
            authorized=authorized, budget_status=live_budget, now=current,
        )
        if not sched["valid"]:
            return {"claimed": False, "duplicate_start": False, "reason": "invalid_dependency_graph", "errors": sched["errors"]}
        if sched["gate_blocks"]:
            return {"claimed": False, "duplicate_start": False, "reason": sched["gate_blocks"][0], "gate_blocks": sched["gate_blocks"]}
        fresh_allowed = allow_completed_fresh and task_id in sched["completed"]
        if task_id not in sched["executable_now"] and not fresh_allowed:
            return {
                "claimed": False,
                "duplicate_start": False,
                "reason": "task_not_ready",
                "blocked_reasons": sched["blocked"].get(task_id, []),
                "status_bucket": (
                    "completed" if task_id in sched["completed"]
                    else "pending_acceptance" if task_id in sched["pending_acceptance"]
                    else "running" if task_id in sched["running"]
                    else "blocked"
                ),
            }

        raw_deps = storage.read_doc(
            storage.safe_path(storage.managed_project_dir(repo_path, project_id), f"tasks/{task_id}/task.yaml")
        ).get("depends_on", [])
        dep_ids = [
            item if isinstance(item, str) else item.get("task")
            for item in raw_deps
            if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("task"), str))
        ]
        claim = {
            "schema_version": 1,
            "project_id": project_id,
            "task_id": task_id,
            "owner_id": owner_id,
            "claimed_at": _iso(current),
            "claimed_at_epoch": current,
            "expires_at": _iso(current + ttl_seconds),
            "expires_at_epoch": current + ttl_seconds,
            "upstream_fingerprints": {
                dep_id: sched["fingerprints"][dep_id]
                for dep_id in dep_ids
                if dep_id in sched["fingerprints"]
            },
        }
        storage.write_doc(cfile, claim)
        return {"claimed": True, "duplicate_start": False, "reason": "claimed", "claim": claim}


def release_claim(repo, project_id: str, task_id: str, *, owner_id: str,
                  force: bool = False, workspace=None) -> dict:
    """释放任务领取租约，默认仅允许当前持有者释放。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    lock_path = storage.safe_path(_claims_root(repo_path, ws), f".vl-claim-{storage._id(project_id)}.lock")
    with storage.file_lock_retry(lock_path):
        cfile = _claim_file(repo_path, project_id, task_id, ws)
        if not cfile.is_file():
            return {"released": False, "reason": "not_claimed"}
        existing = storage.read_doc(cfile)
        if not force and existing.get("owner_id") != owner_id:
            return {"released": False, "reason": "owned_by_other_agent", "holder": existing}
        cfile.unlink(missing_ok=True)
        return {"released": True, "reason": "released", "previous": existing}


def capture_upstream_fingerprints(repo, project_id: str, task_id: str, *, transitive: bool = True) -> dict[str, str]:
    """获取指定任务的上游版本指纹；默认按传递闭包采集全部祖先，确保 A->B->C 中 A 变更可被 C 感知。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()
    result: dict[str, str] = {}
    visited: set[str] = {task_id}
    queue: list[str] = [task_id]

    while queue:
        cur = queue.pop(0)
        tpath = storage.safe_path(managed, f"{project_rel}/tasks/{cur}/task.yaml")
        if not tpath.is_file():
            continue
        tdoc = storage.read_doc(tpath)
        for item in tdoc.get("depends_on", []):
            dep_id = item if isinstance(item, str) else (item.get("task") if isinstance(item, dict) else None)
            if isinstance(dep_id, str) and dep_id not in visited:
                visited.add(dep_id)
                result[dep_id] = _task_version_fingerprint(managed, f"{project_rel}/tasks/{dep_id}")
                if transitive:
                    queue.append(dep_id)
    return result
