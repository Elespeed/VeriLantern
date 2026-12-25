"""P1 调度器：在管理目录运行声明为 mock 的规划和审核流程。"""

import hashlib
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..agents import fake
from .incremental import node_fingerprint, reusable, valid_format_proof
from .plan import bootstrap, validate_plan
from .storage import read_doc, repo_lock, safe_path, task_lock, write_doc


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _save(root, state):
    state["revision"] += 1
    write_doc(safe_path(root, "state.json"), state)


def _project_hash(project):
    return _sha(json.dumps(project, sort_keys=True, separators=(",", ":")).encode())


def _load_state(root):
    state = read_doc(safe_path(root, "state.json"))
    if (type(state.get("schema_version")) is not int or state["schema_version"] != 1
            or state.get("task_id") != root.name or type(state.get("revision")) is not int
            or not isinstance(state.get("nodes"), dict)):
        raise ValueError("任务状态的版本、标识或结构无效")
    return state


def _frozen(root, state, project):
    # 对活跃文件和历史快照同时校验，不能用新 Prompt 静默替换旧目标。
    archive = state["plan_archive"]
    if state.get("project_sha256") != _project_hash(project):
        raise ValueError("工程注册信息已变化，请显式运行 plan --replan")
    for name, digest in state["input_hashes"].items():
        for rel in (name, f"{archive}/{name}"):
            if _sha(safe_path(root, rel).read_bytes()) != digest:
                if name == "prompt.md" and rel == name and valid_format_proof(root, state):
                    continue
                raise ValueError(f"冻结输入已变化：{rel}；请显式运行 plan --replan")
    spec = read_doc(safe_path(root, "task.yaml"))
    plan = read_doc(safe_path(root, "plan.yaml"))
    nodes = validate_plan(spec, plan)
    return spec, plan, nodes


def _plan(root, project, state, replan):
    if safe_path(root, "delivery/latest.json").exists():
        raise ValueError("已有工程交付记录，请为模拟流程使用独立任务")
    if state.get("plan_revision") and not replan:
        return _frozen(root, state, project)[1]
    rev = state.get("plan_revision", 0) + 1
    prompt = safe_path(root, "prompt.md").read_bytes()
    spec, plan = bootstrap(project, root.name, prompt.decode("utf-8"), rev)
    nodes = validate_plan(spec, plan)
    # 崩溃后可能留下尚未激活的快照，唯一目录保证再次规划仍保留原始记录。
    archive = f"plans/r{rev:04d}-{uuid.uuid4().hex}"
    safe_path(root, archive).mkdir(parents=True, exist_ok=False)
    write_doc(safe_path(root, f"{archive}/previous-state.json"), state)
    _write_bytes(safe_path(root, f"{archive}/prompt.md"), prompt)
    hashes = {"prompt.md": _sha(prompt)}
    for name, data in (("task.yaml", spec), ("plan.yaml", plan)):
        snapshot = safe_path(root, f"{archive}/{name}")
        write_doc(snapshot, data)
        content = snapshot.read_bytes()
        hashes[name] = _sha(content)
        _write_bytes(safe_path(root, name), content)
    state.update(
        status="planned", plan_revision=rev, plan_archive=archive, input_hashes=hashes,
        project_sha256=_project_hash(project),
        nodes={n["id"]: {"status": "pending", "attempt": 0} for n in nodes},
        budget_used={"agent_calls": 0}, result_ref=None,
        planning_reason="explicit_replan" if replan else "initial_plan",
    )
    _save(root, state)
    # 已完成的交付在 history 内保留，顶层文件只对应当前 revision。
    for rel in ("result.json", "reports/final.md"):
        safe_path(root, rel).unlink(missing_ok=True)
    return plan


def plan_task(task_dir: Path, project: dict, *, replan=False) -> dict:
    with task_lock(task_dir):
        state = _load_state(task_dir)
        return _plan(task_dir, project, state, replan)


def _fingerprint(state, node):
    return node_fingerprint(state, node)


