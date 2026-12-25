"""任务输入漂移、节点指纹与证据复用检查。"""

from __future__ import annotations

import hashlib
import json
import uuid
from graphlib import TopologicalSorter
from pathlib import Path

from .storage import read_doc, safe_path, write_doc


def node_fingerprint(state: dict, node: dict) -> str:
    """计算包含冻结输入、节点定义和依赖产物的稳定指纹。"""
    upstream = {dep: state["nodes"][dep].get("artifact_sha256") for dep in node["depends_on"]}
    payload = {"inputs": state["input_hashes"], "project": state["project_sha256"],
               "node": node, "backend": "mock_fixture_v1", "upstream": upstream}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _stale_closure(nodes: list[dict], stale: set[str]) -> set[str]:
    """将失效传播到所有传递依赖节点。"""
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node["id"] not in stale and stale.intersection(node["depends_on"]):
                stale.add(node["id"])
                changed = True
    return stale


def managed_impact(project_dir: Path, changed_task_ids) -> dict:
    """读取托管计划与任务定义，报告受变更影响的下游任务，不写历史状态。"""
    project_dir = Path(project_dir)
    graph = {}
    for found in sorted(safe_path(project_dir, "tasks").glob("*/task.yaml")):
        task_file = safe_path(project_dir, found.relative_to(project_dir).as_posix())
        task = read_doc(task_file)
        dependencies = task.get("depends_on", [])
        if task["id"] != task_file.parent.name or not isinstance(dependencies, list):
            raise ValueError("托管任务 ID 或依赖定义无效")
        graph[task["id"]] = tuple(dependencies)
    plan = safe_path(project_dir, "plan.yaml")
    if plan.is_file():
        for milestone in read_doc(plan).get("milestones", []):
            relative = milestone.get("task")
            if isinstance(relative, str):
                entry = read_doc(safe_path(project_dir, relative))
                if entry["id"] not in graph:
                    raise ValueError("托管计划引用了未登记任务")
    changed = set(changed_task_ids)
    unknown = changed - graph.keys()
    if unknown:
        raise ValueError(f"未知托管任务：{sorted(unknown)}")
    impacted = set(changed)
    for task_id in TopologicalSorter(graph).static_order():
        if task_id in graph and impacted.intersection(graph[task_id]):
            impacted.add(task_id)
    return {"changed_tasks": sorted(changed),
            "impacted_tasks": sorted(impacted - changed),
            "requires_reacceptance": sorted(impacted),
            "historical_state_writes": []}


def impact_managed_plan(project_dir: Path, changed_task: str) -> dict:
    """单任务变更的托管 DAG 影响评估入口。"""
    return managed_impact(project_dir, [changed_task])


def valid_format_proof(root: Path, state: dict) -> bool:
    """验证格式修订证明、原始归档和当前 Prompt 的字节指纹。"""
    try:
        sync = state["sync"]
        proof = sync["format_only_proof"]
        if (proof.get("kind") != "prompt-format-only"
                or proof.get("plan_revision") != state.get("plan_revision")):
            return False
        archive = proof["archive"]
        old = safe_path(root, f"{archive}/previous-prompt.md").read_bytes()
        current = safe_path(root, "prompt.md").read_bytes()
        archived_current = safe_path(root, f"{archive}/current-prompt.md").read_bytes()
        if (engine_sha(old) != proof["previous_sha256"]
                or engine_sha(current) != proof["current_sha256"]
                or archived_current != current):
            return False
        original = safe_path(root, f"{state['plan_archive']}/prompt.md").read_bytes()
        normalize = lambda data: data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
        return (old == original and normalize(old) == normalize(current)
                and engine_sha(normalize(current)) == proof["normalized_sha256"]
                and read_doc(safe_path(root, f"{archive}/proof.json")) == proof)
    except (KeyError, ValueError, OSError):
        return False


def engine_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sync_runtime(task: Path, workspace: Path, project: dict) -> dict:
    """核对真实规划或软件回执；旧交付保持归档，当前状态另行登记。"""
    software_path = safe_path(task, "software/latest.json")
    planning_path = safe_path(task, "planning/latest.json")
    if not software_path.is_file() and not planning_path.is_file():
        return sync_task(task, project)
    from .storage import task_lock

    with task_lock(task):
        reasons = []
        prompt = safe_path(task, "prompt.md").read_bytes()
        if software_path.is_file():
            from ..domains import software

            latest = read_doc(software_path)
            revision = latest["revision"]
            try:
                archive = safe_path(task, latest["archive"])
                checkpoint = safe_path(archive, latest["checkpoint"])
                if engine_sha(checkpoint.read_bytes()) != latest["checkpoint_sha256"]:
                    raise ValueError("Python 检查点回执发生变化")
                software._check_receipts(archive, read_doc(checkpoint))
                frozen = read_doc(safe_path(archive, "inputs.json"))
                if frozen["prompt_sha256"] != engine_sha(prompt):
                    reasons.append("Prompt 已变化")
                if frozen["registration"] != software._registration(task, workspace, project):
                    reasons.append("Python 注册的验收输入已变化")
                if frozen["project"] != project:
                    reasons.append("工程授权范围或基线已变化")
                settings = safe_path(workspace, "config/models.yaml")
                models = read_doc(settings) if settings.exists() else None
                if any(software.resolve_profile(models, role) != profile
                       for role, profile in frozen["profiles"].items()):
                    reasons.append("Agent 模型配置已变化")
            except (KeyError, OSError, ValueError) as error:
                reasons.append(str(error))
        else:
            from ..domains.digital_ic.planning import _archive_doc

            latest = read_doc(planning_path)
            revision = latest["revision"]
            if latest["prompt_sha256"] != engine_sha(prompt):
                reasons.append("Prompt 已变化")
            if latest["scope_sha256"] != engine_sha(json.dumps(project, sort_keys=True).encode()):
                reasons.append("工程授权范围或基线已变化")
            if latest.get("status") == "planned":
                try:
                    for name in ("task.yaml", "plan.yaml", "inventory.yaml"):
                        _archive_doc(task, latest, name)
                    expected = latest["documents"].get("prompt.md")
                    if expected and engine_sha(safe_path(task, f"{latest['archive']}/prompt.md").read_bytes()) != expected:
                        raise ValueError("归档 Prompt 已变化")
                except (KeyError, OSError, ValueError) as error:
                    reasons.append(str(error))
        result = {"schema_version": 1, "status": "stale" if reasons else "current", "revision": revision,
                  "reasons": reasons, "last_runtime_status": latest["status"]}
        destination = safe_path(task, "sync/latest.json")
        destination.parent.mkdir(exist_ok=True)
        write_doc(destination, result)
        return result


