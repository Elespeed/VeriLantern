"""审核事件、派生回执和跨机器运行证据的核验。"""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from . import lifecycle, paths as layout, storage, verification

REVIEW_HISTORY_FILENAME = "review-history.jsonl"
REVIEW_SUMMARY_FILENAME = "review.json"
REVIEW_HISTORY_PROTOCOL = "review_history_v1"
VALID_REVIEW_VERDICTS = frozenset({"pass", "fail", "change_requested", "approve_with_limitations"})
VALID_FINDING_STATUSES = frozenset({"open", "resolved", "waived", "wontfix"})
VALID_FINDING_SEVERITIES = frozenset({"blocking", "major", "minor", "info"})
VALID_EVENT_KINDS = frozenset({"review_round", "finding_resolution"})

TRUST_LOCAL_LEDGER_VERIFIED = "local_ledger_verified"
TRUST_EXTERNAL_ATTESTATION_VERIFIED = "external_attestation_verified"
TRUST_UNVERIFIED_PORTABLE_CLAIM = "unverified_portable_claim"
TRUST_IMPORTED_UNVERIFIED = "imported_unverified"
TRUST_TAMPERED = "tampered"

_HISTORY_REF = f"evidence/{REVIEW_HISTORY_FILENAME}"
_SUMMARY_REF = f"evidence/{REVIEW_SUMMARY_FILENAME}"
_APPROVED = frozenset({"pass", "approve_with_limitations"})
_PROOF_KINDS = frozenset({"ci_workflow_run", "peer_reverification"})
_GIT_FIELDS = {"head_commit", "candidate_commit", "candidate_tree", "source_snapshot_sha256",
               "branch", "source_clean", "clean"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CI_REF = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/actions/runs/([1-9][0-9]*)")
_GITHUB_REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                            r"([\w.-]+/[\w.-]+?)(?:\.git)?/?")


def _review_paths(repo, project_id, task_id, *, write=False):
    repo_path = Path(repo).expanduser().resolve(strict=True)
    if write:
        layout.require_writable(repo_path)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    history = storage.safe_path(task_dir, _HISTORY_REF)
    summary = storage.safe_path(task_dir, _SUMMARY_REF)
    relative = history.relative_to(repo_path)
    if relative.parts[0] == layout.LEGACY_METADATA_DIR:
        # 只对旧版记录的相对路径应用相同的交付位置校验。
        relative = Path(layout.METADATA_DIR, *relative.parts[1:])
    if not lifecycle.is_allowed_delivery_record_path(relative.as_posix()):
        raise ValueError("审核事件日志必须位于交付记录目录")
    return repo_path, task_dir, history, summary


def _text(value, label, *, required=False):
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{label} 必须是{'非空' if required else ''}字符串")
    return value.strip()


def _items(value, label):
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} 必须是列表")
    return value


def _strings(value, label):
    return [_text(item, label, required=True) for item in _items(value, label)]


def _choice(value, options, label):
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"{label} 无效: {value!r}")
    return value


def _finding(item, *, resolution=False):
    if not isinstance(item, dict):
        raise ValueError("缺陷或解决记录必须是对象")
    result = {
        "finding_id": _text(item.get("finding_id"), "finding_id", required=True),
        "status": _choice(item.get("status", "resolved" if resolution else "open"),
                          VALID_FINDING_STATUSES, "status"),
        "resolved_in_commit": item.get("resolved_in_commit"),
        "resolution_evidence": _strings(item.get("resolution_evidence", []), "resolution_evidence"),
        "verified_by": _text(item.get("verified_by", ""), "verified_by"),
        "notes": _text(item.get("notes", ""), "notes"),
    }
    if result["resolved_in_commit"] is not None:
        result["resolved_in_commit"] = _text(result["resolved_in_commit"], "resolved_in_commit", required=True)
    if resolution:
        _text(result["verified_by"], "verified_by", required=True)
    else:
        result.update(
            severity=_choice(item.get("severity"), VALID_FINDING_SEVERITIES, "severity"),
            summary=_text(item.get("summary"), "finding summary", required=True),
            location=_text(item.get("location", ""), "location"),
        )
    return result


