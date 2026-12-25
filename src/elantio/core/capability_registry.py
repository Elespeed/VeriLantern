"""从托管任务和可核验证据派生能力索引。"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
import hashlib
import json
from pathlib import Path
from typing import Any

from . import paths as layout
from . import lifecycle, review_protocol, scheduler, state_aggregator, storage, verification


CAPABILITIES_DEF_REL = ".elantio/capabilities.yaml"
CAPABILITIES_INDEX_REL = ".elantio/capabilities.json"
_CACHE_ATTESTATION_REL = ".elantio/local/capabilities-cache.json"
_LOCK_REL = ".elantio/local/capabilities.lock"
_REQUIRED = {"title", "domain", "summary"}
_LIST_FIELDS = {"entry_points", "tasks", "depends_on"}
_SCOPE_FIELDS = (*scheduler.SCOPED_SOURCE_KEYS, "missing_paths", "invalid_paths")
_TRUSTED = {
    review_protocol.TRUST_LOCAL_LEDGER_VERIFIED,
    review_protocol.TRUST_EXTERNAL_ATTESTATION_VERIFIED,
}
_APPROVED = {"pass", "approve_with_limitations"}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n"


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _issue(code: str, **details: Any) -> dict:
    return {"severity": "error", "code": code, **details}


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _cap_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        for part in value.split("/"):
            storage._id(part)
    except ValueError:
        return False
    return True


def _task_ref(value: str) -> bool:
    return value.count("/") == 1 and _cap_id(value)


def _optional_doc(root: Path, rel: str) -> dict:
    path = storage.safe_path(root, rel)
    return storage.read_doc(path) if path.exists() else {}


def _definitions(repo: Path) -> tuple[dict, list[dict]]:
    definitions: dict[str, dict] = {}
    issues: list[dict] = []
    try:
        path = storage.safe_path(repo, layout.read_relative(repo, CAPABILITIES_DEF_REL))
        if not path.exists():
            return definitions, issues
        doc = storage.read_doc(path)
        if (type(doc.get("schema_version")) is not int or doc["schema_version"] != 1
                or set(doc) != {"schema_version", "capabilities"} or not isinstance(doc["capabilities"], list)):
            raise ValueError("需要 schema_version: 1 和 capabilities 列表")
    except (OSError, ValueError) as exc:
        return definitions, [_issue("invalid_definition", path=CAPABILITIES_DEF_REL, message=str(exc))]

    seen = set()
    for position, item in enumerate(doc["capabilities"], 1):
        fields = _mapping(item)
        cid = fields.get("id")
        if not _cap_id(cid):
            issues.append(_issue("invalid_capability_id", position=position))
            continue
        if cid in seen:
            issues.append(_issue("duplicate_capability_id", capability_id=cid))
            continue
        seen.add(cid)
        invalid = set(fields) - (_REQUIRED | _LIST_FIELDS | {"id", "notes"})
        invalid.update(key for key in _REQUIRED
                       if not isinstance(fields.get(key), str) or not fields[key].strip())
        invalid.update(key for key in _LIST_FIELDS & fields.keys() if not _strings(fields[key]))
        if "summary" not in invalid and len(fields["summary"].splitlines()) > 1:
            invalid.add("summary")
        if "notes" in fields and not isinstance(fields["notes"], str):
            invalid.add("notes")
        if invalid:
            issues.append(_issue("invalid_capability_definition", capability_id=cid, fields=sorted(invalid)))
            continue
        definitions[cid] = {
            key: sorted(set(value)) if key in _LIST_FIELDS else value for key, value in fields.items()
        }
    return definitions, issues


def load_capability_definitions(repo: Path | str) -> dict:
    """读取语义定义并返回校验问题；缺少定义文件时返回空列表。"""
    definitions, issues = _definitions(Path(repo).expanduser().resolve(strict=True))
    return {"schema_version": 1, "capabilities": [definitions[key] for key in sorted(definitions)],
            "issues": issues}


def _discover_tasks(repo: Path, issues: list[dict]) -> dict[str, tuple[Path, dict]]:
    tasks = {}
    try:
        if not storage.safe_path(repo, layout.read_relative(repo, ".elantio/managed.yaml")).exists():
            return tasks
        managed = storage.managed_root(repo)
        roots, root_issues = state_aggregator._discover_root_project_rels(managed, repo)
        issues.extend(root_issues)
        manifest = storage.managed_manifest(repo)
    except (OSError, ValueError) as exc:
        issues.append(_issue("invalid_managed_projects", message=str(exc)))
        return tasks

    pending = roots + [Path(rel).parent.as_posix() for rel in manifest["projects"].values()]
    visited = set()
    while pending:
        rel = pending.pop()
        if rel in visited:
            continue
        visited.add(rel)
        try:
            project = storage.safe_path(managed, rel)
            pid = storage._id(project.name)
            if storage.managed_project_dir(repo, pid) != project:
                raise ValueError("工程目录与托管清单不一致")
            children = storage.safe_path(project, "projects")
            if children.is_dir():
                for entry in sorted(children.iterdir()):
                    if entry.name.startswith(".vl-") or not entry.is_dir():
                        continue
                    child_rel = f"{rel}/projects/{entry.name}"
                    try:
                        if storage.safe_path(managed, f"{child_rel}/project.yaml").is_file():
                            pending.append(child_rel)
                    except ValueError as exc:
                        issues.append(_issue("invalid_managed_project", path=child_rel, message=str(exc)))
            directory = storage.safe_path(project, "tasks")
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.name.startswith(".vl-") or not entry.is_dir():
                    continue
                ref = f"{pid}/{entry.name}"
                try:
                    task = storage.safe_path(directory, storage._id(entry.name))
                    tasks[ref] = (task, storage.read_doc(storage.safe_path(task, "task.yaml")))
                except (OSError, ValueError) as exc:
                    issues.append(_issue("invalid_task_definition", task_ref=ref, message=str(exc)))
        except (OSError, ValueError) as exc:
            issues.append(_issue("invalid_managed_project", path=rel, message=str(exc)))
    return tasks


def _associate(definitions: dict, tasks: dict, issues: list[dict]) -> dict[str, set[str]]:
    links = defaultdict(set)
    for ref, (_, doc) in tasks.items():
        ids = []
        for field in ("capability_id", "capability_ids"):
            if field not in doc:
                continue
            value = doc[field]
            if field == "capability_id":
                value = [value]
            if not _strings(value) or not all(_cap_id(item) for item in value):
                issues.append(_issue("invalid_task_capability", task_ref=ref, field=field))
                if not isinstance(value, list):
                    continue
            ids.extend(item for item in value if _cap_id(item))
        for cid in ids:
            links[cid].add(ref)
    for cid, definition in definitions.items():
        links[cid]
        for ref in definition.get("tasks", []):
            if _task_ref(ref) and ref in tasks:
                links[cid].add(ref)
            else:
                issues.append(_issue("dangling_task_ref", capability_id=cid, task_ref=ref))
    for cid, definition in definitions.items():
        for dependency in definition.get("depends_on", []):
            if dependency not in links:
                issues.append(_issue("dangling_capability_ref", capability_id=cid, depends_on=dependency))
    return links


def _receipt_entries(collected: dict) -> list[dict]:
    entries = _mapping(collected.get("tests")).get("execution_receipts")
    return [_mapping(entry) for entry in entries] if isinstance(entries, list) else []


def _safe_optional(root: Path, rel: str) -> dict:
    try:
        return _optional_doc(root, rel)
    except (OSError, ValueError):
        return {}


def _receipt_inputs(repo: Path, rel: str, *, include_proof: bool = True) -> tuple[dict, bool]:
    """记录验证器实际读取的回执、产物、账本和证明。"""
    receipt = _safe_optional(repo, rel)
    paths = {rel}
    for artifact in _mapping(receipt.get("artifacts")).values():
        path = _mapping(artifact).get("path")
        if isinstance(path, str):
            paths.add(path)
    run_id = receipt.get("run_id")
    if isinstance(run_id, str):
        try:
            paths.add(review_protocol._ledger_path(repo, run_id).relative_to(repo).as_posix())
        except ValueError:
            pass
    external = False
    peer = {}
    if include_proof and Path(rel).name:
        proof_path = Path(rel).with_name("attestation.json").as_posix()
        paths.add(proof_path)
        proof = _safe_optional(repo, proof_path) or _mapping(receipt.get("external_proof"))
        source = proof.get("source_ref")
        if isinstance(source, str):
            if proof.get("proof_kind") == "ci_workflow_run":
                external = True
            else:
                try:
                    ledger = review_protocol._ledger_path(repo, source).relative_to(repo).as_posix()
                    paths.add(ledger)
                    peer_path = _safe_optional(repo, ledger).get("receipt_path")
                    if isinstance(peer_path, str) and peer_path:
                        peer, _ = _receipt_inputs(repo, peer_path, include_proof=False)
                except ValueError:
                    pass
    return {**peer, **{path: scheduler._file_digest(repo, path) for path in sorted(paths)}}, external


def _task_inputs(repo: Path, ref: str, task: Path, workspace: Path | str | None,
                 git: dict) -> tuple[dict, bool]:
    """为增量构建读取轻量输入，并延迟执行回执验证。"""
    managed = storage.managed_root(repo)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    rel = task.relative_to(managed).as_posix()
    collected = _safe_optional(task, "evidence/collected.json")
    evidence = {}
    external = False
    for entry in _receipt_entries(collected):
        path = entry.get("path")
        if isinstance(path, str) and path:
            inputs, remote = _receipt_inputs(repo, path)
            evidence.update(inputs)
            external |= remote
    runtime_config = {}
    binding = _safe_optional(task, "binding.json")
    runtime = _mapping(binding.get("runtime"))
    if ws and ws.is_dir() and runtime:
        try:
            rp = storage._id(runtime.get("project_id"))
            rt = storage._id(runtime.get("task_id"))
            runtime_config = {
                key: scheduler._file_digest(ws, key)
                for key in (".vl-workspace-id", f"config/python/{rp}/{rt}.json")
            }
        except ValueError:
            pass
    history = {}
    try:
        pid, tid = ref.split("/")
        history = review_protocol.read_review_history(repo, pid, tid)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    summary = _mapping(history.get("summary"))
    evidence_hashes = _mapping(summary.get("evidence_sha256"))
    inputs = {
        "task_version": scheduler._task_version_fingerprint(managed, rel, repo_root=repo, workspace=ws),
        "git": git,
        "state": scheduler._file_digest(task, "state.json"),
        "evidence": {name: scheduler._file_digest(task, name) for name in (
            "evidence/collected.json", "evidence/review.json",
            f"evidence/{review_protocol.REVIEW_HISTORY_FILENAME}", "evidence/publication.json",
        )},
        "history": history,
        "review_evidence": {name: scheduler._file_digest(task, name) for name in evidence_hashes},
        "execution": evidence,
        "runtime_config": runtime_config,
        "publication": scheduler._file_digest(task, "publication.json"),
    }
    return inputs, external


def _count(tests: dict, key: str) -> int:
    value = tests.get(key)
    return value if type(value) is int and value > 0 else 0


def _test_evidence(repo: Path, ref: str, collected: dict, runtime_tests: list[str]) -> dict:
    """先校验原始产物和任务归属，再采信运行环境及结果。"""
    pid, tid = ref.split("/")
    aggregate = _mapping(collected.get("tests"))
    snapshot = _mapping(collected.get("git")).get("source_snapshot_sha256")
    failed = bool(_count(aggregate, "failed") or _count(aggregate, "errors"))
    skipped = _count(aggregate, "skipped")
    passed = _count(aggregate, "passed")
    trusted_pass = portable = verilator = uvm = False
    os_names = set()
    notes = set()
    junit_results = []
    all_passes_trusted = True
    for entry in _receipt_entries(collected):
        path = entry.get("path")
        try:
            if not isinstance(path, str) or not path:
                raise ValueError("执行回执路径缺失")
            receipt_path = storage.safe_path(repo, path)
            raw = receipt_path.read_bytes()
            receipt = storage.parse_doc_bytes(raw, ".json", str(receipt_path))
            run = verification.verify_execution_receipt(
                repo, path, expected_project_id=pid, expected_snapshot=snapshot,
                require_passed=False, require_local_ledger=False,
            )
            # 允许同项目冻结源码上的 L3_full 回执被子任务按覆盖映射复用（与 lifecycle._verify_collected_evidence_chain 一致）
            same_task_or_l3 = (run.get("task_id") in (tid, None)) or (run.get("tier") == "L3_full")
            if (run.get("valid") is not True or not same_task_or_l3
                    or run.get("evidence_origin") != verification.EVIDENCE_ORIGIN_ENGINE
                    or run.get("receipt_sha256") != entry.get("sha256")
                    or hashlib.sha256(raw).hexdigest() != run["receipt_sha256"]):
                raise ValueError("执行回执与证据链不一致")
            trust = review_protocol.evaluate_receipt_trust(
                repo, receipt_path, receipt, local_ledger_verified=run["local_ledger_verified"],
            )["trust_level"]
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            all_passes_trusted = False
            continue
        tests = _mapping(run.get("tests"))
        failed |= bool(_count(tests, "failed") or _count(tests, "errors"))
        skipped += _count(tests, "skipped")
        passed += _count(tests, "passed")
        portable |= trust == review_protocol.TRUST_UNVERIFIED_PORTABLE_CLAIM
        all_passes_trusted &= trust in _TRUSTED and run.get("passed") is True
        if trust in _TRUSTED and run.get("passed") is True:
            trusted_pass = True
            if run.get("parsed_junit") is not None:
                junit_results.append(run["parsed_junit"])
            environment = _mapping(run.get("environment"))
            os_name = environment.get("os_name")
            if os_name in ("windows", "nt"):
                os_names.add("windows")
            elif os_name == "posix":
                os_names.add("posix")
            verilator |= run.get("runner_kind") == "verilator"
            uvm |= environment.get("uvm_home_configured") is True
        if _count(tests, "skipped"):
            notes.add(f"{ref}: {Path(path).name} 跳过 {_count(tests, 'skipped')} 项")
    if skipped and not notes:
        notes.add(f"{ref}: 跳过 {skipped} 项")
    return {
        "failed": failed, "skipped": skipped > 0, "passed": passed > 0,
        "portable": portable, "trusted_pass": trusted_pass,
        "all_passes_trusted": (all_passes_trusted and trusted_pass and (
            not runtime_tests or verification.check_aggregated_coverage(junit_results, runtime_tests)["all_covered"]
        )),
        "verified_os": sorted(os_names), "verilator_verified": verilator,
        "uvm_home_configured": uvm, "skipped_notes": sorted(notes),
    }


def _review_verdict(summary: dict) -> str:
    verdict = summary.get("verdict")
    if verdict == "fail":
        return "fail"
    blocking = summary.get("open_blocking_count")
    findings = summary.get("findings")
    if ((type(blocking) is int and blocking > 0)
            or (isinstance(findings, list) and any(
                _mapping(item).get("severity") in ("blocking", "major")
                and _mapping(item).get("status", "open") == "open" for item in findings
            ))):
        return "change_requested"
    if verdict == "approve":
        return "pass"
    return verdict if verdict in ("pass", "approve_with_limitations", "change_requested") else "unknown"


def _history_binding(repo: Path, ref: str, task: Path, collected: dict,
                     review: dict, git: dict) -> bool:
    """校验新版历史摘要的候选对象、交付演化链和证据哈希。"""
    pid, tid = ref.split("/")
    snapshot = git["source_snapshot_sha256"]
    head = git["candidate_commit"]
    hashes = _mapping(review.get("evidence_sha256"))
    if "evidence/collected.json" not in hashes:
        return False
    for rel, expected in hashes.items():
        if lifecycle._sha_file(storage.safe_path(task, rel)) != expected:
            return False
    commits = []
    for receipt in (collected, review):
        bound_git = _mapping(receipt.get("git"))
        commit = bound_git.get("candidate_commit")
        if not isinstance(commit, str) or not commit or bound_git.get("source_clean") is not True:
            return False
        actual = lifecycle._source_snapshot_for_commit(repo, commit)
        if (actual["commit"] != commit or actual["tree"] != bound_git.get("candidate_tree")
                or actual["source_snapshot_sha256"] != snapshot
                or bound_git.get("source_snapshot_sha256") != snapshot):
            return False
        commits.append(commit)
    col_commit, rev_commit = commits
    if lifecycle._git_run(repo, "merge-base", "--is-ancestor", rev_commit, head)[0] != 0:
        return False
    lifecycle._verify_delivery_only_commit_pair(repo, col_commit, rev_commit, snapshot)
    lifecycle._verify_delivery_only_commit_pair(repo, rev_commit, head, snapshot)
    chain = lifecycle._verify_collected_evidence_chain(
        repo, pid, tid, collected, expected_snapshot=snapshot, expected_commit=col_commit,
        require_local_ledger=False,
    )
    return chain.get("valid") is True


def _snapshot_drift(repo: Path, collected: dict, review: dict, git: dict) -> bool:
    for receipt in (collected, review):
        snapshot = _mapping(receipt.get("git")).get("source_snapshot_sha256")
        if snapshot and git["source_snapshot_sha256"] and (
            snapshot != git["source_snapshot_sha256"] or git["dirty_source_paths"]
        ):
            return True
    hashes = _mapping(collected.get("scoped_source_sha256"))
    commit = _mapping(collected.get("git")).get("candidate_commit")
    if hashes and isinstance(commit, str) and _mapping(collected.get("git")).get("source_clean") is True:
        changes = scheduler._git_source_drift(repo, set(hashes), commit)
        if changes is not None:
            return bool(changes)
    return any(scheduler._file_digest(repo, rel) != digest for rel, digest in hashes.items())


def _integration(task: Path, state: dict) -> str:
    integration = state.get("integration")
    status = _mapping(integration).get("status") if isinstance(integration, dict) else integration
    if status == "merged":
        return "merged"
    for rel in ("evidence/publication.json", "publication.json"):
        publication = _safe_optional(task, rel)
        if publication.get("publication_verified") is True or publication.get("status") == "published":
            return "published"
    if status == "published":
        return "published"
    return "unmerged" if status in ("unmerged", "pending", "not_merged") else "unknown"


def _task_evidence(repo: Path, ref: str, task: Path, git: dict, workspace, issues: list[dict]) -> dict:
    pid, tid = ref.split("/")
    scope = {}
    try:
        scope = scheduler.resolve_task_scope(repo, pid, tid, workspace=workspace)
    except (OSError, ValueError) as exc:
        scope["invalid_paths"] = ["task.yaml"]
        issues.append(_issue("invalid_task_scope", task_ref=ref, message=str(exc)))
    for field in ("invalid_paths", "missing_paths"):
        for path in scope.get(field, []):
            issues.append(_issue(field.removesuffix("s"), task_ref=ref, path=path))

    docs = {}
    for rel in ("state.json", "evidence/collected.json"):
        try:
            docs[rel] = _optional_doc(task, rel)
        except (OSError, ValueError) as exc:
            docs[rel] = {}
            issues.append(_issue("invalid_task_evidence", task_ref=ref, path=rel, message=str(exc)))
    state = docs["state.json"]
    collected = docs["evidence/collected.json"]
    history = {}
    try:
        history = review_protocol.read_review_history(repo, pid, tid)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        issues.append(_issue("invalid_review_history", task_ref=ref, message=str(exc)))
    summary = _mapping(history.get("summary"))
    review = _review_verdict(summary)
    drifted = state.get("source_drifted") is True or _snapshot_drift(repo, collected, summary, git)
    if not drifted and state.get("status") == "completed":
        managed = storage.managed_root(repo)
        ws = Path(workspace).expanduser().resolve() if workspace else None
        drifted = bool(scheduler.detect_task_source_drift(
            repo, managed, task.relative_to(managed).as_posix(), workspace=ws,
        ))
    version = "drifted" if drifted else "unknown"
    runtime = scope.get("runtime_paths", {})
    tests = _test_evidence(repo, ref, collected, runtime.get("tests", []))
    if not drifted and collected and summary and review in _APPROVED:
        try:
            if history.get("events"):
                if git["status_ok"] and git["candidate_commit"] and _history_binding(
                    repo, ref, task, collected, summary, git,
                ):
                    version = "bound"
            else:
                binding = lifecycle.verify_candidate_binding(
                    repo, pid, tid, allow_legacy=True, require_local_ledger=False,
                    require_clean_worktree=False,
                )
                if binding.get("legacy"):
                    version = "legacy"
                elif binding.get("valid") and git["status_ok"] and not git["dirty_source_paths"]:
                    version = "bound"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    tests["trusted_binding"] = version == "bound" and tests["all_passes_trusted"]
    categories = {**scope.get("categories", {})}
    for key, runtime_key in (("implementation_files", "implementation"), ("test_files", "tests")):
        categories[key] = sorted(set(categories.get(key, [])) | set(runtime.get(runtime_key, [])))
    return {
        "scope": {**categories, **{key: scope.get(key, []) for key in ("invalid_paths", "missing_paths")}},
        "status": state.get("status"), "review": review, "version_binding": version,
        "source_drifted": drifted,
        "stale": (drifted or state.get("stale") is True or state.get("status") == "stale"
                  or _mapping(collected.get("tests")).get("stale_for_candidate_commit") is True),
        "tests": tests, "integration": _integration(task, state), "has_evidence": bool(collected or summary),
    }


def _test_coverage(tasks: list[dict], scope: dict, verified_os: list[str]) -> str:
    tests = [task["tests"] for task in tasks]
    if any(run["failed"] for run in tests):
        return "failed"
    if any(run["trusted_pass"] for run in tests):
        return "verified_dual_env" if len(verified_os) == 2 else "verified_single_env"
    if any(run["skipped"] for run in tests) and not any(run["passed"] for run in tests):
        return "skipped_only"
    if any(run["portable"] for run in tests):
        return "unverified_portable"
    if scope["test_files"]:
        return "declared_unverified"
    return "unknown" if any(task["has_evidence"] for task in tasks) else "missing"


def _capability(cid: str, definition: dict, refs: list[str], tasks: list[dict]) -> dict:
    scope = {key: sorted({path for task in tasks for path in task["scope"].get(key, [])})
             for key in _SCOPE_FIELDS}
    bad_paths = bool(scope["invalid_paths"] or scope["missing_paths"])
    has_source = any(scope[key] for key in scheduler.SCOPED_SOURCE_KEYS)
    drifted = any(task["source_drifted"] for task in tasks)
    source = "missing" if bad_paths else "drifted" if drifted else "present" if has_source else "unmapped"
    interface = ("declared" if scope["interface_files"] or definition.get("entry_points")
                 else "missing" if tasks else "unmapped")
    tests = [task["tests"] for task in tasks]
    verified_os = sorted({name for run in tests for name in run["verified_os"]})
    coverage = _test_coverage(tasks, scope, verified_os)
    bindings = {task["version_binding"] for task in tasks}
    binding = next((value for value in ("drifted", "legacy", "unknown", "bound") if value in bindings),
                   "unknown")
    reviews = {task["review"] for task in tasks}
    review = next((value for value in ("fail", "change_requested", "unknown", "approve_with_limitations", "pass")
                   if value in reviews), "unknown")
    statuses = {task["integration"] for task in tasks}
    integration = next((status for status in ("unmerged", "unknown", "published", "merged")
                        if status in statuses), "unknown")
    freshness = ("stale" if any(task["stale"] for task in tasks)
                 else "fresh" if binding == "bound" else "unknown")
    if bad_paths or coverage == "failed" or review in ("fail", "change_requested"):
        readiness = "blocked"
    elif freshness == "stale" or binding == "drifted":
        readiness = "stale"
    elif (source == "present" and freshness == "fresh" and review in _APPROVED
          and all(run["trusted_binding"] for run in tests)
          and all(task["review"] in _APPROVED for task in tasks)):
        readiness = "verified"
    elif (coverage not in ("missing", "unknown") or binding == "legacy"
          or any(task["has_evidence"] or task["status"] == "pending_acceptance" for task in tasks)):
        readiness = "partial"
    else:
        readiness = "planned" if all(task["status"] in ("draft", "planned") for task in tasks) else "unknown"
    return {
        "title": cid, "domain": "unknown", "summary": "", **definition,
        "id": cid, "tasks": refs, **scope, "readiness": readiness,
        "dimensions": {
            "source": source, "interface": interface, "test_coverage": coverage,
            "version_binding": binding, "freshness": freshness, "review": review,
            "integration": integration,
            "environment": {
                "verified_os": verified_os,
                "verilator_verified": any(run["verilator_verified"] for run in tests),
                "uvm_home_configured": any(run["uvm_home_configured"] for run in tests),
                "skipped_notes": sorted({note for run in tests for note in run["skipped_notes"]}),
            },
        },
    }


def _local_cache_path(repo: Path) -> Path | None:
    # 强制加入 Git 的文件不再属于本地信任边界。
    rc, staged = lifecycle._git_run_raw(repo, "ls-files", "--cached", "--", f":(icase){_CACHE_ATTESTATION_REL}")
    _, committed = lifecycle._git_run_raw(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", layout.metadata_dir(repo))
    if rc != 0 or staged or _CACHE_ATTESTATION_REL.casefold() in committed.casefold().splitlines():
        return None
    return storage.safe_path(repo, layout.read_relative(repo, _CACHE_ATTESTATION_REL))


def _cache_attestation(index: dict, raw: bytes) -> dict:
    return {"source_fingerprint": index["source_fingerprint"], "index_sha256": hashlib.sha256(raw).hexdigest()}


def _read_index(repo: Path, *, require_attestation: bool = False) -> tuple[dict, dict | None]:
    try:
        path = storage.safe_path(repo, layout.read_relative(repo, CAPABILITIES_INDEX_REL))
        if not path.exists():
            return {}, _issue("missing_index", path=CAPABILITIES_INDEX_REL)
        raw = path.read_bytes()
        index = storage.parse_doc_bytes(raw, path.suffix, str(path))
        payload = {key: value for key, value in index.items() if key != "source_fingerprint"}
        if (type(index.get("schema_version")) is not int or index["schema_version"] != 1
                or not isinstance(index.get("definition_fingerprint"), str)
                or not isinstance(index.get("task_fingerprints"), dict)
                or not isinstance(index.get("capabilities"), list)
                or not isinstance(index.get("issues"), list)
                or not all(isinstance(item, dict) and _cap_id(item.get("id"))
                           and _strings(item.get("tasks")) and isinstance(item.get("dimensions"), dict)
                           and isinstance(item.get("readiness"), str) for item in index["capabilities"])
                or not all(isinstance(item, dict) for item in index["issues"])
                or _digest(payload) != index.get("source_fingerprint")):
            raise ValueError("能力索引结构或指纹无效")
        if require_attestation:
            cache = _local_cache_path(repo)
            if cache is None or not cache.is_file() or storage.read_doc(cache) != _cache_attestation(index, raw):
                return {}, _issue("unattested_index", path=CAPABILITIES_INDEX_REL)
    except (OSError, ValueError) as exc:
        return {}, _issue("corrupted_index", path=CAPABILITIES_INDEX_REL, message=str(exc))
    return index, None


def _registry_inputs(repo: Path, workspace):
    definitions, issues = _definitions(repo)
    definition_fingerprint = _digest([definitions, issues])
    tasks = _discover_tasks(repo, issues)
    links = _associate(definitions, tasks, issues)
    linked = sorted(set().union(*links.values())) if links else []
    git = {}
    if linked:
        git_info = lifecycle._git_info(repo)
        git = {key: git_info[key] for key in ("candidate_commit", "source_snapshot_sha256", "status_ok")}
        # 派生文件的写入不改变它所描述的候选源码。
        git["dirty_source_paths"] = [path for path in git_info["dirty_source_paths"]
                                     if path != CAPABILITIES_INDEX_REL]
    fingerprints = {}
    external = set()
    for ref in linked:
        try:
            inputs, remote = _task_inputs(repo, ref, tasks[ref][0], workspace, git)
            fingerprints[ref] = _digest(inputs)
            if remote:
                external.add(ref)
        except (OSError, ValueError, TypeError) as exc:
            external.add(ref)
            issues.append(_issue("invalid_task_inputs", task_ref=ref, message=str(exc)))
    return definitions, issues, definition_fingerprint, tasks, links, linked, git, fingerprints, external


def _build(repo: Path, workspace, prior: dict | None = None,
           affected: set[str] | None = None) -> dict:
    definitions, issues, definition_fingerprint, tasks, links, linked, git, fingerprints, external = (
        _registry_inputs(repo, workspace)
    )

    old_caps = {}
    old_fingerprints = {}
    old_issues = defaultdict(list)
    if prior and prior["definition_fingerprint"] == definition_fingerprint:
        old_caps = {cap["id"]: cap for cap in prior["capabilities"]}
        old_fingerprints = prior["task_fingerprints"]
        for issue in prior["issues"]:
            if issue.get("code") in (
                "invalid_task_scope", "invalid_path", "missing_path", "invalid_task_evidence",
                "invalid_review_history",
            ):
                old_issues[issue.get("task_ref")].append(issue)
    changed = (affected or set()) | external | {
        ref for ref in linked if fingerprints.get(ref) != old_fingerprints.get(ref)
    }
    capabilities = []
    results = {}
    reused_refs = set()
    for cid, refs in sorted(links.items()):
        previous = old_caps.get(cid)
        task_refs = sorted(refs)
        if previous and previous["tasks"] == task_refs and not changed.intersection(refs):
            capabilities.append(previous)
            reused_refs.update(refs)
            continue
        for ref in task_refs:
            if ref not in results:
                results[ref] = _task_evidence(repo, ref, tasks[ref][0], git, workspace, issues)
        capabilities.append(_capability(cid, definitions.get(cid, {}), task_refs,
                                        [results[ref] for ref in task_refs]))
    for ref in sorted(reused_refs - results.keys()):
        issues.extend(old_issues[ref])
    payload = {
        "schema_version": 1, "definition_fingerprint": definition_fingerprint,
        "task_fingerprints": fingerprints, "capabilities": capabilities,
        "issues": sorted(issues, key=_canonical),
    }
    return {**payload, "source_fingerprint": _digest(payload)}


def build_capability_index(repo: Path | str, *, workspace: Path | str | None = None) -> dict:
    """只读构建完整能力索引。"""
    return _build(Path(repo).expanduser().resolve(strict=True), workspace)


def _update(repo: Path, build: Callable[[], dict], write: bool) -> dict:
    if not write:
        return {**build(), "written": False}
    layout.require_writable(repo)
    lock = storage.safe_path(repo, _LOCK_REL)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with storage.file_lock_retry(lock):
        result = build()
        path = storage.safe_path(repo, CAPABILITIES_INDEX_REL)
        contents = _canonical(result)
        raw = contents.encode("utf-8")
        written = not path.exists() or path.read_bytes() != raw
        if written:
            storage.write_text(path, contents)
        cache = _local_cache_path(repo)
        if cache is not None:
            attestation = _canonical(_cache_attestation(result, raw))
            if not cache.exists() or cache.read_bytes() != attestation.encode("utf-8"):
                storage.write_text(cache, attestation)
        return {**result, "written": written}


def rebuild_capability_index(repo: Path | str, *, workspace: Path | str | None = None,
                             write: bool = True) -> dict:
    """完整重建索引，只有持久化内容变化时才原子写入。"""
    root = Path(repo).expanduser().resolve(strict=True)
    return _update(root, lambda: _build(root, workspace), write)


def refresh_capability_index(repo: Path | str, *, affected_tasks: list[tuple[str, str]] | None = None,
                             workspace: Path | str | None = None, write: bool = True) -> dict:
    """重验输入变化或显式标记的能力，并复用其余缓存条目。"""
    root = Path(repo).expanduser().resolve(strict=True)

    def build() -> dict:
        if affected_tasks is None:
            return _build(root, workspace)
        affected = {f"{storage._id(pid)}/{storage._id(tid)}" for pid, tid in affected_tasks}
        prior, _ = _read_index(root, require_attestation=True)
        return _build(root, workspace, prior, affected)

    return _update(root, build, write)


def check_capability_registry(repo: Path | str, *, workspace: Path | str | None = None) -> dict:
    """报告定义问题、索引缺失或损坏，以及索引与真实输入的偏差。"""
    root = Path(repo).expanduser().resolve(strict=True)
    expected = _build(root, workspace)
    stored, index_issue = _read_index(root)
    issues = list(expected["issues"])
    stale = stored != expected
    if (index_issue and index_issue["code"] == "missing_index" and not expected["capabilities"] and not issues
            and not storage.safe_path(root, layout.read_relative(root, CAPABILITIES_DEF_REL)).exists()):
        stale = False
    elif index_issue:
        issues.append(index_issue)
    elif stale:
        issues.append(_issue("stale_index", path=CAPABILITIES_INDEX_REL))
    capabilities = expected["capabilities"]
    return {
        "healthy": not issues, "stale": stale, "issues": issues,
        "capability_count": len(capabilities),
        "readiness_counts": dict(sorted(Counter(cap["readiness"] for cap in capabilities).items())),
    }


def query_capabilities(repo: Path | str, *, capability_id: str | None = None,
                       domain: str | None = None, task_ref: str | None = None,
                       readiness: str | None = None, search: str | None = None,
                       use_index: bool = True, workspace: Path | str | None = None) -> dict:
    """按能力、领域、任务、就绪度或文本筛选能力。"""
    root = Path(repo).expanduser().resolve(strict=True)
    index, _ = _read_index(root, require_attestation=True) if use_index else ({}, None)
    if index:
        _, issues, definition_fingerprint, _, _, _, _, fingerprints, external = _registry_inputs(root, workspace)
        if (index["definition_fingerprint"] != definition_fingerprint
                or index["task_fingerprints"] != fingerprints
                or external or any(issue not in index["issues"] for issue in issues)):
            index = {}
    source = "index" if index else "live"
    index = index or build_capability_index(root, workspace=workspace)
    capabilities = []
    for cap in index["capabilities"]:
        if any(value is not None and cap[field] != value for field, value in (
            ("id", capability_id), ("domain", domain), ("readiness", readiness),
        )):
            continue
        if task_ref is not None and task_ref not in cap["tasks"]:
            continue
        if search is not None and search.casefold() not in " ".join(
            [cap["id"], cap["title"], cap["summary"], cap.get("notes", ""), *cap.get("entry_points", [])]
        ).casefold():
            continue
        capabilities.append(cap)
    return {"source": source, "capabilities": capabilities, "capability_count": len(capabilities),
            "cache_valid": source == "index", "cache_revalidated": use_index and source == "live",
            "issues": index["issues"], "source_fingerprint": index["source_fingerprint"]}


def format_capability_text(result: dict) -> str:
    """以紧凑表格展示能力状态和关联任务。"""
    capabilities = result.get("capabilities", [])
    lines = [f"能力 {result.get('capability_count', len(capabilities))} 项"]
    if capabilities:
        lines.append("ID\t领域\t就绪度\t测试\t任务")
        lines.extend(f"{cap['id']}\t{cap['domain']}\t{cap['readiness']}\t"
                     f"{cap['dimensions']['test_coverage']}\t{','.join(cap['tasks']) or '-'}"
                     for cap in capabilities)
    if result.get("issues"):
        lines.append("问题 " + ", ".join(sorted({issue["code"] for issue in result["issues"]})))
    return "\n".join(lines)
