"""确定性生命周期自动化：统一状态流转、可验证门禁、证据收集、客观报告、操作日志与恢复。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from ..agents import budget as agent_budget
from . import doc_bridge, scheduler, state_aggregator as agg, storage


REPORT_AUTO_START = "<!-- verilantern:report-auto:start -->"
REPORT_AUTO_END = "<!-- verilantern:report-auto:end -->"

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"planned", "running", "blocked"}),
    "created": frozenset({"planned", "running", "blocked"}),
    "planned": frozenset({"running", "blocked", "stale"}),
    "running": frozenset({"pending_acceptance", "completed", "blocked", "failed", "interrupted", "stale"}),
    "pending_acceptance": frozenset({"completed", "running", "blocked", "failed", "stale"}),
    "blocked": frozenset({"planned", "running", "stale"}),
    "failed": frozenset({"planned", "running", "stale"}),
    "interrupted": frozenset({"running", "planned", "blocked"}),
    "stale": frozenset({"planned", "running", "blocked"}),
    "completed": frozenset({"stale"}),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _oplog_path(repo: Path, project_id: str, task_id: str, *, create: bool = True) -> Path:
    """操作日志固定存放于仓库 `.verilantern/local/oplog/<project>/<task>.jsonl`，避免随 workspace 分裂。"""
    target = storage.safe_path(repo, f".verilantern/local/oplog/{storage._id(project_id)}/{storage._id(task_id)}.jsonl")
    if create:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _append_oplog(log_path: Path, entry: dict) -> None:
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    with log_path.open("ab") as stream:
        stream.write(line.encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def inspect_oplog(repo, project_id: str, task_id: str, *, workspace=None) -> dict:
    """读取任务操作日志，结合当前 state.json 修订号对账未提交或中断的操作。"""
    del workspace
    repo_path = Path(repo).expanduser().resolve(strict=True)
    log_path = _oplog_path(repo_path, project_id, task_id, create=False)
    current_rev = None
    try:
        pdir = storage.managed_project_dir(repo_path, project_id)
        sdoc = storage.read_doc(storage.safe_path(pdir, f"tasks/{storage._id(task_id)}/state.json"))
        current_rev = sdoc.get("revision")
    except ValueError:
        current_rev = None

    if not log_path.is_file():
        return {"entries": [], "uncommitted": [], "reconciled": [], "corrupted_lines": 0}

    entries: list[dict] = []
    started: dict[str, dict] = {}
    settled: set[str] = set()
    corrupted = 0
    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
            if not isinstance(obj, dict):
                corrupted += 1
                continue
        except ValueError:
            corrupted += 1
            continue
        entries.append(obj)
        op_id = obj.get("op_id")
        phase = obj.get("phase")
        if isinstance(op_id, str):
            if phase == "started":
                started[op_id] = obj
            elif phase in {"committed", "failed", "rolled_back"}:
                settled.add(op_id)

    uncommitted: list[dict] = []
    reconciled: list[dict] = []
    for oid, op in started.items():
        if oid in settled:
            continue
        after_rev = op.get("after_revision")
        if isinstance(current_rev, int) and isinstance(after_rev, int) and current_rev >= after_rev:
            reconciled.append({**op, "reconciled_by_state_revision": current_rev})
        else:
            uncommitted.append(op)
    return {"entries": entries, "uncommitted": uncommitted, "reconciled": reconciled, "corrupted_lines": corrupted}


def _git_run(repo: Path, *args: str) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=10, env=env,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _git_info(repo: Path) -> dict:
    rc_h, head = _git_run(repo, "rev-parse", "HEAD")
    rc_b, branch = _git_run(repo, "symbolic-ref", "--short", "HEAD")
    _, porcelain = _git_run(repo, "status", "--porcelain=v1")
    return {
        "head_commit": head if rc_h == 0 else None,
        "branch": branch if (rc_b == 0 and branch) else "DETACHED",
        "clean": not bool(porcelain.strip()),
    }


def record_review_receipt(repo, project_id: str, task_id: str, *,
                          reviewer: str,
                          verdict: str,
                          findings: list[dict] | tuple[dict, ...] = (),
                          evidence_refs: list[str] | tuple[str, ...] = (),
                          summary: str = "") -> dict:
    """将独立审核回执与所核验的证据文件 SHA-256 绑定落盘至 evidence/review.json。"""
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("reviewer 必须是非空标识")
    if verdict not in {"approve", "reject", "unknown"}:
        raise ValueError(f"无效独立审核结论: {verdict!r}")
    if not evidence_refs:
        raise ValueError("独立审核回执必须绑定至少一项已存在的证据文件")
    for item in findings:
        if not isinstance(item, dict) or item.get("severity") not in {"blocking", "major", "minor", "info"}:
            raise ValueError("审核 finding 格式或 severity 无效")
    if verdict == "approve" and any(item["severity"] in {"blocking", "major"} for item in findings):
        raise ValueError("存在 blocking/major 审核问题时不得签署 approve")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")

    hashed_refs: dict[str, str] = {}
    for rel in evidence_refs:
        target = storage.safe_path(task_dir, rel)
        if not target.is_file():
            raise ValueError(f"独立审核引用的证据文件不存在: {rel}")
        hashed_refs[rel] = _sha_file(target)

    receipt = {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "reviewer": reviewer.strip(),
        "verdict": verdict,
        "findings": list(findings),
        "evidence_sha256": hashed_refs,
        "summary": summary.strip(),
        "git": _git_info(repo_path),
        "recorded_at": _now_iso(),
    }
    ev_dir = storage.safe_path(task_dir, "evidence")
    ev_dir.mkdir(exist_ok=True)
    out = storage.safe_path(ev_dir, "review.json")
    storage.write_doc(out, receipt)
    return receipt


def _verify_completion_gates(repo_path: Path, managed_root: Path, task_rel: str,
                             state: dict, plan_doc: dict | None, workspace: Path | None) -> None:
    """强制验证真实可核查的完成门禁：禁止调用方凭空声明 pass 或用无回执文件绕过审核/测试门禁。"""
    acceptance = state.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("verdict") != "pass":
        raise ValueError("转为 completed 需要显式 acceptance.verdict == 'pass'，禁止绕过独立审核门禁")
    gate_ids = acceptance.get("gate_ids")
    if not isinstance(gate_ids, list) or not gate_ids:
        raise ValueError("转为 completed 需要非空的已通过 gate_ids")

    task_dir = storage.safe_path(managed_root, task_rel)
    nodes = state.get("nodes", {})
    if isinstance(plan_doc, dict) and isinstance(plan_doc.get("nodes"), list):
        required_gates = [
            node["id"] for node in plan_doc["nodes"]
            if isinstance(node, dict) and node.get("gate") and isinstance(node.get("id"), str)
        ]
        for gid in required_gates:
            raw_val = nodes.get(gid)
            status = raw_val.get("status") if isinstance(raw_val, dict) else raw_val
            if status != "completed":
                raise ValueError(f"强制门禁节点 {gid!r} 尚未完成（当前：{status!r}），禁止标记 completed")
            if gid not in gate_ids:
                raise ValueError(f"acceptance.gate_ids 缺少计划声明的门禁节点 {gid!r}")

    evidence = state.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("转为 completed 需要至少一项真实存在的证据路径")
    for rel in evidence:
        if not isinstance(rel, str) or not rel.strip():
            raise ValueError(f"无效证据路径: {rel!r}")
        target = storage.safe_path(task_dir, rel)
        if not target.is_file():
            raise ValueError(f"声明的验收证据文件不存在: {rel}")

    # 验证至少有一条可核查的独立审核/运行时回执链路（运行时路径同样校验完整输入与审核/测试回执）
    verified_via_runtime = False
    binding_path = storage.safe_path(task_dir, "binding.json")
    if workspace is not None and binding_path.is_file():
        binding = storage.read_doc(binding_path)
        linked = binding.get("runtime_result")
        if isinstance(linked, dict) and isinstance(linked.get("path"), str):
            ws = storage.resolve_workspace(workspace)
            rt_dir = storage.task_path(ws, binding["runtime"]["project_id"], binding["runtime"]["task_id"])
            actual, frozen_project = doc_bridge._verified_result(ws, rt_dir, storage.safe_path(ws, linked["path"]))
            if actual != linked:
                raise ValueError("绑定运行时验收回执哈希不匹配")
            current_inputs = doc_bridge._effective_inputs(
                repo_path, task_dir.parent.parent.name, task_dir.name, ws, set(),
            )
            if frozen_project.get("managed_inputs") != current_inputs:
                raise ValueError("绑定运行时验收所对应的托管输入或依赖已漂移，需重新验收")
            verified_via_runtime = True

    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    if not verified_via_runtime:
        if not collected_path.is_file():
            raise ValueError("缺少结构化测试/证据收集回执 evidence/collected.json（请先通过 collect_evidence 收集真实测试结果）")
        collected = storage.read_doc(collected_path)
        tests = collected.get("tests")
        if (not isinstance(tests, dict) or tests.get("all_passed") is not True
                or type(tests.get("passed")) is not int or tests["passed"] < 1):
            raise ValueError("结构化测试回执缺少有效测试通过结果（all_passed 须为 True 且 passed >= 1），禁止标记 completed")

        review_path = storage.safe_path(task_dir, "evidence/review.json")
        if not review_path.is_file():
            raise ValueError("缺少可核查的独立审核回执 evidence/review.json（请先通过 record_review_receipt 或绑定运行时验收）")
        review_doc = storage.read_doc(review_path)
        if (review_doc.get("schema_version") != 1
                or review_doc.get("task_id") != task_dir.name
                or review_doc.get("verdict") != "approve"
                or not isinstance(review_doc.get("reviewer"), str)
                or not review_doc["reviewer"].strip()):
            raise ValueError("独立审核回执无效或结论非 approve")
        if any(isinstance(f, dict) and f.get("severity") in {"blocking", "major"} for f in review_doc.get("findings", [])):
            raise ValueError("独立审核回执包含未解决的 blocking/major 问题")
        ev_hashes = review_doc.get("evidence_sha256")
        if not isinstance(ev_hashes, dict) or not ev_hashes:
            raise ValueError("独立审核回执缺少证据文件哈希绑定")
        if "evidence/collected.json" not in ev_hashes:
            raise ValueError("独立审核回执必须显式绑定当次测试回执 evidence/collected.json 的哈希")
        for rel, expected_sha in ev_hashes.items():
            ref_file = storage.safe_path(task_dir, rel)
            if not ref_file.is_file() or _sha_file(ref_file) != expected_sha:
                raise ValueError(f"独立审核回执绑定的证据已变化或缺失: {rel}")
        col_commit = (collected.get("git") or {}).get("head_commit")
        rev_commit = (review_doc.get("git") or {}).get("head_commit")
        if col_commit and rev_commit and col_commit != rev_commit:
            raise ValueError(f"测试回执提交 ({col_commit}) 与独立审核提交 ({rev_commit}) 不一致")
    elif collected_path.is_file():
        # 即使通过运行时回链核验，本地已存在的 collected.json 仍须严格校验 tests 为对象且 all_passed is True 且 passed >= 1。
        collected = storage.read_doc(collected_path)
        tests = collected.get("tests")
        if (not isinstance(tests, dict) or tests.get("all_passed") is not True
                or type(tests.get("passed")) is not int or tests["passed"] < 1):
            raise ValueError("本地结构化测试回执缺失有效 tests 对象或存在失败/0 通过用例，禁止标记 completed")


def _verify_git_integration(repo_path: Path, task_dir: Path, integration: dict) -> None:
    """验证 integration.status == 'merged' 时，verified_commit 既与任务已验收回执一致又确已被目标分支包含。"""
    target_ref = integration.get("target_ref")
    verified_commit = integration.get("verified_commit")
    if not isinstance(target_ref, str) or not target_ref.strip():
        raise ValueError("登记 merged 集成状态必须提供 target_ref")
    if not isinstance(verified_commit, str) or not verified_commit.strip():
        raise ValueError("登记 merged 集成状态必须提供 verified_commit")
    rc_v, resolved_commit = _git_run(repo_path, "rev-parse", "--verify", f"{verified_commit}^{{commit}}")
    if rc_v != 0:
        raise ValueError(f"Git 中不存在 verified_commit: {verified_commit}")

    # 必须绑定至本任务审核回执或收集回执记录的已验收提交，防止传入目标分支历史上的任意旧提交。
    accepted_commits: set[str] = set()
    for receipt_rel in ("evidence/review.json", "evidence/collected.json"):
        rpath = storage.safe_path(task_dir, receipt_rel)
        if rpath.is_file():
            rdoc = storage.read_doc(rpath)
            c = (rdoc.get("git") or {}).get("head_commit")
            if isinstance(c, str) and c:
                rc_c, full_c = _git_run(repo_path, "rev-parse", "--verify", f"{c}^{{commit}}")
                if rc_c == 0:
                    accepted_commits.add(full_c)
    if not accepted_commits or resolved_commit not in accepted_commits:
        raise ValueError(f"verified_commit ({verified_commit}) 未绑定到本任务的验收回执提交，拒绝登记 merged")

    rc_t, resolved_target = _git_run(repo_path, "rev-parse", "--verify", f"{target_ref}^{{commit}}")
    if rc_t != 0:
        raise ValueError(f"Git 中不存在 target_ref: {target_ref}")
    rc_anc, _ = _git_run(repo_path, "merge-base", "--is-ancestor", resolved_commit, resolved_target)
    if rc_anc != 0:
        raise ValueError(f"目标分支 {target_ref} 尚未包含已验证提交 {verified_commit}，拒绝登记 merged")


def transition_task(repo, project_id: str, task_id: str, target_status: str, *,
                    nodes_update: dict[str, str] | None = None,
                    acceptance: dict | None = None,
                    integration: dict | None = None,
                    resources: dict | None = None,
                    remaining: list[str] | None = None,
                    evidence: list[str] | None = None,
                    reason: str | None = None,
                    actor: str = "engine",
                    workspace=None,
                    authorized: bool = False,
                    authorized_integration: bool = False,
                    refresh_derived: bool = True,
                    update_readme: bool = True,
                    allow_same_status: bool = False) -> dict:
    """统一确定性状态更新入口：强制校验状态机、授权/预算/租约/审核/集成门禁，记录操作日志并自动刷新祖先。"""
    if target_status not in agg.VALID_TASK_STATUSES:
        raise ValueError(f"未知目标状态: {target_status!r}")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    managed = storage.managed_root(repo_path)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    project_rel = project_dir.resolve(strict=True).relative_to(managed.resolve(strict=True)).as_posix()
    task_rel = f"{project_rel}/tasks/{storage._id(task_id)}"
    task_dir = storage.safe_path(managed, task_rel)
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    state_path = storage.safe_path(task_dir, "state.json")
    plan_path = storage.safe_path(task_dir, "plan.yaml")
    log_path = _oplog_path(repo_path, project_id, task_id, create=True)
    op_id = uuid.uuid4().hex

    with storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")):
        before = storage.read_doc(state_path)
        current_status = before.get("status", "draft")
        if current_status != target_status:
            allowed = ALLOWED_TRANSITIONS.get(current_status, frozenset())
            if target_status not in allowed:
                raise ValueError(f"非法状态流转: {current_status!r} -> {target_status!r}")
        elif not allow_same_status:
            raise ValueError(f"任务已处于 {target_status!r} 状态（如需原状态字段更新请设置 allow_same_status=True）")

        # 进入 running 时强制检查执行授权、预算账本与其他 Agent 活跃租约
        if target_status == "running" and current_status != "running":
            if not authorized:
                raise ValueError("进入 running 状态需要显式执行授权（authorized=True）")
            bstat = agent_budget.check_budget(repo_path, project_id, task_id)
            if not bstat["allowed"]:
                raise ValueError(f"预算门禁阻止任务进入 running: {bstat['reason']}")
            cfile = scheduler._claim_file(repo_path, project_id, task_id, create=False)
            active = scheduler._active_claim(cfile)
            if active is not None and active.get("owner_id") != actor:
                raise ValueError(f"任务已被其他 Agent ({active.get('owner_id')}) 持有活跃租约，拒绝覆盖状态")

        plan_doc = storage.read_doc(plan_path) if plan_path.is_file() else None
        updated = json.loads(json.dumps(before))
        updated["status"] = target_status
        updated["revision"] = int(before.get("revision", 0)) + 1
        updated["updated_at"] = _today_iso()

        if nodes_update is not None:
            nodes = dict(updated.get("nodes") or {})
            for nid, nst in nodes_update.items():
                if not isinstance(nid, str) or not isinstance(nst, str):
                    raise ValueError("nodes_update 键值必须是字符串")
                nodes[nid] = nst
            updated["nodes"] = nodes

        if acceptance is not None:
            if not isinstance(acceptance, dict) or not isinstance(acceptance.get("verdict"), str):
                raise ValueError("acceptance 必须是包含 verdict 字符串的对象")
            updated["acceptance"] = dict(acceptance)

        if integration is not None:
            if not isinstance(integration, dict) or not isinstance(integration.get("status"), str):
                raise ValueError("integration 必须是包含 status 字符串的对象")
            if integration["status"] == "merged":
                if not authorized_integration:
                    raise ValueError("标记 integration=merged 需要显式 authorized_integration=True，禁止绕过 Git 集成门禁")
                if target_status != "completed" or (updated.get("acceptance") or {}).get("verdict") != "pass":
                    raise ValueError("仅允许对已完成且验收通过的任务登记 merged 集成状态")
                _verify_git_integration(repo_path, task_dir, integration)
            updated["integration"] = dict(integration)

        if resources is not None:
            if not isinstance(resources, dict) or not isinstance(resources.get("status"), str):
                raise ValueError("resources 必须是包含 status 字符串的对象")
            updated["resources"] = dict(resources)

        if remaining is not None:
            if not isinstance(remaining, list) or any(not isinstance(item, str) for item in remaining):
                raise ValueError("remaining 必须是字符串列表")
            updated["remaining"] = list(remaining)

        if evidence is not None:
            if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence):
                raise ValueError("evidence 必须是字符串路径列表")
            updated["evidence"] = list(evidence)

        if reason is not None:
            updated["reason"] = reason
        elif target_status in {"running", "completed", "pending_acceptance"}:
            updated.pop("reason", None)

        if target_status == "running" and current_status != "running":
            updated["started_upstream_fingerprints"] = scheduler.capture_upstream_fingerprints(
                repo_path, project_id, task_id, transitive=True,
            )

        if target_status == "pending_acceptance" and (updated.get("acceptance") or {}).get("verdict") == "pass":
            raise ValueError("pending_acceptance 与 acceptance.verdict == 'pass' 冲突")
        if target_status == "completed":
            _verify_completion_gates(repo_path, managed, task_rel, updated, plan_doc, ws)
            current_upstreams = scheduler.capture_upstream_fingerprints(repo_path, project_id, task_id, transitive=True)
            started_upstreams = updated.get("started_upstream_fingerprints")
            if isinstance(started_upstreams, dict) and started_upstreams != current_upstreams:
                raise ValueError("任务执行期间上游任务版本已发生变化，旧证据不可直接绑定为 completed，请重新验证")
            updated["upstream_fingerprints"] = current_upstreams
            if updated.get("remaining"):
                raise ValueError("存在未清空的 remaining 事项，禁止标记 completed")

        _append_oplog(log_path, {
            "op_id": op_id,
            "timestamp": _now_iso(),
            "phase": "started",
            "action": "transition_task",
            "actor": actor,
            "project_id": project_id,
            "task_id": task_id,
            "before_status": current_status,
            "after_status": target_status,
            "before_revision": before.get("revision", 0),
            "after_revision": updated["revision"],
        })
        try:
            storage.write_doc(state_path, updated)
        except BaseException as exc:
            try:
                _append_oplog(log_path, {
                    "op_id": op_id,
                    "timestamp": _now_iso(),
                    "phase": "failed",
                    "action": "transition_task",
                    "actor": actor,
                    "error": str(exc),
                })
            except OSError:
                pass
            raise

        # state.json 已原子提交；即使追加 committed 日志出现 I/O 异常也不将已提交状态误记为 failed。
        oplog_warning = None
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "committed",
                "action": "transition_task",
                "actor": actor,
                "project_id": project_id,
                "task_id": task_id,
                "after_status": target_status,
                "after_revision": updated["revision"],
            })
        except OSError as exc:
            oplog_warning = f"state.json 已提交但 committed 日志写入失败（可按 revision 对账）: {exc}"

    refreshed = None
    if refresh_derived:
        refreshed = agg.refresh_ancestors(
            repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
        )
    out = {
        "schema_version": 1,
        "op_id": op_id,
        "project_id": project_id,
        "task_id": task_id,
        "before_status": current_status,
        "status": target_status,
        "revision": updated["revision"],
        "state": updated,
        "refreshed": refreshed,
    }
    if oplog_warning:
        out["oplog_warning"] = oplog_warning
    return out


def collect_evidence(repo, project_id: str, task_id: str, *,
                     junit_xml: Path | str | None = None,
                     test_command: str | None = None,
                     extra_evidence: tuple[str, ...] | list[str] = (),
                     include_git: bool = True) -> dict:
    """自动收集结构化测试结果（JUnit XML）、Git 版本及证据文件哈希，写入 evidence/collected.json。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    test_metrics = None
    if junit_xml is not None:
        xml_path = Path(junit_xml).expanduser().resolve(strict=True)
        root = ElementTree.parse(xml_path).getroot()
        cases = root.findall(".//testcase")
        failed = sum(1 for c in cases if c.find("failure") is not None)
        errors = sum(1 for c in cases if c.find("error") is not None)
        skipped = sum(1 for c in cases if c.find("skipped") is not None)
        passed = len(cases) - failed - errors - skipped
        test_metrics = {
            "source": str(xml_path.name),
            "command": test_command,
            "total": len(cases),
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
            # 全部跳过（passed == 0）绝不判为 all_passed
            "all_passed": passed > 0 and failed == 0 and errors == 0,
        }

    state_doc = storage.read_doc(storage.safe_path(task_dir, "state.json"))
    candidate_refs = list(state_doc.get("evidence", []) if isinstance(state_doc.get("evidence"), list) else [])
    for item in extra_evidence:
        if item not in candidate_refs:
            candidate_refs.append(item)

    files_index: list[dict] = []
    for rel in candidate_refs:
        target = storage.safe_path(task_dir, rel)
        exists = target.is_file()
        files_index.append({
            "path": rel,
            "exists": exists,
            "bytes": target.stat().st_size if exists else None,
            "sha256": _sha_file(target) if exists else None,
        })

    receipt = {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "collected_at": _now_iso(),
        "git": _git_info(repo_path) if include_git else None,
        "tests": test_metrics,
        "files": files_index,
    }
    ev_dir = storage.safe_path(task_dir, "evidence")
    ev_dir.mkdir(exist_ok=True)
    out_path = storage.safe_path(ev_dir, "collected.json")
    storage.write_doc(out_path, receipt)
    return receipt


