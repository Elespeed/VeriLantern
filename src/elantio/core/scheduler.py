"""确定性任务与执行节点依赖图校验、调度候选发现、上游失效检测与并发防重领取。

本模块复用：
- `state_aggregator`：读取权威四维任务状态与健康诊断
- `incremental`：复用托管 DAG 传递影响评估
- `storage`：`safe_path` 路径防护与 `file_lock_retry` 并发锁
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import git_manager
from . import state_aggregator as agg
from . import storage


VALID_REQUIREMENTS = frozenset({"execution", "acceptance", "integration"})
DEFAULT_REQUIREMENT = "acceptance"
SCOPED_SOURCE_KEYS = (
    "design_files",
    "implementation_files",
    "source_files",
    "interface_files",
    "test_files",
    "shared_dependencies",
    "protected_files",
    "outputs",
    "contracts",
)
_SOURCE_KEYS = SCOPED_SOURCE_KEYS
_ACCEPTANCE_RECEIPTS = ("evidence/collected.json", "evidence/review.json")
_SOURCE_SKIP = frozenset({".git", "__pycache__"})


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


def _declared_paths(doc: dict, keys: tuple[str, ...]) -> set[str]:
    paths: set[str] = set()
    for key in keys:
        value = doc.get(key)
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            paths.update(item for item in value if isinstance(item, str))
    return paths


def _safe_doc(root: Path, rel: str) -> dict:
    try:
        return storage.read_doc(storage.safe_path(root, rel))
    except (OSError, ValueError):
        return {}


def _scoped_source_paths(tdoc: dict, binding: dict, workspace: Path | None) -> set[str]:
    paths = _declared_paths(tdoc, SCOPED_SOURCE_KEYS)
    runtime = binding.get("runtime")
    if workspace is None or not isinstance(runtime, dict):
        return paths
    try:
        marker = storage.safe_path(workspace, ".vl-workspace-id")
        identity = marker.read_text(encoding="utf-8").strip()
        if identity and identity == binding.get("workspace_identity"):
            rp = storage._id(runtime.get("project_id"))
            rt = storage._id(runtime.get("task_id"))
            cfg = _safe_doc(workspace, f"config/python/{rp}/{rt}.json")
            paths.update(_declared_paths(cfg, ("implementation", "tests")))
    except (OSError, ValueError):
        pass
    return paths


def _raw_declared_entries(doc: dict, key: str) -> tuple[list[str], list[str]]:
    """提取声明路径列表，同时保留显式 null、非列表、非字符串或空字符串异常条目，绝不静默丢弃。"""
    if key not in doc:
        return [], []
    val = doc[key]
    if val is None:
        return [], [f"{key}:null"]
    items = [val] if isinstance(val, str) else (val if isinstance(val, list) else None)
    if items is None:
        return [], [f"{key}:non_list({type(val).__name__})"]
    valid: list[str] = []
    invalid: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            invalid.append(f"{key}:{item!r}")
        else:
            valid.append(item.strip())
    return valid, invalid


def resolve_task_scope(repo, project_id: str, task_id: str, *, workspace=None, strict: bool = False) -> dict:
    """解析并校验任务的源码、测试、接口与共享依赖作用域映射（供阶段 B capability-registry 直接复用，避免重复登记）。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")
    tdoc = storage.read_doc(storage.safe_path(task_dir, "task.yaml"))
    binding = _safe_doc(task_dir, "binding.json")

    missing_paths: list[str] = []
    invalid_paths: list[str] = []

    def _normalize_entries(raw_items: list[str]) -> list[str]:
        normalized: list[str] = []
        for item in sorted(set(raw_items)):
            try:
                target = _source_path(repo_path, item)
                norm = target.relative_to(repo_path).as_posix()
            except ValueError:
                invalid_paths.append(item)
                continue
            if not target.exists():
                missing_paths.append(norm)
            else:
                normalized.append(norm)
        return sorted(set(normalized))

    categories: dict[str, list[str]] = {}
    for key in SCOPED_SOURCE_KEYS:
        raw_valid, raw_invalid = _raw_declared_entries(tdoc, key)
        invalid_paths.extend(raw_invalid)
        categories[key] = _normalize_entries(raw_valid)

    runtime_paths: dict[str, list[str]] = {"implementation": [], "tests": []}
    runtime = binding.get("runtime")
    if ws is not None and isinstance(runtime, dict):
        try:
            marker = storage.safe_path(ws, ".vl-workspace-id")
            identity = marker.read_text(encoding="utf-8").strip()
            if identity and identity == binding.get("workspace_identity"):
                rp = storage._id(runtime.get("project_id"))
                rt = storage._id(runtime.get("task_id"))
                cfg = _safe_doc(ws, f"config/python/{rp}/{rt}.json")
                imp_v, imp_i = _raw_declared_entries(cfg, "implementation")
                tst_v, tst_i = _raw_declared_entries(cfg, "tests")
                invalid_paths.extend(imp_i)
                invalid_paths.extend(tst_i)
                runtime_paths["implementation"] = _normalize_entries(imp_v)
                runtime_paths["tests"] = _normalize_entries(tst_v)
        except (OSError, ValueError):
            pass

    missing_paths = sorted(set(missing_paths))
    invalid_paths = sorted(set(invalid_paths))
    if strict and (missing_paths or invalid_paths):
        raise ValueError(
            f"任务 {project_id}/{task_id} 源码作用域包含不存在或非法路径: "
            f"missing={missing_paths}, invalid={invalid_paths}"
        )

    all_paths = sorted({
        *(p for items in categories.values() for p in items),
        *runtime_paths["implementation"],
        *runtime_paths["tests"],
    })
    capability_id = tdoc.get("capability_id") if isinstance(tdoc.get("capability_id"), str) and tdoc.get("capability_id").strip() else None
    raw_cap_ids = tdoc.get("capability_ids")
    cap_ids: list[str] = []
    if capability_id:
        cap_ids.append(capability_id.strip())
    if isinstance(raw_cap_ids, list):
        for cid in raw_cap_ids:
            if isinstance(cid, str) and cid.strip() and cid.strip() not in cap_ids:
                cap_ids.append(cid.strip())
    return {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "capability_id": capability_id,
        "capability_ids": cap_ids,
        "scope_source": "task.yaml+binding.json",
        "categories": categories,
        "runtime_paths": runtime_paths,
        "all_paths": all_paths,
        "missing_paths": missing_paths,
        "invalid_paths": invalid_paths,
    }