def _event_shape(event, project_id, task_id):
    if (not isinstance(event, dict) or type(event.get("schema_version")) is not int
            or event["schema_version"] != 1):
        raise ValueError("审核事件版本无效")
    if (event.get("project_id"), event.get("task_id")) != (project_id, task_id):
        raise ValueError("审核事件所属项目或任务不一致")
    _choice(event.get("event_kind"), VALID_EVENT_KINDS, "event_kind")
    for field in ("event_id", "reviewer"):
        _text(event.get(field), field, required=True)
    if type(event.get("review_round")) is not int or event["review_round"] < 1:
        raise ValueError("review_round 必须是正整数")
    if event["event_kind"] == "review_round" or event.get("verdict") is not None:
        _choice(event.get("verdict"), VALID_REVIEW_VERDICTS, "verdict")
    _text(event.get("summary"), "summary")
    _strings(event.get("limitations"), "limitations")
    timestamp = _text(event.get("recorded_at"), "recorded_at", required=True)
    recorded_at = datetime.fromisoformat(timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp)
    if recorded_at.utcoffset() != timedelta(0):
        raise ValueError("recorded_at 必须使用 UTC 时区")
    git = event.get("git")
    if (not isinstance(git, dict) or not _GIT_FIELDS <= git.keys()
            or any(type(git[key]) is not bool for key in ("source_clean", "clean"))
            or any(git[key] is not None and not isinstance(git[key], str)
                   for key in _GIT_FIELDS - {"source_clean", "clean"})):
        raise ValueError("审核事件缺少有效的 Git 快照")
    hashes = event.get("evidence_sha256")
    if not isinstance(hashes, dict) or any(
        not isinstance(sha, str) or not _SHA256.fullmatch(sha) for sha in hashes.values()
    ):
        raise ValueError("审核事件证据哈希无效")