def generate_report(repo, project_id: str, task_id: str, *, workspace=None) -> Path:
    """在 report.md 中自动维护客观统计与证据索引区域，完整保留人工/Agent 语义说明。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    task_doc = storage.read_doc(storage.safe_path(task_dir, "task.yaml"))
    state_doc = storage.read_doc(storage.safe_path(task_dir, "state.json"))
    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    collected = storage.read_doc(collected_path) if collected_path.is_file() else None
    review_path = storage.safe_path(task_dir, "evidence/review.json")
    review_doc = storage.read_doc(review_path) if review_path.is_file() else None
    oplog = inspect_oplog(repo_path, project_id, task_id, workspace=ws)

    lines = [
        REPORT_AUTO_START,
        "## 客观状态与证据统计",
        "",
        f"- 任务：`{project_id}/{task_id}` — {task_doc.get('title', task_id)}",
        f"- 执行状态：`{state_doc.get('status')}`（修订：{state_doc.get('revision', 0)}）",
        f"- 验收结论：`{(state_doc.get('acceptance') or {}).get('verdict', 'unknown')}`（门禁：{', '.join((state_doc.get('acceptance') or {}).get('gate_ids', [])) or '无'}）",
        f"- 集成状态：`{(state_doc.get('integration') or {}).get('status', 'unknown')}`",
        f"- 资源状态：`{(state_doc.get('resources') or {}).get('status', 'unrecorded')}`",
        f"- 操作日志记录数：{len(oplog['entries'])}（未提交异常：{len(oplog['uncommitted'])}，已按修订对账：{len(oplog['reconciled'])}）",
    ]
    if review_doc:
        lines.append(f"- 独立审核回执：verdict=`{review_doc.get('verdict')}` reviewer=`{review_doc.get('reviewer')}`")
    if collected and collected.get("git"):
        g = collected["git"]
        lines.append(f"- Git 基线：branch=`{g.get('branch')}` head=`{g.get('head_commit')}` clean=`{g.get('clean')}`")
    if collected and collected.get("tests"):
        t = collected["tests"]
        lines.append(
            f"- 自动化测试：total={t['total']} passed={t['passed']} failed={t['failed']} "
            f"errors={t['errors']} skipped={t['skipped']} all_passed={t['all_passed']}（来源：`{t['source']}`）"
        )
    nodes = state_doc.get("nodes") or {}
    if isinstance(nodes, dict) and nodes:
        lines.extend(["", "### 执行节点", ""])
        for nid in sorted(nodes):
            val = nodes[nid]
            st = val.get("status") if isinstance(val, dict) else val
            lines.append(f"- `{nid}`: `{st}`")
    ev_list = state_doc.get("evidence") or []
    if isinstance(ev_list, list) and ev_list:
        lines.extend(["", "### 证据索引", ""])
        for rel in ev_list:
            exists = (task_dir / rel).is_file()
            lines.append(f"- `{rel}`（{'存在' if exists else '缺失'}）")
    rem = state_doc.get("remaining") or []
    if isinstance(rem, list) and rem:
        lines.extend(["", "### 未完成事项", ""])
        for item in rem:
            lines.append(f"- {item}")
    lines.append(REPORT_AUTO_END)
    auto_block = "\n".join(lines)

    report_path = storage.safe_path(task_dir, "report.md")
    if not report_path.is_file():
        content = f"# {task_id} 任务验收报告\n\n{auto_block}\n"
        storage.write_text(report_path, content)
        return report_path

    original = report_path.read_text(encoding="utf-8")
    if REPORT_AUTO_START in original and REPORT_AUTO_END in original:
        s_idx = original.index(REPORT_AUTO_START)
        e_idx = original.index(REPORT_AUTO_END) + len(REPORT_AUTO_END)
        updated = original[:s_idx] + auto_block + original[e_idx:]
    else:
        updated = original.rstrip("\n") + "\n\n" + auto_block + "\n"
    if updated != original:
        storage.write_text(report_path, updated)
    return report_path


def recover_task(repo, project_id: str, task_id: str, *,
                 max_retries: int = 3,
                 authorized: bool = False,
                 force_interrupt_recovery: bool = False,
                 workspace=None,
                 actor: str = "engine",
                 refresh_derived: bool = True,
                 update_readme: bool = True) -> dict:
    """支持中断恢复（含异常残留 running 恢复）、失败重试（含重试上限）及失效节点局部重跑；受授权、预算与租约保护。"""
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError("max_retries 必须是非负整数")
    if not authorized:
        raise ValueError("恢复任务执行需要显式授权（authorized=True）")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    state_path = storage.safe_path(task_dir, "state.json")
    plan_path = storage.safe_path(task_dir, "plan.yaml")
    log_path = _oplog_path(repo_path, project_id, task_id, create=True)

    with storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")):
        state = storage.read_doc(state_path)
        current_status = state.get("status", "draft")
        retry_count = int(state.get("retry_count", 0))
        nodes = dict(state.get("nodes") or {})
        plan_doc = storage.read_doc(plan_path) if plan_path.is_file() else None
        oplog = inspect_oplog(repo_path, project_id, task_id)

        # 预算与并发租约检查
        is_retry_attempt = current_status in {"failed", "blocked"}
        bstat = agent_budget.check_budget(repo_path, project_id, task_id, is_retry=is_retry_attempt)
        if not bstat["allowed"]:
            return {
                "recovered": False,
                "mode": "budget_blocked",
                "status": current_status,
                "retry_count": retry_count,
                "reason": bstat["reason"],
            }
        cfile = scheduler._claim_file(repo_path, project_id, task_id, create=False)
        active = scheduler._active_claim(cfile)
        if active is not None and active.get("owner_id") != actor:
            return {
                "recovered": False,
                "mode": "claimed_by_other_agent",
                "status": current_status,
                "reason": f"任务当前被 {active.get('owner_id')} 持有租约",
            }

        reset_nodes: list[str] = []
        recovery_mode: str
        clear_old_verdicts = False

        if current_status == "interrupted" or (
            current_status == "running" and (force_interrupt_recovery or bool(oplog["uncommitted"]))
        ):
            recovery_mode = "interrupt_resume"
            for nid, val in list(nodes.items()):
                st = val.get("status") if isinstance(val, dict) else val
                if st in {"running", "interrupted"}:
                    nodes[nid] = "pending"
                    reset_nodes.append(nid)
        elif current_status in {"failed", "blocked"}:
            if retry_count >= max_retries:
                return {
                    "recovered": False,
                    "mode": "retry_limit_reached",
                    "status": current_status,
                    "retry_count": retry_count,
                    "max_retries": max_retries,
                    "reason": f"重试次数已达上限（{retry_count}/{max_retries}），保持安全停止",
                    "uncommitted_ops": len(oplog["uncommitted"]),
                }
            recovery_mode = "failure_retry"
            retry_count += 1
            clear_old_verdicts = True
            for nid, val in list(nodes.items()):
                st = val.get("status") if isinstance(val, dict) else val
                if st in {"failed", "blocked", "interrupted", "running"}:
                    nodes[nid] = "pending"
                    reset_nodes.append(nid)
        elif current_status == "stale":
            recovery_mode = "stale_rerun"
            clear_old_verdicts = True
            stale_set = {
                nid for nid, val in nodes.items()
                if (val.get("status") if isinstance(val, dict) else val) == "stale"
            }
            if isinstance(plan_doc, dict) and isinstance(plan_doc.get("nodes"), list):
                changed = True
                while changed:
                    changed = False
                    for entry in plan_doc["nodes"]:
                        nid = entry.get("id")
                        deps = entry.get("depends_on", [])
                        if isinstance(nid, str) and nid not in stale_set and stale_set.intersection(deps):
                            stale_set.add(nid)
                            changed = True
            for nid in sorted(stale_set):
                nodes[nid] = "pending"
                reset_nodes.append(nid)
        else:
            raise ValueError(f"当前状态 {current_status!r} 无需或不支持恢复（仅支持 interrupted/failed/blocked/stale 或异常残留 running）")

        op_id = uuid.uuid4().hex
        updated = dict(state)
        updated["status"] = "running"
        updated["revision"] = int(state.get("revision", 0)) + 1
        updated["updated_at"] = _today_iso()
        updated["retry_count"] = retry_count
        updated["nodes"] = nodes
        # 中断恢复保留原启动时的上游指纹基准，防止中断期间上游变更被掩盖；失败/失效重跑刷新基准。
        if recovery_mode != "interrupt_resume" or not isinstance(updated.get("started_upstream_fingerprints"), dict):
            updated["started_upstream_fingerprints"] = scheduler.capture_upstream_fingerprints(
                repo_path, project_id, task_id, transitive=True,
            )
        updated.pop("reason", None)
        # 任何恢复路径均清除旧的 acceptance 与 integration 字段，避免陈旧结论沿用。
        updated.pop("acceptance", None)
        updated.pop("integration", None)

        _append_oplog(log_path, {
            "op_id": op_id,
            "timestamp": _now_iso(),
            "phase": "started",
            "action": "recover_task",
            "mode": recovery_mode,
            "actor": actor,
            "before_status": current_status,
            "after_revision": updated["revision"],
            "reset_nodes": sorted(reset_nodes),
            "retry_count": retry_count,
        })
        storage.write_doc(state_path, updated)
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "committed",
                "action": "recover_task",
                "mode": recovery_mode,
                "actor": actor,
                "after_status": "running",
                "after_revision": updated["revision"],
            })
        except OSError:
            pass

    refreshed = None
    if refresh_derived:
        refreshed = agg.refresh_ancestors(
            repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
        )
    return {
        "recovered": True,
        "op_id": op_id,
        "mode": recovery_mode,
        "before_status": current_status,
        "status": "running",
        "retry_count": retry_count,
        "reset_nodes": sorted(reset_nodes),
        "uncommitted_ops_observed": len(oplog["uncommitted"]),
        "reconciled_ops_observed": len(oplog["reconciled"]),
        "refreshed": refreshed,
    }