def _file_digest(root: Path, rel: str) -> str:
    try:
        path = storage.safe_path(root, rel)
        return _sha_file(path) if path.is_file() else "missing"
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except ValueError:
        return "unsafe"


def _tree_digests(root: Path, directory: Path, *, skip: frozenset[str] = frozenset()) -> dict[str, str]:
    files: dict[str, str] = {}
    for current, dirs, names in os.walk(directory):
        base = Path(current)
        dirs[:] = sorted(name for name in dirs if name.casefold() not in skip)
        for name in dirs[:]:
            rel = (base / name).relative_to(root).as_posix()
            try:
                storage.safe_path(root, rel)
            except ValueError:
                dirs.remove(name)
                files[rel] = "unsafe"
        for name in sorted(names):
            if name.casefold() not in skip:
                rel = (base / name).relative_to(root).as_posix()
                digest = _file_digest(root, rel)
                if digest != "missing":
                    files[rel] = digest
    return dict(sorted(files.items()))


def _source_path(repo_root: Path, rel: str) -> Path:
    path = storage.safe_path(repo_root, rel)
    if path == repo_root.resolve():
        raise ValueError("源文件范围不能包含整个仓库")
    return path


def _source_digest(repo_root: Path, rel: str) -> str | dict[str, str]:
    try:
        path = _source_path(repo_root, rel)
    except NotADirectoryError:
        return "missing"
    except ValueError:
        return "unsafe"
    if path.is_dir():
        return _tree_digests(repo_root, path, skip=_SOURCE_SKIP)
    return _file_digest(repo_root, rel)