def _checked_artifact(root, state, node):
    record = state["nodes"][node["id"]]
    if record["status"] != "completed":
        raise ValueError(f"未完成依赖节点 {node['id']}")
    manifest_path = safe_path(root, record["evidence"])
    if _sha(manifest_path.read_bytes()) != record["evidence_sha256"]:
        raise ValueError(f"节点证据清单哈希不匹配：{node['id']}")
    manifest = read_doc(manifest_path)
    input_hash = _fingerprint(state, node)
    if manifest["input_hash"] != input_hash or record["input_hash"] != input_hash:
        raise ValueError(f"节点输入哈希不匹配：{node['id']}")
    for rel, digest in manifest["files"].items():
        if _sha(safe_path(root, rel).read_bytes()) != digest:
            raise ValueError(f"证据文件哈希不匹配：{rel}")
    if manifest["gates"] != {gate: "mock_pass" for gate in node["gates"]}:
        raise ValueError(f"节点门禁不完整：{node['id']}")


class _BudgetExceeded(ValueError):
    pass


def _run_node(root, state, spec, node, prompt, deadline):
    node_id = node["id"]
    record = state["nodes"][node_id]
    aid = uuid.uuid4().hex
    dirname = f"attempts/{node_id}/{aid}"
    record.update(status="running", attempt=record["attempt"] + 1, attempt_id=aid,
                  started_at=_now(), input_hash=_fingerprint(state, node))
    _save(root, state)
    if state["budget_used"]["agent_calls"] >= spec["budget"]["max_agent_calls"]:
        raise _BudgetExceeded("max_agent_calls")
    if time.monotonic() >= deadline:
        raise _BudgetExceeded("max_wall_seconds")
    safe_path(root, dirname).mkdir(parents=True, exist_ok=False)
    state["budget_used"]["agent_calls"] += 1
    _save(root, state)
    candidate = fake.submit(node, aid, prompt)
    candidate_ref = f"{dirname}/submission.json"
    write_doc(safe_path(root, candidate_ref), candidate)
    record.update(status="submitted", submission=candidate_ref)
    _save(root, state)
    fake.validate_result(candidate, node, aid)
    record["status"] = "checking"
    _save(root, state)
    artifact_ref = f"{dirname}/artifact.json"
    artifact = safe_path(root, artifact_ref)
    content = candidate["artifact_text"].encode("utf-8")
    _write_bytes(artifact, content)
    submitted = read_doc(artifact)
    if (submitted.get("schema_version") != 1 or submitted.get("source") != "mock"
            or submitted.get("handler") != node["handler"]
            or submitted.get("prompt_sha256") != _sha(prompt.encode("utf-8"))):
        raise ValueError("产物协议或输入指纹不符")
    if node["handler"] == "fixture.intake" and submitted.get("input_bytes") != len(prompt.encode("utf-8")):
        raise ValueError("接收产物的字节数不符")
    if node["handler"] == "fixture.review" and not submitted.get("limitation"):
        raise ValueError("审核产物缺少适用范围")
    if time.monotonic() >= deadline:
        raise _BudgetExceeded("max_wall_seconds")
    evidence_ref = f"evidence/{aid}/manifest.json"
    evidence = safe_path(root, evidence_ref)
    files = {candidate_ref: _sha(safe_path(root, candidate_ref).read_bytes()),
             artifact_ref: _sha(content)}
    gates = {gate: "mock_pass" for gate in node["gates"]}
    manifest = {
        "schema_version": 1, "source": "mock", "run_id": aid, "task_id": root.name,
        "attempt_id": aid, "node_id": node_id, "plan_revision": state["plan_revision"],
        "role": node["role"], "input_hash": record["input_hash"], "files": files,
        "gates": gates, "backend": "fake", "model": None, "source_commit": None,
        "started_at": record["started_at"], "ended_at": _now(),
    }
    evidence.parent.mkdir(parents=True, exist_ok=False)
    write_doc(evidence, manifest)
    record.update(status="completed", ended_at=manifest["ended_at"], artifact=artifact_ref,
                  artifact_sha256=files[artifact_ref], evidence=evidence_ref,
                  evidence_sha256=_sha(evidence.read_bytes()), gates=gates)
    _save(root, state)