def sync_task(task_dir: Path, project: dict) -> dict:
    """核对当前输入及证据，标记 stale 并保留旧 revision 与证据引用。"""
    from . import engine

    root = Path(task_dir)
    with engine.task_lock(root):
        state = engine._load_state(root)
        stale: set[str] = set()
        reasons: dict[str, str] = {}
        format_proof = None
        try:
            _, _, nodes = engine._frozen(root, state, project)
        except (ValueError, FileNotFoundError) as exc:
            # 仅 BOM 与 CRLF/LF 差异可证明为纯格式变更；原始文件和证明均归档。
            try:
                prompt_path = safe_path(root, "prompt.md")
                old_prompt = safe_path(root, f"{state['plan_archive']}/prompt.md").read_bytes()
                new_prompt = prompt_path.read_bytes()
                normalize = lambda data: data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
                only_prompt_hash_changed = all(
                    name == "prompt.md" or engine._sha(safe_path(root, name).read_bytes()) == digest
                    for name, digest in state["input_hashes"].items()
                )
                if (state.get("project_sha256") == engine._project_hash(project)
                        and only_prompt_hash_changed
                        and normalize(old_prompt) == normalize(new_prompt)):
                    archive = f"sync/format-r{state.get('plan_revision', 0):04d}-{uuid.uuid4().hex}"
                    safe_path(root, archive).mkdir(parents=True, exist_ok=False)
                    engine._write_bytes(safe_path(root, f"{archive}/previous-prompt.md"), old_prompt)
                    engine._write_bytes(safe_path(root, f"{archive}/current-prompt.md"), new_prompt)
                    proof = {"schema_version": 1, "kind": "prompt-format-only", "archive": archive,
                             "plan_revision": state.get("plan_revision"),
                             "previous_sha256": engine._sha(old_prompt),
                             "current_sha256": engine._sha(new_prompt),
                             "normalized_sha256": engine._sha(normalize(new_prompt)),
                             "normalization": ["remove_utf8_bom", "crlf_to_lf"]}
                    write_doc(safe_path(root, f"{archive}/proof.json"), proof)
                    format_proof = proof
                    from .plan import validate_plan
                    nodes = validate_plan(read_doc(safe_path(root, "task.yaml")),
                                          read_doc(safe_path(root, "plan.yaml")))
                else:
                    nodes = []
                    stale.update(state["nodes"])
                    for node_id in stale:
                        reasons[node_id] = f"输入或计划已漂移：{exc}"
            except (ValueError, FileNotFoundError, KeyError):
                nodes = []
                stale.update(state["nodes"])
                for node_id in stale:
                    reasons[node_id] = f"输入或计划已漂移：{exc}"
        else:
            for node in nodes:
                record = state["nodes"].get(node["id"], {})
                if record.get("status") != "completed":
                    continue
                try:
                    engine._checked_artifact(root, state, node)
                except (ValueError, FileNotFoundError) as exc:
                    stale.add(node["id"])
                    reasons[node["id"]] = f"完成证据无效：{exc}"
            stale = _stale_closure(nodes, stale)
            for node_id in stale:
                reasons.setdefault(node_id, "依赖节点已失效")

        for node_id in stale:
            record = state["nodes"].get(node_id)
            if record is not None:
                record["status"] = "stale"
                record["stale_reason"] = reasons[node_id]
        state["sync"] = {"stale_nodes": sorted(stale),
                         "checked_revision": state.get("plan_revision", 0)}
        if format_proof:
            state["sync"]["format_only_proof"] = format_proof
        if stale:
            state["status"] = "stale"
        engine._save(root, state)
        status = "stale" if stale else ("draft" if not state.get("plan_revision") else "current")
        return {"status": status, "stale_nodes": sorted(stale),
                "reasons": reasons, "revision": state.get("plan_revision", 0)}


def reusable(root: Path, state: dict, node: dict) -> bool:
    """仅在节点指纹与完整证据、门禁均有效时允许复用。"""
    record = state["nodes"].get(node["id"], {})
    if record.get("status") != "completed":
        return False
    try:
        from . import engine
        engine._checked_artifact(root, state, node)
    except (ValueError, FileNotFoundError, KeyError):
        return False
    return record.get("input_hash") == node_fingerprint(state, node)