def _task_version_fingerprint(managed_root: Path, task_rel_dir: str, *,
                              repo_root: Path | None = None, workspace: Path | None = None) -> str:
    """计算任务定义、作用域源码、项目约束与验收证据的确定性版本指纹。"""
    parts: dict[str, object] = {"task_rel_dir": task_rel_dir}
    tdoc: dict = {}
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
    project_rel = Path(task_rel_dir).parent.parent.as_posix()
    for label, spec_rel in (("spec", f"{task_rel_dir}/spec"), ("project_spec", f"{project_rel}/spec")):
        try:
            spec_dir = storage.safe_path(managed_root, spec_rel)
            if spec_dir.is_dir():
                prefix = f"{spec_dir.relative_to(managed_root.resolve()).as_posix()}/"
                parts[label] = {rel.removeprefix(prefix): digest
                                for rel, digest in _tree_digests(managed_root, spec_dir).items()}
        except ValueError:
            parts[label] = "unsafe"
    project = _safe_doc(managed_root, f"{project_rel}/project.yaml")
    constraints = {key: project[key] for key in ("scope", "constraints") if key in project}
    if constraints:
        parts["project_constraints"] = constraints

    binding_rel = f"{task_rel_dir}/binding.json"
    binding_digest = _file_digest(managed_root, binding_rel)
    if binding_digest != "missing":
        parts["binding.json"] = binding_digest
    if repo_root is None and (managed_root.parent.parent / ".git").exists():
        repo_root = managed_root.parent.parent

    receipt_docs: dict[str, dict] = {}
    for rel in _ACCEPTANCE_RECEIPTS:
        digest = _file_digest(managed_root, f"{task_rel_dir}/{rel}")
        if digest != "missing":
            parts[rel] = digest
            receipt_docs[rel] = _safe_doc(managed_root, f"{task_rel_dir}/{rel}")

    if repo_root is not None:
        paths = _scoped_source_paths(tdoc, _safe_doc(managed_root, binding_rel), workspace)
        # 复用 collected.json 中记录的作用域文件集合，确保未在 task.yaml 重复声明时也能感知源码变更
        col_scoped = receipt_docs.get("evidence/collected.json", {}).get("scoped_source_sha256")
        if isinstance(col_scoped, dict):
            paths.update(k for k in col_scoped if isinstance(k, str) and k.strip())
        if paths:
            parts["scoped_sources"] = {rel: _source_digest(repo_root, rel) for rel in sorted(paths)}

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
            evidence = _declared_paths(state, ("evidence",))
            rev_ev = receipt_docs.get("evidence/review.json", {}).get("evidence_sha256")
            if isinstance(rev_ev, dict):
                evidence.update(k for k in rev_ev if isinstance(k, str) and k.strip())
            if evidence:
                task_dir = storage.safe_path(managed_root, task_rel_dir)
                parts["declared_evidence"] = {rel: _file_digest(task_dir, rel) for rel in sorted(evidence)}
    except ValueError:
        parts["state_version"] = "corrupted"
    return _sha_json(parts)