def derive_review_summary(events: list[dict], *, project_id: str, task_id: str) -> dict:
    """按日志顺序重放审核轮次和缺陷状态，生成确定性的审核回执。"""
    tracked = {}
    resolution_hashes = {}
    event_ids = set()
    latest_round = None
    for event in events:
        _event_shape(event, project_id, task_id)
        event_id = event["event_id"]
        if event_id in event_ids:
            raise ValueError(f"重复的 event_id: {event_id}")
        event_ids.add(event_id)
        is_round = event["event_kind"] == "review_round"
        if is_round:
            if latest_round and event["review_round"] <= latest_round["review_round"]:
                raise ValueError("审核轮次必须递增")
            latest_round = event
        elif (latest_round is None or event["review_round"] != latest_round["review_round"]
              or event.get("findings") or not event.get("resolutions")
              or event.get("verdict") not in (None, latest_round["verdict"])):
            raise ValueError("缺陷解决事件必须引用当前审核轮次")
        resolved_ids = set()
        for raw in _items(event.get("resolutions"), "resolutions"):
            resolution = _finding(raw, resolution=True)
            finding_id = resolution["finding_id"]
            if finding_id not in tracked:
                raise ValueError(f"未知 finding_id: {finding_id}")
            if finding_id in resolved_ids:
                raise ValueError(f"同一事件重复解决 finding_id: {finding_id}")
            resolved_ids.add(finding_id)
            tracked[finding_id].update(resolution)
            resolution_hashes[finding_id] = _resolution_hashes(resolution, event)
        for raw in _items(event.get("findings"), "findings"):
            finding = _finding(raw)
            finding_id = finding["finding_id"]
            if finding_id in tracked:
                raise ValueError(f"重复的 finding_id: {finding_id}")
            tracked[finding_id] = finding
            resolution_hashes[finding_id] = _resolution_hashes(finding, event)
        if is_round and event["verdict"] in _APPROVED and any(
            finding["status"] == "open" and finding["severity"] in {"blocking", "major"}
            for finding in tracked.values()
        ):
            raise ValueError("存在未解决的 blocking/major 缺陷，不能批准")

    if latest_round is None:
        raise ValueError("审核历史缺少审核轮次")
    findings = list(tracked.values())
    open_findings = [item for item in findings if item["status"] == "open"]
    hashes = dict(latest_round["evidence_sha256"])
    # 同一轮次内冲突仍严格拒绝；历史轮次的可变证据路径仅在各自轮次内校验一致性，
    # 不回填至最新轮次的 evidence_sha256，既避免跨轮哈希冲突，也防止旧轮次证据冒充最新轮次显式绑定，
    # 并保持既有 review.json 派生格式 100% 向后兼容。
    historical_rounds: dict[int, dict[str, str]] = {}
    for event in events:
        ev_round = event["review_round"]
        ev_map = event["evidence_sha256"]
        if ev_round == latest_round["review_round"]:
            for rel, sha in ev_map.items():
                if hashes.setdefault(rel, sha) != sha:
                    raise ValueError(f"同一证据路径绑定了不同内容: {rel}")
        else:
            bucket = historical_rounds.setdefault(ev_round, {})
            for rel, sha in ev_map.items():
                if bucket.setdefault(rel, sha) != sha:
                    raise ValueError(f"同一证据路径绑定了不同内容: {rel}")
    return {
        "schema_version": 1, "project_id": project_id, "task_id": task_id,
        "protocol": REVIEW_HISTORY_PROTOCOL,
        "reviewer": latest_round["reviewer"], "verdict": latest_round["verdict"],
        "findings": findings, "open_findings": open_findings,
        "resolved_findings": [item for item in findings if item["status"] != "open"],
        "open_blocking_count": sum(item["severity"] in {"blocking", "major"} for item in open_findings),
        "limitations": list(latest_round["limitations"]), "evidence_sha256": hashes,
        "summary": latest_round["summary"], "git": deepcopy(latest_round["git"]),
        "recorded_at": events[-1]["recorded_at"], "authoritative_source": _HISTORY_REF,
        "history_status": "complete", "event_count": len(events),
        "latest_event_id": events[-1]["event_id"], "review_round": latest_round["review_round"],
    }


def _resolution_hashes(finding, event):
    hashes = event["evidence_sha256"]
    refs = finding["resolution_evidence"]
    if any(rel not in hashes for rel in refs):
        raise ValueError("缺陷解决证据缺少哈希")
    return {rel: hashes[rel] for rel in refs}


def _evidence_path(task_dir, rel):
    target = storage.safe_path(task_dir, rel)
    if target.relative_to(task_dir).as_posix() in {_HISTORY_REF, _SUMMARY_REF}:
        raise ValueError("审核回执和事件日志不能作为自身的证据")
    return target


def _read_history(task_dir, history, summary, project_id, task_id):
    if not history.exists():
        legacy = storage.read_doc(summary) if summary.exists() else None
        return "", {"events": [], "summary": legacy, "history_status": "unknown",
                    "legacy_only": legacy is not None}
    try:
        raw = history.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"无法读取审核历史: {history}") from exc
    events = []
    for number, line in enumerate(raw.removesuffix("\n").split("\n"), 1):
        event = storage.parse_doc_bytes(line.encode("utf-8"), ".json", f"{history}:{number}")
        _event_shape(event, project_id, task_id)
        for rel in event["evidence_sha256"]:
            _evidence_path(task_dir, rel)
        events.append(event)
    derived = derive_review_summary(events, project_id=project_id, task_id=task_id)
    return raw, {"events": events, "summary": derived, "history_status": "complete", "legacy_only": False}


def read_review_history(repo, project_id, task_id) -> dict:
    """读取并校验权威日志，保留旧版回执的只读视图。"""
    _, task_dir, history, summary = _review_paths(repo, project_id, task_id)
    return _read_history(task_dir, history, summary, project_id, task_id)[1]


