"""从引擎记录汇总交付回执，并独立保存人工或 Agent 的语义分析。"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from html import escape
from pathlib import Path
from urllib.parse import quote

from ..agents import budget
from . import lifecycle, policy, publication, regression_backlog, review_protocol, scheduler, state_aggregator, storage, verification


_COUNTS = ("passed", "failed", "errors", "skipped", "total")
_ENVIRONMENT = (
    "os_name", "system", "python_version", "verilator_available", "verilator_version", "uvm_home_configured",
)


def _fields(source: dict, keys: tuple[str, ...]) -> dict:
    return {key: source.get(key) for key in keys}


def _read_optional(path: Path) -> dict:
    return storage.read_doc(path) if path.exists() else {}


def _review(repo: Path, project_id: str, task_id: str) -> dict:
    try:
        history = review_protocol.read_review_history(repo, project_id, task_id)
    except (OSError, ValueError):
        return {"history_status": "unknown", "invalid": True, "limitations": ["审核记录无法核验"]}
    summary = history["summary"] or {}
    result = _fields(summary, ("verdict", "reviewer", "review_round", "open_blocking_count"))
    result["history_status"] = history["history_status"]
    for key in ("open_findings", "resolved_findings"):
        items = summary.get(key)
        result[f"{key}_count"] = len(items) if isinstance(items, list) else None
    limitations = summary.get("limitations")
    result["limitations"] = limitations if isinstance(limitations, list) else []
    return result


def _bound_to_candidate(repo: Path, commit: str | None, snapshot: str | None, git: dict) -> bool:
    if not commit or not snapshot or snapshot != git["source_snapshot_sha256"]:
        return False
    try:
        lifecycle._verify_delivery_only_commit_pair(repo, commit, git["candidate_commit"], snapshot)
    except ValueError:
        return False
    return True


def _run(repo: Path, project_id: str, task_id: str, rel: str, hashes: set, git: dict, required_targets) -> tuple[dict, dict | None]:
    raw: dict = {}
    raw_sha256 = None
    verified: dict = {}
    try:
        path = storage.safe_path(repo, rel)
        raw_bytes = path.read_bytes()
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw = storage.parse_doc_bytes(raw_bytes, ".json", rel)
        checked = verification.verify_execution_receipt(
            repo, path, expected_project_id=project_id, require_passed=False, require_local_ledger=False,
        )
        digest = checked["receipt_sha256"]
        # 允许同项目冻结源码上的 L3_full 回执被子任务按覆盖映射复用（与 lifecycle / capability_registry 一致）
        same_task_or_l3 = (checked.get("task_id") in (task_id, None)) or (checked.get("tier") == "L3_full")
        if (not same_task_or_l3 or digest != raw_sha256
                or (hashes and hashes != {digest})):
            raise ValueError("运行回执与任务或采集哈希不一致")
        verified = checked
        trust = review_protocol.evaluate_receipt_trust(
            repo, path, raw, local_ledger_verified=verified["local_ledger_verified"],
        )
    except (OSError, SyntaxError, ValueError):
        if raw.get("evidence_origin") == review_protocol.TRUST_IMPORTED_UNVERIFIED and (
            raw.get("project_id"), raw.get("task_id")
        ) == (project_id, task_id):
            trust = {"trust_level": review_protocol.TRUST_IMPORTED_UNVERIFIED, "trusted_as_engine_executed": False}
        else:
            trust = {"trust_level": review_protocol.TRUST_TAMPERED, "trusted_as_engine_executed": False}
    if trust["trust_level"] == review_protocol.TRUST_TAMPERED:
        verified = {}
    verified_env = verified.get("environment") if isinstance(verified.get("environment"), dict) else None
    environment = _fields(verified_env or {}, _ENVIRONMENT)
    counts = _fields(verified.get("tests") or {}, _COUNTS)
    matches_candidate = _bound_to_candidate(
        repo, verified.get("candidate_commit"), verified.get("source_snapshot_sha256"), git,
    )
    covered_targets = []
    if (required_targets and matches_candidate and verified.get("passed")
            and verified.get("tier") == "L2_targeted" and verified.get("parsed_junit")):
        coverage = verification.check_aggregated_coverage([verified["parsed_junit"]], required_targets)
        # 回执保留实际运行的提交；纯交付记录提交另行核验源码绑定。
        source = lifecycle._source_snapshot_for_commit(repo, verified["candidate_commit"])
        current_env = verification.current_pytest_environment(repo, verified_env)
        covered_targets = [
            target for target, detail in coverage["details"].items()
            if detail["covered_passed"] and verification.can_reuse_verification_evidence(
                verified, current_commit=source["commit"], current_tree_sha=source["tree"],
                current_env=current_env, required_targets=[target],
            )
        ]
    return {
        "receipt_path": rel,
        "source_raw_receipt_sha256": raw_sha256,
        **_fields(verified, ("run_id", "tier", "runner_kind", "candidate_commit", "source_snapshot_sha256", "exit_code", "timed_out")),
        **environment, **counts,
        **_fields(trust, ("trust_level", "trusted_as_engine_executed")),
        "verification_passed": verified.get("passed"),
        "matches_candidate": matches_candidate,
        "matches_exact_commit": bool(matches_candidate and verified.get("candidate_commit") == git["candidate_commit"]),
        "covered_target_files": covered_targets,
        "uvm_skipped_warning": environment["uvm_home_configured"] is False and (counts["skipped"] or 0) > 0,
    }, verified_env


def _task_evidence(repo: Path, task_dir: Path, project_id: str, task_id: str, git: dict, required_targets=()) -> tuple[list, list, str | None]:
    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    invalid_collected = False
    try:
        collected = _read_optional(collected_path)
    except (OSError, ValueError):
        collected = {}
        invalid_collected = True
    tests = collected.get("tests") or {}
    if not isinstance(tests, dict) or collected and (
        collected.get("project_id"), collected.get("task_id")
    ) != (project_id, task_id):
        tests = {}
        invalid_collected = True
    refs: dict[str, set] = {}
    entries = tests.get("execution_receipts", [])
    if not isinstance(entries, list):
        entries = []
        invalid_collected = True
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            invalid_collected = True
            continue
        try:
            path = storage.safe_path(repo, entry["path"])
        except ValueError:
            invalid_collected = True
            continue
        digest = entry.get("sha256")
        refs.setdefault(path.relative_to(repo).as_posix(), set()).add(digest if isinstance(digest, str) else None)
    run_dir = storage.safe_path(task_dir, "evidence/runs")
    paths = refs.keys() | {path.relative_to(repo).as_posix() for path in run_dir.glob("*/receipt.json")}
    run_pairs = [_run(repo, project_id, task_id, rel, refs.get(rel, set()), git, required_targets) for rel in sorted(paths)]
    runs = [item[0] for item in run_pairs]
    verified_env_by_path = {item[0]["receipt_path"]: item[1] for item in run_pairs}
    entry_by_path: dict[str, dict] = {}
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            try:
                norm_rel = storage.safe_path(repo, entry["path"]).relative_to(repo).as_posix()
                entry_by_path[norm_rel] = entry
            except ValueError:
                continue
    top_mode = tests["evidence_mode"] if "evidence_mode" in tests else "current_executed"
    top_mode_valid = isinstance(top_mode, str) and top_mode in ("current_executed", "scope_inherited")
    limitations = ["采集证据无法核验"] if invalid_collected else []
    if not top_mode_valid:
        limitations.append(f"采集证据顶层声明了未知的 evidence_mode: {top_mode!r}")
    inherited_commits_seen: set[str] = set()
    for run in runs:
        if run["receipt_path"] not in refs:
            continue
        ent = entry_by_path.get(run["receipt_path"], {})
        mode = ent["evidence_mode"] if "evidence_mode" in ent else top_mode
        if not top_mode_valid or not isinstance(mode, str) or mode not in ("current_executed", "scope_inherited"):
            run["evidence_mode"] = "invalid"
            run["scope_inheritance_valid"] = False
            if top_mode_valid:
                limitations.append(f"运行回执声明了未知的 evidence_mode: {mode!r}")
            continue
        run["evidence_mode"] = mode
        if mode == "scope_inherited":
            inh_commit = ent["inherited_from_commit"] if "inherited_from_commit" in ent else tests.get("inherited_from_commit")
            inh_snap = ent["inherited_from_snapshot"] if "inherited_from_snapshot" in ent else tests.get("inherited_from_snapshot")
            run["inherited_from_commit"] = inh_commit
            if not isinstance(inh_commit, str) or not inh_commit.strip() or not run.get("trusted_as_engine_executed"):
                run["scope_inheritance_valid"] = False
                limitations.append("作用域级继承证据缺少有效基准提交或受控执行回执不可信")
                continue
            if not isinstance(inh_snap, str) or not inh_snap.strip() or inh_snap != run.get("source_snapshot_sha256"):
                run["scope_inheritance_valid"] = False
                limitations.append("作用域级继承声明的快照哈希缺失或与受控回执不一致")
                continue
            if run.get("candidate_commit") != inh_commit:
                run["scope_inheritance_valid"] = False
                limitations.append("作用域级继承声明的基准提交与受控回执实际提交不一致")
                continue
            run_env = verified_env_by_path.get(run["receipt_path"])
            req_env = ent["required_environment"] if "required_environment" in ent else tests.get("required_environment")
            inh = verification.evaluate_scope_inheritance(
                repo, project_id, task_id,
                base_commit=inh_commit,
                target_commit=git.get("candidate_commit"),
                receipt_environment=run_env,
                required_environment=req_env,
            )
            run["scope_inheritance_valid"] = bool(inh.get("eligible"))
            if not inh.get("eligible"):
                limitations.append(
                    f"作用域级继承证据已失效或无法验证: {inh.get('reason')} ({inh.get('affected_paths')})"
                )
            else:
                inherited_commits_seen.add(inh_commit)
    for inh_commit in sorted(inherited_commits_seen):
        limitations.append(
            f"测试证据为作用域级继承（来自提交 {inh_commit}），非当前提交完整重跑"
        )
    if verification.verification_failed(tests):
        runs.append({
            "receipt_path": collected_path.relative_to(repo).as_posix(),
            "trust_level": review_protocol.TRUST_IMPORTED_UNVERIFIED,
            "trusted_as_engine_executed": False,
            "verification_passed": False,
        })
    if tests.get("evidence_origin") == review_protocol.TRUST_IMPORTED_UNVERIFIED:
        runs.append({
            "receipt_path": collected_path.relative_to(repo).as_posix(),
            "trust_level": review_protocol.TRUST_IMPORTED_UNVERIFIED,
            "trusted_as_engine_executed": False,
        })
        limitations.append("采集记录包含未经受控运行核验的导入结果")
    collected_git = collected.get("git")
    frozen = collected_git.get("candidate_commit") if isinstance(collected_git, dict) else None
    # 冻结提交必须由采集记录中的可信运行支持。
    if invalid_collected or not any(
        run.get("candidate_commit") == frozen and run.get("matches_candidate")
        and run["trusted_as_engine_executed"] and run["receipt_path"] in refs for run in runs
    ):
        frozen = None
    return runs, limitations, frozen


def _projects(repo: Path, roots: list[dict], workspace) -> dict:
    projects: dict[str, dict] = {}
    pending = list(roots)
    while pending:
        project = pending.pop()
        project_id = project["project_id"]
        if project_id in projects:
            continue
        projects[project_id] = project
        for child_id in project["summary"]["children"]:
            if child_id not in projects:
                pending.append(state_aggregator.aggregate_project(repo, child_id, workspace=workspace, write=False))
    return projects


def _publication(repo: Path, project_id: str, task_id: str | None) -> dict:
    evidence = publication._evidence_path(repo, project_id, task_id)
    claim = _read_optional(evidence) if evidence.is_file() else None
    try:
        journal = publication._read_journal(repo, publication._journal_path(repo, project_id))
    except (OSError, ValueError):
        journal = {}
    attempts = journal.get("attempts", [journal])
    scoped = [
        attempt for attempt in attempts
        if isinstance(attempt, dict) and attempt.get("project_id") == project_id
        and (task_id is None or attempt.get("task_id") == task_id)
    ] if isinstance(attempts, list) else []
    latest = claim if claim is not None else scoped[-1] if scoped else {}
    keys = ("local_sha", "remote_sha", "branch", "remote")
    local_sha = latest.get("local_sha")
    latest_remote = latest.get("remote")
    latest_url_sha = latest.get("remote_url_sha256")
    if latest_url_sha is None and isinstance(latest.get("remote_url"), str):
        from . import policy as vl_policy
        latest_url_sha = hashlib.sha256(
            vl_policy._normalized_origin(repo, latest["remote_url"]).encode("utf-8")
        ).hexdigest()

    def _attempt_url_sha(attempt: dict) -> str | None:
        if isinstance(attempt.get("remote_url_sha256"), str) and attempt["remote_url_sha256"]:
            return attempt["remote_url_sha256"]
        if isinstance(attempt.get("remote_url"), str) and attempt["remote_url"]:
            from . import policy as vl_policy
            return hashlib.sha256(
                vl_policy._normalized_origin(repo, attempt["remote_url"]).encode("utf-8")
            ).hexdigest()
        return None

    verified = (
        isinstance(local_sha, str) and publication._SHA.fullmatch(local_sha) is not None
        and latest.get("remote_sha") == local_sha
        and isinstance(latest.get("branch"), str) and bool(latest["branch"])
        and isinstance(latest_remote, str) and bool(latest_remote)
        and isinstance(latest_url_sha, str) and bool(latest_url_sha)
        and any(
            attempt.get("status") in ("published", "already_published")
            and all(attempt.get(key) == latest.get(key) for key in keys)
            and _attempt_url_sha(attempt) == latest_url_sha
            for attempt in scoped
        )
    )
    result = _fields(latest, ("status", "branch", "remote", "remote_url_sha256", "local_sha", "frozen_source_commit", "task_id", "reason"))
    result.update(
        remote_sha=latest.get("remote_sha") if verified else None,
        recorded_remote_sha=latest.get("remote_sha"),
        claimed_publication_verified=latest.get("publication_verified"),
        publication_verified=verified,
        publication_provenance=("local_journal_verified" if verified else
                                "recorded_claim_unverified" if claim is not None else None),
    )
    return result


def _usage(usage: dict) -> dict:
    calls = usage["calls"]
    result = {"calls": calls or "unknown", "retries": usage["retries"] if calls else "unknown",
              "elapsed_seconds": usage["elapsed_seconds"] if calls else "unknown",
              "active_reservations": usage["active_reservations"]}
    # 按已报告的调用数判断部分用量，保留真实报告为零的情形。
    for metric, missing, known, completeness in (
        ("total_tokens", "unknown_token_calls", "known_total_tokens", "token_completeness"),
        ("cost_usd", "unknown_cost_calls", "known_cost_usd", "cost_completeness"),
    ):
        unknown_calls = usage[missing]
        if calls and not unknown_calls:
            result[metric] = usage[known]
            result[completeness] = "complete"
        elif calls > unknown_calls:
            result[metric] = result[completeness] = "partial"
            result[known] = usage[known]
        else:
            result[metric] = result[completeness] = "unknown"
    return result


def _budget(repo: Path, project_id: str, task_id: str | None, workspace) -> dict:
    checked = budget.check_budget(repo, project_id, task_id, workspace=workspace)
    result = {
        "project_usage": _usage(checked["project_usage"]), "project_limits": checked["project_limits"],
        "exhausted": checked["exhausted"], "violations": checked["violations"],
    }
    if task_id is not None:
        result.update(task_usage=_usage(checked["task_usage"]), task_limits=checked["task_limits"])
    return result


def _task_verification_gate(repo: Path, directory: Path, scope: dict, runs: list, git: dict) -> dict:
    state = storage.read_doc(storage.safe_path(directory, "state.json"))
    paths = set(scope["all_paths"]) | set(scope["missing_paths"]) | set(git.get("dirty_source_paths", ()))
    base = state.get("base_commit")
    if base and git["candidate_commit"] and base != git["candidate_commit"]:
        if not isinstance(base, str) or publication._SHA.fullmatch(base) is None:
            return {"required": True, "passed": False, "reason": "invalid_task_base_commit"}
        try:
            paths.update(
                path for path in lifecycle._git_diff_paths(repo, base, git["candidate_commit"])
                if not lifecycle.is_allowed_delivery_record_path(path)
            )
        except ValueError:
            return {"required": True, "passed": False, "reason": "unverifiable_task_diff"}
    return verification.high_risk_targeted_gate(paths, verification.scope_test_targets(scope), runs)


def enforce_task_verification(repo: Path, project_id: str, task_id: str, directory: Path,
                              git: dict, *, workspace=None) -> None:
    """在任务生命周期中校验与交付回执共用的验证门禁。"""
    scope = scheduler.resolve_task_scope(repo, project_id, task_id, workspace=workspace, strict=False)
    runs, _, _ = _task_evidence(repo, directory, project_id, task_id, git, verification.scope_test_targets(scope))
    gate = _task_verification_gate(repo, directory, scope, runs, git)
    # 生命周期已校验验收所引用的证据链；未被选用的历史运行不覆盖该链的结果。
    if not gate["passed"]:
        reason = gate.get("reason", "high_risk_targeted_gate")
        raise ValueError(f"任务验证门禁未通过: {reason} ({gate.get('missing_targets', [])})")
    mode = policy.resolve_effective_policy(repo)["defaults"]["default_verification_mode"]
    if policy.verification_requires_full(mode) and verification.full_regression_status(
        runs, required=True, dual_env_ok=verification.dual_env_full_verified(runs),
    ) != "passed":
        raise ValueError("任务验证门禁未通过: full_regression_required")


def _delivery_status(facts: dict, scoped: bool) -> str:
    tasks = facts["tasks"]
    if (facts["require_full_regression"] and facts["full_regression_status"] != "passed"):
        return "blocked"
    if facts["git"]["frozen_source_binding"] == "mismatch" or (
        not scoped and not facts["project"]["healthy"]
    ) or any(
        not task["high_risk_targeted_gate"]["passed"] or not task["healthy"]
        or task["execution"]["status"] in state_aggregator.BLOCKED_STATUSES
        or task["acceptance"]["verdict"] in {"fail", "conflict"}
        or task["review"].get("verdict") in {"fail", "change_requested"}
        or (task["review"].get("open_blocking_count") or 0) > 0
        or any(verification.verification_failed(run) or run["trust_level"] == review_protocol.TRUST_TAMPERED
               for run in task["verification_runs"])
        for task in tasks
    ):
        return "blocked"
    if tasks and all(
        task["execution"]["status"] == "completed" and task["acceptance"]["verdict"] == "pass"
        and task["integration"]["status"] == "merged" for task in tasks
    ):
        return "merged"
    if facts["git"]["source_clean"] and tasks and all(
        task["execution"]["status"] in {"pending_acceptance", "completed"}
        and not task["remaining_count"] and not task["review"].get("invalid") and not task["limitations"]
        and any(run.get("verification_passed") and run["trusted_as_engine_executed"]
                and run.get("matches_candidate") and run.get("tier") in {"L2_targeted", "L3_full"}
                for run in task["verification_runs"])
        for task in tasks
    ):
        return "ready_for_review"
    return "incomplete"


def build_delivery_receipt(
    repo, project_id: str, *, task_id: str | None = None, delivery_id: str | None = None,
    message_type: str = "DELIVERY", reply_to: int | str | None = None, workspace: Path | str | None = None,
    semantic_notes: dict | str | None = None, frozen_source_commit: str | None = None,
    schema_version: int = 1, sender: str | None = None, recipient: str | None = None,
    role: str | None = None, message_id: str | None = None, reply_required: bool | None = None,
    reassignment_id: str | None = None, verification_mode: str | None = None,
    require_full_regression: bool = False,
) -> dict:
    """读取指定交付范围的客观记录，计算摘要，并附带独立的语义说明。"""
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise ValueError("schema_version 必须为 1 或 2")
    if message_type not in {"DELIVERY", "CHANGE_REQUEST"}:
        raise ValueError("message_type 必须为 DELIVERY 或 CHANGE_REQUEST")
    if reply_to is not None and type(reply_to) not in {int, str}:
        raise ValueError("reply_to 必须为整数或文本")
    if semantic_notes is not None and not isinstance(semantic_notes, (dict, str)):
        raise ValueError("semantic_notes 必须为对象或文本")
    if reassignment_id is not None and (
        schema_version != 2 or message_type != "DELIVERY" or reply_to is None
        or not isinstance(reassignment_id, str) or not reassignment_id.strip()
    ):
        raise ValueError("reassignment_id 仅用于关联原 TASK 的 v2 DELIVERY")
    repo = Path(repo).expanduser().resolve(strict=True)
    mode = verification.normalize_verification_mode(
        verification_mode if verification_mode is not None else
        policy.resolve_effective_policy(repo)["defaults"]["default_verification_mode"],
    )
    full_required = policy.verification_requires_full(mode, require_full_regression=require_full_regression)
    if schema_version == 2:
        from . import agent_identity
        reg = agent_identity.load_agent_registry(repo)
        for fname, fval in (("sender", sender), ("recipient", recipient), ("role", role)):
            if not isinstance(fval, str) or not fval.strip():
                raise ValueError(f"v2 交付回执缺少必填字段: {fname}")
        if type(reply_required) is not bool:
            raise ValueError("v2 交付回执 reply_required 必须为布尔值")
        ok_s, err_s = agent_identity.validate_agent_role(reg, sender.strip(), role.strip())
        if not ok_s:
            raise ValueError(f"v2 交付回执 sender/role 校验失败: {err_s}")
        ok_r, err_r = agent_identity.validate_agent_role(reg, recipient.strip())
        if not ok_r:
            raise ValueError(f"v2 交付回执 recipient 校验失败: {err_r}")
    project = state_aggregator.aggregate_project(repo, project_id, workspace=workspace, write=False)
    if task_id is not None and storage._id(task_id) not in project["summary"]["tasks"]:
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")
    git_info = lifecycle._git_info(repo)
    published = _publication(repo, project_id, task_id)
    current = _projects(repo, [project], workspace)
    repository = state_aggregator.aggregate_repository(repo, workspace=workspace, write=False)
    others = _projects(repo, repository["roots"], workspace)
    preserved = [
        {"project_id": pid, "task_id": tid, "status": "pending_acceptance", "read_only": True}
        for pid, item in sorted(others.items()) if pid not in current
        for tid, task in sorted(item["summary"]["tasks"].items())
        if task["execution"]["status"] == "pending_acceptance" and task["healthy"]
    ]
    tasks = []
    frozen_candidates = set()
    for pid, item in sorted(current.items()):
        for tid, task in sorted(item["summary"]["tasks"].items()):
            if task_id is not None and (pid, tid) != (project_id, task_id):
                continue
            directory = storage.safe_path(storage.managed_root(repo), f'{item["path"]}/tasks/{tid}')
            scope = scheduler.resolve_task_scope(repo, pid, tid, workspace=workspace, strict=False)
            runs, limitations, frozen = _task_evidence(
                repo, directory, pid, tid, git_info, verification.scope_test_targets(scope),
            )
            if frozen:
                frozen_candidates.add(frozen)
            tasks.append({
                "project_id": pid, "task_id": tid,
                **_fields(task, ("execution", "acceptance", "integration", "resources", "healthy")),
                "nodes": _fields(task["nodes"], ("completed", "total")), "remaining_count": len(task["remaining"]),
                "high_risk_targeted_gate": _task_verification_gate(repo, directory, scope, runs, git_info),
                "review": _review(repo, pid, tid), "verification_runs": runs, "limitations": limitations,
            })
    verified_runs = [
        run for task in tasks for run in task["verification_runs"] if run["trusted_as_engine_executed"]
    ]
    applicable_commits = {run["candidate_commit"] for run in verified_runs if run["matches_candidate"]}
    inferred_candidates = frozen_candidates or applicable_commits
    inferred = next(iter(inferred_candidates)) if len(inferred_candidates) == 1 else None
    frozen = frozen_source_commit if frozen_source_commit is not None else published["frozen_source_commit"]
    if frozen is None:
        frozen = inferred
    binding = "unavailable"
    if frozen is not None:
        candidate = git_info["candidate_commit"]
        valid_sha = isinstance(frozen, str) and publication._SHA.fullmatch(frozen) is not None
        if (not valid_sha or not candidate
                or lifecycle._git_run(repo, "rev-parse", "--verify", f"{frozen}^{{commit}}") != (0, frozen)
                or lifecycle._git_run(repo, "merge-base", "--is-ancestor", frozen, candidate)[0]
                or (verified_runs and frozen not in applicable_commits)):
            binding = "mismatch"
        else:
            binding = "verified" if verified_runs else "ancestor_only"
    all_runs = [run for task in tasks for run in task["verification_runs"]]
    full_status = verification.full_regression_status(
        all_runs, required=full_required,
        dual_env_ok=mode != "strict" or verification.dual_env_full_verified(all_runs),
    )
    verification_fields = {
        "verification_mode": mode,
        "require_full_regression": full_required,
        "full_regression_status": full_status,
        "verification_scope": "full_verified" if full_status == "passed" else "lightweight_candidate",
        "regression_backlog_summary": regression_backlog.summarize_backlog(
            repo, source_tasks={f"{task['project_id']}/{task['task_id']}" for task in tasks},
        ),
    }
    facts = {
        **verification_fields,
        "origin": "engine_derived",
        "git": {**_fields(git_info, ("branch", "candidate_commit", "source_clean", "clean")),
                "frozen_source_commit": frozen, "frozen_source_binding": binding},
        "publication": published,
        "project": {**_fields(project, ("project_id", "status", "healthy")),
                    **_fields(project["summary"], ("total_tasks", "execution_counts", "acceptance_counts",
                                                   "integration_counts", "nodes"))},
        "tasks": tasks, "budget": _budget(repo, project_id, task_id, workspace),
        "preserved_pending_acceptance": preserved,
    }
    facts = verification.sanitize_evidence_payload(facts, repo_root=repo)
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    receipt = {
        "schema_version": schema_version, "message_type": message_type,
        "delivery_id": delivery_id or f"delivery-{project_id}-{digest[:16]}",
        "project_id": project_id, "task_id": task_id, "reply_to": reply_to,
        "delivery_status": _delivery_status(facts, task_id is not None),
        "content_sha256": digest, "objective_facts": facts, **verification_fields,
    }
    if schema_version == 2:
        receipt.update(
            message_id=message_id.strip() if isinstance(message_id, str) and message_id.strip() else f"vl-{project_id}-{digest[:16]}",
            sender=sender.strip(),
            recipient=recipient.strip(),
            role=role.strip(),
            reply_required=reply_required,
        )
        if reassignment_id is not None:
            receipt["reassignment_id"] = reassignment_id.strip()
    if semantic_notes is not None:
        notes = {"notes": semantic_notes} if isinstance(semantic_notes, str) else {
            key: deepcopy(semantic_notes[key]) for key in ("summary", "known_limitations", "next_actions", "notes")
            if key in semantic_notes
        }
        receipt["semantic_analysis"] = {"origin": "agent_or_human_supplied", **notes}
    return verification.sanitize_evidence_payload(receipt, repo_root=repo)


def _cell(value) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return escape(" ".join(str(value).splitlines())).translate(str.maketrans({
        "|": "&#124;", "`": "&#96;", "[": "&#91;", "]": "&#93;", "\\": "&#92;",
        "*": "&#42;", "~": "&#126;", "@": "&#64;",
    }))


def _row(*values) -> str:
    return "| " + " | ".join(_cell(value) for value in values) + " |"


def render_delivery_markdown(receipt: dict) -> str:
    """生成可附到 GitHub Issue 的协议块和交付摘要。"""
    facts = receipt["objective_facts"]
    git, published = facts["git"], facts["publication"]
    header = _fields(receipt, ("schema_version", "message_type"))
    if receipt.get("schema_version") == 2:
        header.update(_fields(receipt, ("message_id", "sender", "recipient", "role")))
    header.update(_fields(receipt, ("delivery_id", "project_id")))
    if receipt.get("task_id") is not None:
        header["task_id"] = receipt["task_id"]
    header.update(_fields(git, ("candidate_commit", "frozen_source_commit", "branch")))
    header.update(remote_sha=published["remote_sha"], status=receipt["delivery_status"])
    if receipt.get("schema_version") == 2:
        header["reply_required"] = receipt["reply_required"]
    if receipt.get("reply_to") is not None:
        header["reply_to"] = receipt["reply_to"]
    if receipt.get("reassignment_id") is not None:
        header["reassignment_id"] = receipt["reassignment_id"]
    header["objective_sha256"] = receipt["content_sha256"]
    lines = ["```yaml", *(f"{key}: {json.dumps(value)}" for key, value in header.items()), "```", "",
             "### 验证范围与回归积压", "",
             f"- 验证范围 {_cell(receipt.get('verification_scope'))}，"
             f"全量回归状态 {_cell(receipt.get('full_regression_status'))}",
             f"- 回归积压 {_cell(json.dumps(receipt.get('regression_backlog_summary', {}), ensure_ascii=False))}", "",
             "### Git 与发布核验", "",
             f"- 分支 {_cell(git['branch'])}，候选 SHA {_cell(git['candidate_commit'])}，"
             f"冻结源码 SHA {_cell(git['frozen_source_commit'])}",
             f"- 远端 SHA {_cell(published['remote_sha'])}，发布状态 {_cell(published['status'])}，"
             f"发布已核验 {_cell(published['publication_verified'])}，发布分支 {_cell(published['branch'])}",
             f"- 源码干净 {_cell(git['source_clean'])}，工作树干净 {_cell(git['clean'])}", "",
             "### 任务状态与审核摘要", "",
             f"项目状态 {_cell(facts['project']['status'])}，共 {facts['project']['total_tasks']} 项任务。", "",
             "| 任务 | 执行 | 验收 | 集成 | 资源 | 节点 | 剩余 | 审核（审核人 / 轮次） | 开放 / 阻塞 / 已解决 | 历史 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for task in facts["tasks"]:
        review = task["review"]
        nodes = task["nodes"]
        lines.append(_row(
            f"{task['project_id']}/{task['task_id']}", task["execution"]["status"], task["acceptance"]["verdict"],
            task["integration"]["status"], task["resources"]["status"], f"{nodes['completed']}/{nodes['total']}",
            task["remaining_count"],
            " / ".join(str(review.get(key) or "unknown") for key in ("verdict", "reviewer", "review_round")),
            " / ".join(str(review[key]) if review.get(key) is not None else "unknown" for key in (
                "open_findings_count", "open_blocking_count", "resolved_findings_count",
            )), review["history_status"],
        ))
    lines.extend(["", "### 受控验证回执", "",
                  "| 任务 / 运行 | 层级 / 执行器 | 系统 / Python | passed | failed | errors | skipped | total |"
                  " 信任等级 | Verilator | UVM | 证据 |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
    limitations = []
    for task in facts["tasks"]:
        identity = f"{task['project_id']}/{task['task_id']}"
        limitations.extend((identity, item) for item in task["review"]["limitations"] + task["limitations"])
        for run in task["verification_runs"]:
            environment = f"{run.get('system') or run.get('os_name') or 'unknown'} / {run.get('python_version') or 'unknown'}"
            uvm = _cell(run.get("uvm_home_configured"))
            if run.get("uvm_skipped_warning"):
                uvm += "（未配置，有跳过项）"
            row = _row(
                f"{identity} / {run.get('run_id') or 'unknown'}",
                f"{run.get('tier') or 'unknown'} / {run.get('runner_kind') or 'unknown'}",
                environment, *(run.get(key) for key in _COUNTS), run["trust_level"],
                run.get("verilator_version") or run.get("verilator_available"), uvm,
            )
            rel = run["receipt_path"]
            lines.append(f"{row} [{_cell(rel)}]({quote(rel, safe='/')}) |")
    lines.extend(["", "### Agent 用量与预算", "",
                  "| 范围 | 调用 | 总 Token | 成本 USD | 限额 |", "| --- | --- | --- | --- | --- |"])
    budget_facts = facts["budget"]
    for scope, label in (("project", "项目"), ("task", "任务")):
        usage = budget_facts.get(f"{scope}_usage")
        if usage is not None:
            lines.append(_row(label, usage["calls"], usage["total_tokens"], usage["cost_usd"],
                              budget_facts[f"{scope}_limits"] or "未设限"))
    for violation in budget_facts["violations"]:
        lines.append(f"- {_cell(violation)}")
    lines.extend(["", "### 保留的历史待验收与已知限制", ""])
    for task in facts["preserved_pending_acceptance"]:
        lines.append(f"- {_cell(task['project_id'])}/{_cell(task['task_id'])} · pending_acceptance（只读保留）")
    lines.extend(f"- {_cell(identity)} · {_cell(item)}" for identity, item in limitations)
    if not facts["preserved_pending_acceptance"] and not limitations:
        lines.append("- 无记录")
    if "semantic_analysis" in receipt:
        lines.extend(["", "### 语义分析（人工或 Agent 补充说明）", ""])
        notes = receipt["semantic_analysis"]
        for key, label in (("summary", "摘要"), ("known_limitations", "已知限制"),
                           ("next_actions", "后续行动"), ("notes", "备注")):
            if key in notes:
                items = notes[key] if isinstance(notes[key], list) else [notes[key]]
                lines.extend(f"- {label} · {_cell(item)}" for item in items)
    return "\n".join(lines) + "\n"


def write_delivery_receipt(
    repo, project_id: str, *, task_id: str | None = None, write_markdown: bool = True, **kwargs,
) -> dict:
    """原子写入交付回执文件，并返回结构化内容和路径。"""
    receipt = build_delivery_receipt(repo, project_id, task_id=task_id, **kwargs)
    directory = storage.managed_project_dir(repo, project_id)
    if task_id is not None:
        directory = storage.safe_path(directory, f"tasks/{storage._id(task_id)}")
    json_path = storage.safe_path(directory, "evidence/delivery-receipt.json")
    markdown_path = storage.safe_path(directory, "evidence/delivery-receipt.md") if write_markdown else None
    markdown = render_delivery_markdown(receipt) if write_markdown else None
    json_path.parent.mkdir(exist_ok=True)
    storage.write_doc(json_path, receipt)
    if markdown_path is not None:
        storage.write_text(markdown_path, markdown)
    return {"receipt": receipt, "json_path": json_path, "markdown_path": markdown_path, "markdown": markdown}