def detect_task_source_drift(repo_path: Path, managed_root: Path, task_rel_dir: str, *,
                             workspace: Path | None = None) -> list[str]:
    """核对已完成任务的当前源码与验收时记录的 Git 提交或哈希（优先 Git 语义对比以兼容 Windows CRLF）。"""
    state = _safe_doc(managed_root, f"{task_rel_dir}/state.json")
    if state.get("status") != "completed":
        return []
    tdoc = _safe_doc(managed_root, f"{task_rel_dir}/task.yaml")
    binding = _safe_doc(managed_root, f"{task_rel_dir}/binding.json")
    paths = _scoped_source_paths(tdoc, binding, workspace)
    reasons: dict[str, str] = {}
    git_verified_paths: set[str] = set()
    checked_commit = False

    # 第一阶段：优先通过 Git 语义对比核查已验收提交，原生兼容 LF/CRLF 转换并识别文件模式变更
    receipt_docs: list[tuple[str, dict]] = [
        (rel, _safe_doc(managed_root, f"{task_rel_dir}/{rel}"))
        for rel in _ACCEPTANCE_RECEIPTS
    ]
    for _rel, receipt in receipt_docs:
        git = receipt.get("git")
        if checked_commit or not isinstance(git, dict):
            continue
        commit = git.get("candidate_commit") or git.get("head_commit")
        if not ((git.get("clean") is True or git.get("source_clean") is True) and isinstance(commit, str)):
            continue
        effective_paths = set(paths)
        hashes = receipt.get("scoped_source_sha256")
        if not isinstance(hashes, dict):
            hashes = git.get("scoped_source_sha256")
        if isinstance(hashes, dict):
            effective_paths.update(k for k in hashes if isinstance(k, str) and k.strip())
        # 若 task.yaml 未显式列出源码路径，但 state 记录了 base_commit 且与验收 commit 不同，自动推导该任务自身改动范围
        base_c = state.get("base_commit")
        if not effective_paths and isinstance(base_c, str) and base_c and base_c != commit:
            try:
                raw = git_manager._git_bytes(
                    repo_path, "--no-replace-objects", "diff", "--no-renames", "--name-only", "-z", base_c, commit,
                )
                for entry in raw.split(b"\0"):
                    if entry:
                        name = os.fsdecode(entry).replace("\\", "/")
                        if not name.startswith(".elantio/"):
                            effective_paths.add(name)
            except ValueError:
                pass
        if effective_paths:
            changes = _git_source_drift(repo_path, effective_paths, commit)
            if changes is not None:
                checked_commit = True
                for name, reason in changes.items():
                    reasons.setdefault(name, reason)
                # 记录经 Git 验证与已验收提交一致的跟踪路径，排除 assume-unchanged / skip-worktree 隐藏标记文件
                try:
                    base = git_manager._git_bytes(
                        repo_path, "--no-replace-objects", "rev-parse", "--verify", f"{commit}^{{commit}}",
                    ).decode().strip()
                    hidden_flags: set[str] = set()
                    flags_raw = git_manager._git_bytes(
                        repo_path, "--no-replace-objects", "ls-files", "-v", "-z", "--", *sorted(effective_paths),
                    )
                    for entry in flags_raw.split(b"\0"):
                        if len(entry) >= 3 and entry[1:2] == b" ":
                            flag = chr(entry[0])
                            if flag in {"h", "s", "S"}:
                                fname = os.fsdecode(entry[2:]).replace("\\", "/")
                                hidden_flags.add(fname)
                                reasons.setdefault(
                                    fname,
                                    f"验收后源码存在隐藏索引标记（assume-unchanged/skip-worktree）：{fname}（提交 {base}）",
                                )
                    tracked_raw = git_manager._git_bytes(
                        repo_path, "--no-replace-objects", "ls-tree", "-r", "--name-only", "-z", base,
                        "--", *sorted(effective_paths),
                    )
                    for entry in tracked_raw.split(b"\0"):
                        if entry:
                            tname = os.fsdecode(entry).replace("\\", "/")
                            if tname not in changes and tname not in hidden_flags:
                                git_verified_paths.add(tname)
                except ValueError:
                    pass

    # 第二阶段：对未能通过 Git 跟踪对比核验的路径，回退至 scoped_source_sha256 精确哈希检查
    for rel, receipt in receipt_docs:
        git = receipt.get("git")
        hashes = receipt.get("scoped_source_sha256")
        if not isinstance(hashes, dict) and isinstance(git, dict):
            hashes = git.get("scoped_source_sha256")
        if isinstance(hashes, dict):
            for name, expected in sorted(hashes.items()):
                if name in git_verified_paths:
                    continue
                actual = _file_digest(repo_path, name)
                if actual != expected:
                    detail = {"missing": "已删除", "unsafe": "路径不安全"}.get(actual, "内容已变更")
                    reasons.setdefault(name, f"验收后源码{detail}：{name}（{rel}）")
    return [reasons[name] for name in sorted(reasons)]


def _git_source_drift(repo: Path, paths: set[str], commit: str) -> dict[str, str] | None:
    if not re.fullmatch(r"(?:[0-9a-fA-F]{4,40}|[0-9a-fA-F]{64})", commit):
        return None
    scopes: set[str] = set()
    reasons: dict[str, str] = {}
    for rel in sorted(paths):
        try:
            target = _source_path(repo, rel)
            name = target.relative_to(repo.resolve()).as_posix()
        except NotADirectoryError:
            reasons[rel] = f"验收后源码已删除：{rel}（提交 {commit}）"
            continue
        except ValueError:
            reasons[rel] = f"验收后源码路径不安全：{rel}（提交 {commit}）"
            continue
        scopes.add(name)
    if not scopes:
        return reasons
    try:
        base = git_manager._git_bytes(
            repo, "--no-replace-objects", "rev-parse", "--verify", f"{commit}^{{commit}}",
        ).decode().strip()
        # 使用 git diff 直接对比工作树与已验收提交，原生兼容 Windows CRLF 转换并识别文件模式变化
        raw_diff = git_manager._git_bytes(
            repo, "--no-replace-objects", "diff", "--name-status", "-z", base, "--", *sorted(scopes),
        )
        tokens = raw_diff.split(b"\0")
        idx = 0
        while idx < len(tokens):
            status_b = tokens[idx]
            idx += 1
            if not status_b:
                continue
            status = os.fsdecode(status_b)
            if idx >= len(tokens):
                break
            path_name = os.fsdecode(tokens[idx]).replace("\\", "/")
            idx += 1
            if status.startswith(("R", "C")) and idx < len(tokens):
                new_name = os.fsdecode(tokens[idx]).replace("\\", "/")
                idx += 1
                path_name = new_name or path_name
            if status.startswith("D"):
                detail = "已删除"
            elif status.startswith("A"):
                detail = "已新增"
            else:
                detail = "内容已变更"
            reasons[path_name] = f"验收后源码{detail}：{path_name}（提交 {base}）"

        # 补充检测作用域目录内未跟踪的新增文件
        raw_untracked = git_manager._git_bytes(
            repo, "--no-replace-objects", "ls-files", "--others", "--exclude-standard", "-z", "--", *sorted(scopes),
        )
        for entry in raw_untracked.split(b"\0"):
            if not entry:
                continue
            name = os.fsdecode(entry).replace("\\", "/")
            if any(part.casefold() in _SOURCE_SKIP for part in Path(name).parts):
                continue
            reasons.setdefault(name, f"验收后源码已新增：{name}（提交 {base}）")
        return reasons
    except ValueError:
        return None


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
    """托管任务租约固定存放于仓库 `.elantio/local/claims`，不受 workspace 参数分裂。"""
    del workspace
    root = storage.safe_path(repo, ".elantio/local/claims")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _claim_file(repo: Path, project_id: str, task_id: str, workspace: Path | None = None, *, create: bool = True) -> Path:
    del workspace
    target = storage.safe_path(repo, f".elantio/local/claims/{storage._id(project_id)}/{storage._id(task_id)}.json")
    if create:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _read_claim(claim_path: Path) -> dict | None:
    doc = _safe_doc(claim_path.parent, claim_path.name) if claim_path.is_file() else {}
    expires = doc.get("expires_at_epoch")
    if (not isinstance(doc.get("owner_id"), str) or not doc["owner_id"].strip()
            or type(expires) not in (int, float)
            or type(doc.get("lease_epoch", 0)) is not int
            or type(doc.get("renew_count", 0)) is not int):
        return None
    return doc