def _append(repo, project_id, task_id, *, event_kind, reviewer, verdict, findings, resolutions,
            limitations, evidence_refs, summary, review_round, require_clean_source, event_id):
    repo_path, task_dir, history, summary_path = _review_paths(repo, project_id, task_id, write=True)
    reviewer = _text(reviewer, "reviewer", required=True)
    findings = [_finding(item) for item in _items(findings, "findings")]
    resolutions = [_finding(item, resolution=True) for item in _items(resolutions, "resolutions")]
    refs = _strings(evidence_refs, "evidence_refs")
    for item in findings + resolutions:
        refs.extend(item["resolution_evidence"])
    history.parent.mkdir(exist_ok=True)
    lock = storage.safe_path(task_dir, ".vl-review.lock")
    with storage.file_lock_retry(lock):
        raw, prior = _read_history(task_dir, history, summary_path, project_id, task_id)
        if prior["legacy_only"]:
            raise ValueError("旧版审核回执缺少权威历史，仅支持只读访问")
        if event_kind == "finding_resolution":
            if not prior["events"]:
                raise ValueError("缺少可解决缺陷的审核历史")
            review_round = prior["summary"]["review_round"]
        elif review_round is None:
            review_round = (prior["summary"] or {}).get("review_round", 0) + 1
        git = lifecycle._git_info(repo_path)
        if require_clean_source and verdict in _APPROVED and (
            git.get("source_clean") is not True
            or not all(git.get(key) for key in ("candidate_commit", "candidate_tree", "source_snapshot_sha256"))
        ):
            raise ValueError("批准审核需要干净且已提交的候选源码")
        hashes = {}
        for ref in dict.fromkeys(refs):
            target = _evidence_path(task_dir, ref)
            if not target.is_file():
                raise ValueError(f"审核证据文件不存在: {ref}")
            hashes[ref] = lifecycle._sha_file(target)
        event = {
            "schema_version": 1, "event_id": f"rev-{uuid4().hex}" if event_id is None
            else _text(event_id, "event_id", required=True),
            "event_kind": event_kind, "project_id": project_id, "task_id": task_id,
            "review_round": review_round, "reviewer": reviewer, "verdict": verdict,
            "findings": findings, "resolutions": resolutions,
            "limitations": _strings(limitations, "limitations"), "evidence_sha256": hashes,
            "summary": _text(summary, "summary"), "git": git, "recorded_at": lifecycle._now_iso(),
        }
        derived = derive_review_summary([*prior["events"], event], project_id=project_id, task_id=task_id)
        # 保留原始日志字节，以原子替换避免崩溃留下半条事件。
        prefix = raw + "\n" if raw and not raw.endswith("\n") else raw
        state_file = storage.safe_path(task_dir, "state.json")
        if state_file.is_file():
            sdoc = storage.read_doc(state_file)
            if sdoc.get("review_protocol") != "review_history_v1":
                sdoc["review_protocol"] = "review_history_v1"
                storage.write_doc(state_file, sdoc)
        storage.write_text(history, prefix + json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        storage.write_doc(summary_path, derived)
    return event


def append_review_event(repo, project_id, task_id, *, reviewer, verdict, findings=(), resolutions=(),
                        limitations=(), evidence_refs=(), summary="", review_round=None,
                        require_clean_source=True, event_id=None) -> dict:
    """追加审核轮次及其缺陷和解决记录，并刷新派生回执。"""
    _choice(verdict, VALID_REVIEW_VERDICTS, "verdict")
    return _append(
        repo, project_id, task_id, event_kind="review_round", reviewer=reviewer, verdict=verdict,
        findings=findings, resolutions=resolutions, limitations=limitations, evidence_refs=evidence_refs,
        summary=summary, review_round=review_round, require_clean_source=require_clean_source,
        event_id=event_id,
    )


def resolve_review_finding(repo, project_id, task_id, *, finding_id, status="resolved",
                           resolved_in_commit=None, resolution_evidence=(), verified_by, notes="",
                           event_id=None) -> dict:
    """追加独立的缺陷解决事件，保留最近审核轮次的候选绑定。"""
    resolution = dict(finding_id=finding_id, status=status, resolved_in_commit=resolved_in_commit,
                      resolution_evidence=resolution_evidence, verified_by=verified_by, notes=notes)
    return _append(
        repo, project_id, task_id, event_kind="finding_resolution", reviewer=verified_by, verdict=None,
        findings=(), resolutions=(resolution,), limitations=(), evidence_refs=(), summary="",
        review_round=None, require_clean_source=False, event_id=event_id,
    )


def rebuild_review_summary(repo, project_id, task_id, *, write=True) -> dict:
    """比较或修复派生回执，返回修复前的一致性。"""
    _, task_dir, history, summary_path = _review_paths(repo, project_id, task_id, write=write)
    lock = storage.safe_path(task_dir, ".vl-review.lock")
    if write:
        with storage.file_lock_retry(lock):
            return _check_summary(task_dir, history, summary_path, project_id, task_id, write=True)
    return _check_summary(task_dir, history, summary_path, project_id, task_id, write=False)


def _check_summary(task_dir, history, path, project_id, task_id, *, write):
    _, prior = _read_history(task_dir, history, path, project_id, task_id)
    summary = prior["summary"]
    consistent = False
    written = False
    if prior["history_status"] == "complete":
        try:
            current = storage.read_doc(path)
        except ValueError:
            current = None
        consistent = json.dumps(current, sort_keys=True) == json.dumps(summary, sort_keys=True)
        if write and not consistent:
            storage.write_doc(path, summary)
            written = True
    return {"consistent": consistent, "written": written, "history_status": prior["history_status"],
            "summary": summary}


def _receipt_file(repo_path, receipt_path):
    path = Path(receipt_path)
    return storage.safe_path(repo_path, path.relative_to(repo_path) if path.is_absolute() else path)


def _receipt_binding(receipt, raw):
    git = receipt.get("start_git")
    if not isinstance(git, dict):
        raise ValueError("执行回执缺少 start_git")
    if type(receipt.get("all_passed")) is not bool:
        raise ValueError("执行回执缺少有效的 all_passed")
    return {
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "candidate_commit": _text(git.get("candidate_commit"), "candidate_commit", required=True),
        "source_snapshot_sha256": _text(git.get("source_snapshot_sha256"),
                                        "source_snapshot_sha256", required=True),
        "all_passed": receipt["all_passed"],
    }


def _verify_artifacts(repo_path, receipt):
    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("执行回执缺少产物哈希")
    for artifact in artifacts.values():
        if not isinstance(artifact, dict):
            raise ValueError("执行回执产物记录无效")
        rel = _text(artifact.get("path"), "artifact path", required=True)
        if lifecycle._sha_file(storage.safe_path(repo_path, rel)) != artifact.get("sha256"):
            raise ValueError(f"执行回执产物哈希不匹配: {rel}")


def _gh_api(repo_path, endpoint):
    return subprocess.run(
        ["gh", "api", endpoint], cwd=repo_path, capture_output=True, check=True, timeout=60,
    ).stdout


def _ci_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("CI 运行或产物缺少时间戳")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("CI 时间戳缺少时区")
    return stamp


def _ci_source(repo_path, source_ref, binding, run_attempt, allowed_workflows):
    # 限定到仓库的 GitHub 来源，并从运行产物独立取得所证明的回执。
    code, origin = lifecycle._git_run(repo_path, "remote", "get-url", "origin")
    remote = _GITHUB_REMOTE.fullmatch(origin) if code == 0 else None
    ref = _CI_REF.fullmatch(source_ref)
    if remote is None:
        return False
    if ref is not None and remote[1].casefold() == ref[1].casefold():
        slug, run_id = ref.groups()
    elif re.fullmatch(r"[1-9][0-9]*", source_ref):
        slug, run_id = remote[1], source_ref
    else:
        return False
    if type(run_attempt) is not int or run_attempt < 1 or binding["all_passed"] is not True:
        return False
    run_endpoint = f"repos/{slug}/actions/runs/{run_id}"
    candidate = binding["candidate_commit"]
    try:
        run = storage.parse_doc_bytes(_gh_api(repo_path, run_endpoint), ".json", run_endpoint)
        path = run.get("path")
        workflow = path.partition("@")[0] if isinstance(path, str) else ""
        if (workflow not in allowed_workflows
                or not re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", workflow)
                or run.get("head_sha") != candidate
                or run.get("status") != "completed" or run.get("conclusion") != "success"
                or run.get("event") not in ("push", "workflow_dispatch", "schedule")
                or type(run.get("run_attempt")) is not int or run["run_attempt"] != run_attempt):
            return False

        # 候选提交中的同名工作流必须与 GitHub 默认分支上的受信任文件一致。
        repo_endpoint = f"repos/{slug}"
        remote_repo = storage.parse_doc_bytes(_gh_api(repo_path, repo_endpoint), ".json", repo_endpoint)
        default_branch = remote_repo.get("default_branch")
        if not isinstance(default_branch, str) or not default_branch:
            return False
        contents = f"{repo_endpoint}/contents/{workflow}"
        workflow_blobs = []
        for ref in (default_branch, candidate):
            endpoint = f"{contents}?ref={quote(ref, safe='')}"
            doc = storage.parse_doc_bytes(_gh_api(repo_path, endpoint), ".json", endpoint)
            sha = doc.get("sha")
            if doc.get("type") != "file" or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                return False
            workflow_blobs.append(sha)
        if workflow_blobs[0] != workflow_blobs[1]:
            return False

        attempt_endpoint = f"{run_endpoint}/attempts/{run_attempt}"
        attempt = storage.parse_doc_bytes(_gh_api(repo_path, attempt_endpoint), ".json", attempt_endpoint)
        if any(attempt.get(key) != run.get(key)
               for key in ("head_sha", "path", "status", "conclusion", "event", "run_attempt")):
            return False
        started = _ci_timestamp(attempt.get("run_started_at"))
        completed = _ci_timestamp(attempt.get("updated_at"))
        artifact_endpoint = f"{run_endpoint}/artifacts?name=verilantern-receipt"
        listing = storage.parse_doc_bytes(_gh_api(repo_path, artifact_endpoint), ".json", artifact_endpoint)
        matching_ids = []
        for artifact in _items(listing.get("artifacts"), "artifacts"):
            if not isinstance(artifact, dict):
                return False
            artifact_run = artifact.get("workflow_run")
            artifact_id = artifact.get("id")
            if (artifact.get("name") != "verilantern-receipt" or artifact.get("expired") is not False
                    or not isinstance(artifact_run, dict) or artifact_run.get("id") != int(run_id)
                    or artifact_run.get("head_sha") != candidate
                    or artifact_run.get("run_attempt", run_attempt) != run_attempt
                    or type(artifact_id) is not int or artifact_id < 1):
                continue
            # GitHub 产物是按 run 列出的。用指定 attempt 的时间窗口筛掉其他重试的产物。
            if started < _ci_timestamp(artifact.get("created_at")) <= completed:
                matching_ids.append(artifact_id)
        if len(matching_ids) != 1:
            return False
        archive = _gh_api(repo_path, f"repos/{slug}/actions/artifacts/{matching_ids[0]}/zip")
        with ZipFile(io.BytesIO(archive)) as bundle:
            if bundle.namelist().count("receipt.json") != 1:
                return False
            return hashlib.sha256(bundle.read("receipt.json")).hexdigest() == binding["receipt_sha256"]
    except (OSError, ValueError, BadZipFile, RuntimeError, subprocess.SubprocessError):
        return False


def _ledger_path(repo_path, run_id):
    return verification._local_ledger_path(repo_path, run_id)


def _peer_source(repo_path, source_ref, receipt, binding):
    # 对等重验须有独立运行及本机可核验账本，并覆盖同一执行范围。
    if source_ref == receipt.get("run_id"):
        return False
    try:
        ledger = storage.read_doc(_ledger_path(repo_path, source_ref))
        peer = verification.verify_execution_receipt(
            repo_path, ledger["receipt_path"], expected_project_id=receipt.get("project_id"),
            expected_snapshot=binding["source_snapshot_sha256"],
            require_passed=False, require_local_ledger=True,
            require_isolated=receipt.get("isolated_snapshot") is True,
        )
        return (peer.get("local_ledger_verified") is True and peer["run_id"] == source_ref
                and peer["candidate_commit"] == binding["candidate_commit"]
                and peer["passed"] is binding["all_passed"]
                and all(peer.get(key) == receipt.get(key)
                        for key in ("task_id", "tier", "runner_kind", "selected_targets", "command")))
    except (OSError, ValueError, KeyError):
        return False


def verify_external_attestation(repo_path: Path, receipt_path: Path, receipt: dict, *,
                                allowed_workflows: tuple[str, ...] | list[str] = ()) -> dict:
    """核验外部证明，仅接受可信调用方提供的 CI 工作流路径。"""
    try:
        path = _receipt_file(repo_path, receipt_path)
        sibling = storage.safe_path(repo_path, path.with_name("attestation.json").relative_to(repo_path))
        if sibling.exists():
            proof = storage.read_doc(sibling)
        elif "external_proof" in receipt:
            proof = receipt["external_proof"]
        else:
            return {"valid": False, "verified": False, "tampered": False, "reason": "external_attestation_missing"}
        raw = path.read_bytes()
        stored = storage.parse_doc_bytes(raw, ".json", str(path))
        if "external_proof" not in stored and not sibling.exists():
            # 允许调用方附加证明，同时保留磁盘回执的原始字节绑定。
            claimed = {key: value for key, value in receipt.items() if key != "external_proof"}
        else:
            claimed = receipt
        if stored != claimed:
            raise ValueError("执行回执与磁盘内容不一致")
        _verify_artifacts(repo_path, receipt)
        binding = _receipt_binding(receipt, raw)
        if (not isinstance(proof, dict) or type(proof.get("schema_version")) is not int
                or proof["schema_version"] != 1
                or any(proof.get(key) != value for key, value in binding.items())
                or proof.get("all_passed") is not binding["all_passed"]):
            raise ValueError("外部证明与执行回执绑定不一致")
        kind = _choice(proof.get("proof_kind"), _PROOF_KINDS, "proof_kind")
        source_ref = _text(proof.get("source_ref"), "source_ref", required=True)
    except (OSError, ValueError) as exc:
        return {"valid": False, "verified": False, "tampered": True, "reason": str(exc)}
    if kind == "ci_workflow_run":
        metadata = proof.get("metadata")
        run_attempt = proof.get("run_attempt", metadata.get("run_attempt") if isinstance(metadata, dict) else None)
        valid = (isinstance(allowed_workflows, (tuple, list)) and bool(allowed_workflows)
                 and _ci_source(repo_path, source_ref, binding, run_attempt, allowed_workflows))
        reason = "untrusted_ci_workflow"
    else:
        valid = _peer_source(repo_path, source_ref, receipt, binding)
        reason = "external_attestation_source_unverified"
    return {"valid": valid, "verified": valid, "tampered": False, "proof_kind": kind, "source_ref": source_ref,
            "reason": None if valid else reason}


def record_external_attestation(repo_path: Path, receipt_path: Path, *, proof_kind: str,
                                source_ref: str, attested_by: str, metadata: dict | None = None) -> dict:
    """保存绑定到回执原始字节及候选源码的外部证明。"""
    path = _receipt_file(repo_path, receipt_path)
    if path.name.casefold() == "attestation.json":
        raise ValueError("外部证明路径与回执路径冲突")
    raw = path.read_bytes()
    receipt = storage.parse_doc_bytes(raw, ".json", str(path))
    _verify_artifacts(repo_path, receipt)
    proof = {
        "schema_version": 1, **_receipt_binding(receipt, raw),
        "proof_kind": _choice(proof_kind, _PROOF_KINDS, "proof_kind"),
        "source_ref": _text(source_ref, "source_ref", required=True),
        "attested_by": _text(attested_by, "attested_by", required=True),
        "recorded_at": lifecycle._now_iso(),
    }
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise ValueError("metadata 必须是对象")
        proof["metadata"] = metadata
    storage.write_doc(storage.safe_path(repo_path, path.with_name("attestation.json").relative_to(repo_path)), proof)
    return proof


def _missing_ledger_error(error):
    label = error.strip().casefold()
    return (label in {"missing", "ledger_missing", "missing_local_ledger", "local_ledger_missing",
                      "missing ledger", "missing local ledger", "local ledger missing",
                      "local ledger is missing", "local ledger absent"}
            or label.startswith("缺少本地引擎运行账本记录（"))


def evaluate_receipt_trust(repo_path: Path, receipt_path: Path, receipt: dict, *,
                           local_ledger_verified: bool,
                           local_ledger_errors: list[str] | tuple[str, ...] = (),
                           artifacts_verified: bool = True, git_binding_verified: bool = True,
                           allowed_workflows: tuple[str, ...] | list[str] = ()) -> dict:
    """根据本地核验和外部证明给出执行回执的可信等级。"""
    origin = receipt.get("evidence_origin")
    untrusted = {"trusted_as_engine_executed": False}
    if origin == TRUST_IMPORTED_UNVERIFIED:
        return {**untrusted, "trust_level": TRUST_IMPORTED_UNVERIFIED}
    if (not artifacts_verified or not git_binding_verified
            or any(not _missing_ledger_error(error) for error in local_ledger_errors)):
        return {**untrusted, "trust_level": TRUST_TAMPERED}
    if origin == "engine_executed":
        run_id = receipt.get("run_id")
        try:
            ledger = _ledger_path(repo_path, run_id) if run_id is not None else None
        except verification.GitSuppliedLedgerError:
            return {**untrusted, "trust_level": TRUST_TAMPERED, "local_ledger_verified": False,
                    "reason": "git_supplied_ledger_rejected"}
        except ValueError:
            return {**untrusted, "trust_level": TRUST_TAMPERED}
        if local_ledger_verified:
            return {"trust_level": TRUST_LOCAL_LEDGER_VERIFIED, "trusted_as_engine_executed": True,
                    "portable_status": "locally_verified", "local_ledger_present": True}
        if ledger is not None and ledger.exists():
            return {**untrusted, "trust_level": TRUST_TAMPERED, "local_ledger_present": True}
        proof = verify_external_attestation(repo_path, receipt_path, receipt, allowed_workflows=allowed_workflows)
        if proof["tampered"]:
            return {**untrusted, "trust_level": TRUST_TAMPERED, "reason": proof["reason"]}
        if proof["valid"]:
            return {"trust_level": TRUST_EXTERNAL_ATTESTATION_VERIFIED,
                    "trusted_as_engine_executed": True, "portable_status": "externally_attested",
                    "local_ledger_present": False}
        return {**untrusted, "trust_level": TRUST_UNVERIFIED_PORTABLE_CLAIM, "claimed_origin": origin,
                "local_ledger_present": False, "reverification_required": True,
                "reason": "local_ledger_missing_unverified_portable_claim"}
    return {**untrusted, "trust_level": TRUST_UNVERIFIED_PORTABLE_CLAIM, "claimed_origin": origin}