def _deliver(root, state, status, reason):
    run_id = uuid.uuid4().hex
    history = f"history/{run_id}"
    safe_path(root, history).mkdir(parents=True, exist_ok=False)
    result = {
        "schema_version": 1, "task_id": root.name, "status": status,
        "plan_revision": state.get("plan_revision", 0), "source": "mock", "backend": "fake",
        "integration_status": "not_ready", "acceptance": {"verdict": "unknown", "gate_ids": []},
        "git": {"verified_commit": None, "verified_tree": None, "merged_commit": None},
        "run_id": run_id, "evidence_refs": [n["evidence"] for n in state["nodes"].values()
                                             if n.get("evidence")],
        "report": "reports/final.md", "archived_report": f"{history}/final.md",
        "reason": reason, "limitations": ["仅执行模拟后端，工程验收尚未执行。"],
    }
    lines = [f"# {root.name} 任务报告", "", f"流程状态：{status}", "",
             "来源：mock / FakeBackend。工程验收状态：unknown。", "",
             f"计划版本：{result['plan_revision']}。{reason}", "", "## 节点与证据", ""]
    for name, record in state["nodes"].items():
        lines.append(f"- {name} — {record['status']}，证据：{record.get('evidence', '无')}")
    report = ("\n".join(lines) + "\n").encode()
    _write_bytes(safe_path(root, result["archived_report"]), report)
    ref = f"{history}/result.json"
    write_doc(safe_path(root, ref), result)
    state.update(status=status, reason=reason, result_ref=ref,
                 result_sha256=_sha(safe_path(root, ref).read_bytes()), report_sha256=_sha(report))
    _save(root, state)
    _write_bytes(safe_path(root, result["report"]), report)
    write_doc(safe_path(root, "result.json"), result)
    return result


def _previous(root, state):
    ref = safe_path(root, state["result_ref"])
    if _sha(ref.read_bytes()) != state["result_sha256"]:
        raise ValueError("历史任务结果哈希不匹配")
    result = read_doc(ref)
    report = safe_path(root, result["archived_report"]).read_bytes()
    if _sha(report) != state["report_sha256"]:
        raise ValueError("历史报告哈希不匹配")
    # 断电可能发生在 state 提交和派生视图写入之间，按已校验的历史交付恢复视图。
    for rel, content in ((result["report"], report), ("result.json", ref.read_bytes())):
        path = safe_path(root, rel)
        if not path.exists() or path.read_bytes() != content:
            _write_bytes(path, content)
    return result


def run_task(task_dir: Path, project: dict) -> dict:
    with task_lock(task_dir), repo_lock(project):
        if safe_path(task_dir, "delivery/latest.json").exists():
            raise ValueError("已有工程交付记录，请为模拟流程使用独立任务")
        state = _load_state(task_dir)
        current = None
        try:
            if not state.get("plan_revision"):
                _plan(task_dir, project, state, False)
            spec, _, nodes = _frozen(task_dir, state, project)
            if state["status"] in {"blocked", "failed", "interrupted"} and state.get("result_ref"):
                return _previous(task_dir, state)
            if state["status"] == "completed":
                for node in nodes:
                    _checked_artifact(task_dir, state, node)
                return _previous(task_dir, state)
            if state["status"] == "running":
                return _deliver(task_dir, state, "interrupted", "上次执行中断，保留原始尝试供恢复核对")
            prompt = safe_path(task_dir, "prompt.md").read_bytes().decode("utf-8")
            by_id = {node["id"]: node for node in nodes}
            deadline = time.monotonic() + spec["budget"]["max_wall_seconds"]
            state["status"] = "running"
            _save(task_dir, state)
            for node in nodes:
                for dep in node["depends_on"]:
                    _checked_artifact(task_dir, state, by_id[dep])
                current = state["nodes"][node["id"]]
                if reusable(task_dir, state, node):
                    current = None
                    continue
                if current.get("status") == "stale":
                    current.update(status="pending", stale_reason="")
                    _save(task_dir, state)
                _run_node(task_dir, state, spec, node, prompt, deadline)
                current = None
            _frozen(task_dir, state, project)
            for node in nodes:
                _checked_artifact(task_dir, state, node)
            return _deliver(task_dir, state, "completed", "模拟流程的节点门禁已执行。")
        except (ValueError, FileNotFoundError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if current is not None:
                current.update(status="blocked", ended_at=_now(), reason=reason)
            if state["status"] == "blocked" and state.get("result_ref") and state.get("reason") == reason:
                return _previous(task_dir, state)
            return _deliver(task_dir, state, "blocked", reason)