def _claim_is_active(doc: dict | None, current: float) -> bool:
    return doc is not None and doc.get("released") is not True and doc["expires_at_epoch"] > current


def _active_claim(claim_path: Path, *, now: float | None = None) -> dict | None:
    doc = _read_claim(claim_path)
    current = _now_ts() if now is None else now
    return doc if _claim_is_active(doc, current) else None


def is_claim_expired(claim_path: Path, *, now: float | None = None) -> bool:
    doc = _read_claim(claim_path)
    current = _now_ts() if now is None else now
    return doc is not None and doc.get("released") is not True and doc["expires_at_epoch"] <= current


def schedule_project(repo, project_id: str, *, workspace=None,
                     default_requirement: str = DEFAULT_REQUIREMENT,
                     max_parallel: int | None = None,
                     authorized: bool | None = None,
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
        fingerprints[tid] = _task_version_fingerprint(managed, task_rel_dir, repo_root=repo_path, workspace=ws)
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
            "source_drifted": {},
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
    source_drifted: dict[str, list[str]] = {}
    for tid in order:
        ts = tasks_summary[tid]
        sdoc = state_docs.get(tid, {})
        recorded_upstreams = sdoc.get("upstream_fingerprints")
        drift = detect_task_source_drift(repo_path, managed, f"{project_rel}/tasks/{tid}", workspace=ws)
        if drift:
            source_drifted[tid] = drift
        reasons = list(drift)
        if isinstance(recorded_upstreams, dict):
            for dep_id, recorded in sorted(recorded_upstreams.items()):
                if dep_id in fingerprints and recorded != fingerprints[dep_id]:
                    reasons.append(f"上游任务 {dep_id} 版本指纹已变化，下游证据失效")
        for dep in deps_map[tid]:
            dep_id = dep["id"]
            if dep_id in stale_downstream:
                reasons.append(f"上游任务 {dep_id} 的证据已失效（传递失效）")
            has_record = isinstance(recorded_upstreams, dict) and dep_id in recorded_upstreams
            if not has_record and ts["execution"]["status"] in {"completed", "pending_acceptance"}:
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
        if tid in stale_downstream:
            blocked[tid] = list(stale_downstream[tid])
            continue
        if tid in active_claims or st == "running":
            running.append(tid)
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

    # 并行候选与执行门禁（绝不绕过执行授权或真实预算账本限制；未显式传入时按仓库级受信任策略核验）
    from ..agents import budget as agent_budget
    from . import policy as vl_policy

    parallel_candidates = list(ready)
    gate_blocks: list[str] = []
    exec_allowed, exec_reason = vl_policy.is_action_authorized(
        repo_path, "execution", explicit_override=authorized,
    )
    if not exec_allowed:
        gate_blocks.append(exec_reason if exec_reason != "explicitly_denied" else "execution_not_authorized")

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
        "source_drifted": source_drifted,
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
               authorized: bool | None = None, budget_status: dict | None = None,
               allow_completed_fresh: bool = False,
               default_requirement: str = DEFAULT_REQUIREMENT,
               now: float | None = None) -> dict:
    """并发安全的任务领取：默认按仓库级受信任策略核验（无授权则阻断），持锁后实时核验预算账本与调用方预算，支持 --fresh 领取已完成任务。"""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id 必须是非空文本")
    if type(ttl_seconds) is not int or ttl_seconds < 1:
        raise ValueError("ttl_seconds 必须是正整数")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    from ..agents import budget as agent_budget
    from . import installer, policy as vl_policy

    with (installer._lock(installer.migration_lock_path(repo_path)),
          _task_claim_lock(repo_path, project_id, ws)):
        # 无论是否已有租约，均在锁内强制检查授权、调用方预算与实时预算账本
        exec_allowed, exec_reason = vl_policy.is_action_authorized(
            repo_path, "execution", explicit_override=authorized,
        )
        if not exec_allowed:
            block_code = exec_reason if exec_reason != "explicitly_denied" else "execution_not_authorized"
            return {"claimed": False, "duplicate_start": False, "reason": block_code,
                    "gate_blocks": [block_code]}
        live_budget = agent_budget.check_budget(repo_path, project_id, task_id)
        for cand in (budget_status, live_budget):
            if isinstance(cand, dict) and (cand.get("exhausted") or cand.get("allowed") is False):
                reason = cand.get("reason") or "budget_exhausted"
                return {"claimed": False, "duplicate_start": False, "reason": reason, "gate_blocks": [reason]}

        current = _now_ts() if now is None else now
        cfile = _claim_file(repo_path, project_id, task_id, ws, create=True)
        existing = _read_claim(cfile)
        if _claim_is_active(existing, current):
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

        upstreams = capture_upstream_fingerprints(repo_path, project_id, task_id, transitive=True, workspace=ws)
        current = _now_ts() if now is None else now
        claim = {
            "schema_version": 1,
            "project_id": project_id,
            "task_id": task_id,
            "owner_id": owner_id,
            "claimed_at": _iso(current),
            "claimed_at_epoch": current,
            "expires_at": _iso(current + ttl_seconds),
            "expires_at_epoch": current + ttl_seconds,
            "lease_epoch": int((existing or {}).get("lease_epoch", 0)) + 1,
            "lease_token": uuid.uuid4().hex,
            "released": False,
            "renew_count": 0,
            "upstream_fingerprints": upstreams,
        }
        storage.write_doc(cfile, claim)
        return {"claimed": True, "duplicate_start": False, "reason": "claimed", "claim": claim}


@contextmanager
def _task_claim_lock(repo_path: Path, project_id: str, workspace: Path | None):
    from . import paths

    paths.require_writable(repo_path)
    with storage.file_lock_retry(_claim_lock_path(repo_path, project_id, workspace)):
        yield


def _claim_lock_path(repo_path: Path, project_id: str, workspace: Path | None = None, *, create: bool = True) -> Path:
    claims_dir = _claims_root(repo_path, workspace, create=create)
    return storage.safe_path(claims_dir, f".vl-claim-{storage._id(project_id)}.lock")


def _issue_recovery_claim_locked(repo_path: Path, project_id: str, task_id: str, *,
                                 owner_id: str, ttl_seconds: int = 1800,
                                 workspace: Path | None = None, now: float | None = None) -> dict:
    """在已持有任务锁与项目租约锁的前提下，为恢复接管者颁发单调递增代次的新租约。"""
    from . import installer, paths

    # 调用方已持有项目租约锁，立即尝试迁移锁，避免反向锁序等待。
    with storage.file_lock_retry(installer.migration_lock_path(repo_path), timeout=0):
        paths.require_writable(repo_path)
        current = _now_ts() if now is None else now
        cfile = _claim_file(repo_path, project_id, task_id, workspace, create=True)
        existing = _read_claim(cfile)
        upstreams = capture_upstream_fingerprints(repo_path, project_id, task_id, transitive=True, workspace=workspace)
        claim = {
            "schema_version": 1,
            "project_id": project_id,
            "task_id": task_id,
            "owner_id": owner_id,
            "claimed_at": _iso(current),
            "claimed_at_epoch": current,
            "expires_at": _iso(current + ttl_seconds),
            "expires_at_epoch": current + ttl_seconds,
            "lease_epoch": int((existing or {}).get("lease_epoch", 0)) + 1,
            "lease_token": uuid.uuid4().hex,
            "released": False,
            "renew_count": 0,
            "upstream_fingerprints": upstreams,
        }
        storage.write_doc(cfile, claim)
        return claim


def release_claim(repo, project_id: str, task_id: str, *, owner_id: str,
                  lease_token: str | None = None, force: bool = False, workspace=None,
                  now: float | None = None) -> dict:
    """释放任务领取租约，默认要求匹配当前持有者与租约令牌，防止同 owner 旧进程误释放新租约。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    lock_path = _claim_lock_path(repo_path, project_id, ws, create=True)
    with storage.file_lock_retry(lock_path):
        cfile = _claim_file(repo_path, project_id, task_id, ws)
        existing = _read_claim(cfile)
        if existing is None or existing.get("released") is True:
            return {"released": False, "reason": "not_claimed"}
        if not force and existing.get("owner_id") != owner_id:
            return {"released": False, "reason": "owned_by_other_agent", "holder": existing}
        stored_token = existing.get("lease_token")
        if not force and isinstance(stored_token, str) and stored_token and lease_token != stored_token:
            return {"released": False, "reason": "lease_token_mismatch", "holder": existing}
        current = _now_ts() if now is None else now
        storage.write_doc(cfile, {**existing, "released": True, "released_at": _iso(current), "expires_at_epoch": 0})
        return {"released": True, "reason": "released", "previous": existing}


def renew_claim(repo, project_id: str, task_id: str, *, owner_id: str,
                lease_token: str | None = None, ttl_seconds: int = 1800, workspace=None,
                authorized: bool = True, now: float | None = None) -> dict:
    """在持锁、核验租约令牌且预算未硬耗尽时续租（不将在途预留计数误判为续租失败）。"""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id 必须是非空文本")
    if type(ttl_seconds) is not int or ttl_seconds < 1:
        raise ValueError("ttl_seconds 必须是正整数")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    from ..agents import budget as agent_budget
    from . import installer

    with (installer._lock(installer.migration_lock_path(repo_path)),
          _task_claim_lock(repo_path, project_id, workspace)):
        if not authorized:
            return {"renewed": False, "reason": "execution_not_authorized"}
        # 续租属于当前已获准任务的保活心跳，不应被自身在途预留配额误拦截；但硬耗尽或 safe_stopped 仍阻断
        budget = agent_budget.check_budget(repo_path, project_id, task_id, include_reservations=False)
        if budget.get("exhausted") or budget.get("allowed") is False:
            return {"renewed": False, "reason": budget.get("reason") or "budget_exhausted"}
        cfile = _claim_file(repo_path, project_id, task_id, workspace, create=False)
        doc = _read_claim(cfile)
        if doc is None or doc.get("released") is True:
            return {"renewed": False, "reason": "not_claimed"}
        if doc["owner_id"] != owner_id:
            return {"renewed": False, "reason": "owned_by_other_agent", "holder": doc}
        stored_token = doc.get("lease_token")
        if isinstance(stored_token, str) and stored_token and lease_token != stored_token:
            return {"renewed": False, "reason": "lease_token_mismatch", "holder": doc}
        current = _now_ts() if now is None else now
        if not _claim_is_active(doc, current):
            return {"renewed": False, "reason": "lease_expired", "claim": doc}
        expires = current + ttl_seconds
        doc.update(expires_at_epoch=expires, expires_at=_iso(expires), renewed_at=_iso(current),
                   renew_count=doc.get("renew_count", 0) + 1)
        storage.write_doc(cfile, doc)
        return {"renewed": True, "reason": "renewed", "claim": doc}


def _evaluate_claim_fence(doc: dict | None, *, actor: str,
                          lease_token: str | None = None, lease_epoch: int | None = None,
                          require_active_if_claimed: bool = True, now: float | None = None) -> dict:
    """在已持锁状态下评估租约 fencing 资格，拒绝无令牌绕过、过期、已释放或被取代的写入者。"""
    current = _now_ts() if now is None else now
    active = doc if _claim_is_active(doc, current) else None
    released = doc is not None and doc.get("released") is True
    expired = doc is not None and not released and active is None
    superseded = "任务租约已过期、释放或被新租约取代，禁止旧写入"
    code, reason = None, None
    if active is not None and active["owner_id"] != actor:
        code = "owned_by_other_agent"
        reason = f"任务已被其他 Agent ({active['owner_id']}) 持有活跃租约"
    elif lease_token is not None:
        if doc is None:
            code, reason = "not_claimed", "任务没有可核验的租约"
        elif (doc["owner_id"] != actor or doc.get("lease_token") != lease_token
              or (lease_epoch is not None and doc.get("lease_epoch") != lease_epoch)):
            code, reason = "lease_superseded", superseded
        elif released:
            code, reason = "lease_released", "任务租约已释放，禁止继续写入"
        elif expired:
            code, reason = "lease_expired", f"Agent ({actor}) 的任务租约已过期，禁止继续写入"
    elif require_active_if_claimed and doc is not None:
        stored_token = doc.get("lease_token")
        if lease_epoch is not None and (
            active is None or doc.get("lease_epoch") != lease_epoch or doc["owner_id"] != actor
        ):
            code, reason = "lease_superseded", superseded
        elif active is not None and isinstance(stored_token, str) and stored_token:
            code = "lease_token_required"
            reason = "任务当前处于令牌化租约保护下，必须提供匹配的 lease_token 才允许写入"
        elif expired and doc["owner_id"] == actor:
            code, reason = "lease_expired", f"Agent ({actor}) 的任务租约已过期，禁止继续写入"
    return {"allowed": code is None, "reason": reason, "code": code,
            "claim": active if code is None else doc}


def verify_claim_fence(repo, project_id: str, task_id: str, *, actor: str,
                       lease_token: str | None = None, lease_epoch: int | None = None,
                       require_active_if_claimed: bool = True, workspace=None,
                       now: float | None = None, _already_locked: bool = False) -> dict:
    """检查写入者身份、令牌及租约代次，拒绝无令牌绕过、过期、已释放或被取代的写入者。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    claims_dir = _claims_root(repo_path, workspace, create=False)
    cfile = _claim_file(repo_path, project_id, task_id, workspace, create=False)
    claims_exist = claims_dir.is_dir()
    lock = nullcontext()
    if claims_exist and not _already_locked:
        lock = storage.file_lock_retry(_claim_lock_path(repo_path, project_id, workspace, create=False))
    with lock:
        doc = _read_claim(cfile) if claims_exist else None
        return _evaluate_claim_fence(
            doc, actor=actor, lease_token=lease_token, lease_epoch=lease_epoch,
            require_active_if_claimed=require_active_if_claimed, now=now,
        )


class LeaseHeartbeat:
    """在执行期间定期续租，并暴露首次续租失败。"""

    def __init__(self, repo, project_id: str, task_id: str, *, owner_id: str, lease_token: str,
                 ttl_seconds: int = 1800, interval_seconds: float | None = None, workspace=None,
                 authorized: bool = True):
        self.repo = repo
        self.project_id = project_id
        self.task_id = task_id
        self.owner_id = owner_id
        self.lease_token = lease_token
        self.ttl_seconds = ttl_seconds
        self.workspace = workspace
        self.authorized = authorized
        self.interval_seconds = (
            max(0.05, min(ttl_seconds / 3.0, 60.0)) if interval_seconds is None else interval_seconds
        )
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds 必须大于零")
        self.renewals = 0
        self.lost_lease = False
        self.last_error: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            try:
                result = renew_claim(
                    self.repo, self.project_id, self.task_id, owner_id=self.owner_id,
                    lease_token=self.lease_token, ttl_seconds=self.ttl_seconds,
                    workspace=self.workspace, authorized=self.authorized,
                )
                if result["renewed"]:
                    self.renewals += 1
                    continue
                self.last_error = result["reason"]
            except Exception as exc:
                self.last_error = str(exc)
            self.lost_lease = True
            return

    def __enter__(self) -> LeaseHeartbeat:
        if self._thread is not None:
            raise RuntimeError("租约心跳已启动")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()

    def __exit__(self, *_exc) -> None:
        self.stop()


def capture_upstream_fingerprints(repo, project_id: str, task_id: str, *, transitive: bool = True,
                                  workspace=None) -> dict[str, str]:
    """获取指定任务的上游版本指纹；默认按传递闭包采集全部祖先，确保 A->B->C 中 A 变更可被 C 感知。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    ws = Path(workspace).expanduser().resolve() if workspace else None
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
                result[dep_id] = _task_version_fingerprint(
                    managed, f"{project_rel}/tasks/{dep_id}", repo_root=repo_path, workspace=ws,
                )
                if transitive:
                    queue.append(dep_id)
    return result
