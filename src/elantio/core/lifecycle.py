"""确定性生命周期自动化：统一状态流转、可验证门禁、证据收集、客观报告、操作日志与恢复。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from . import paths as layout
from ..agents import budget as agent_budget
from . import doc_bridge, scheduler, state_aggregator as agg, storage, verification


REPORT_AUTO_START = "<!-- verilantern:report-auto:start -->"
REPORT_AUTO_END = "<!-- verilantern:report-auto:end -->"

_MANAGED_PROJECT_PREFIX = r"\.elantio/managed/projects/[^/]+(?:/projects/[^/]+)*"
_DELIVERY_PROJECT_FILE_RE = re.compile(rf"^{_MANAGED_PROJECT_PREFIX}/(?:status\.json|README\.md)$")
_DELIVERY_PROJECT_EVIDENCE_RE = re.compile(rf"^{_MANAGED_PROJECT_PREFIX}/evidence/(?!\.git(?:/|$)).+$")
_DELIVERY_TASK_FILE_RE = re.compile(rf"^{_MANAGED_PROJECT_PREFIX}/tasks/[^/]+/(?:report\.md|state\.json)$")
_DELIVERY_EVIDENCE_RE = re.compile(rf"^{_MANAGED_PROJECT_PREFIX}/tasks/[^/]+/evidence/(?!\.git(?:/|$)).+$")
_DELIVERY_CAPABILITIES_INDEX_RE = re.compile(r"^\.elantio/capabilities\.json$")
_EPHEMERAL_ENGINE_RE = re.compile(
    r"^\.elantio/(?:local/.+|managed/(?:.+/)?\.vl-atomic-[^/]+|(?:.+/)?\.vl-[^/]+\.lock)$"
)
_SCOPED_SOURCE_KEYS = scheduler.SCOPED_SOURCE_KEYS
_HEX_SHA_RE = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")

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
    """操作日志固定存放于仓库 `.elantio/local/oplog/<project>/<task>.jsonl`，避免随 workspace 分裂。"""
    if create:
        layout.require_writable(repo)
    base = layout.metadata_dir(repo)
    target = storage.safe_path(repo, f"{base}/local/oplog/{storage._id(project_id)}/{storage._id(task_id)}.jsonl")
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
    """读取任务操作日志，结合当前 state.json 修订号对账未提交操作、派生刷新缺口与日志异常。"""
    del workspace
    repo_path = Path(repo).expanduser().resolve(strict=True)
    log_path = _oplog_path(repo_path, project_id, task_id, create=False)
    current_rev = None
    last_op_id = None
    try:
        pdir = storage.managed_project_dir(repo_path, project_id)
        sdoc = storage.read_doc(storage.safe_path(pdir, f"tasks/{storage._id(task_id)}/state.json"))
        current_rev = sdoc.get("revision")
        last_op_id = sdoc.get("last_op_id")
    except ValueError:
        current_rev = None
        last_op_id = None

    if not log_path.is_file():
        return {
            "entries": [],
            "uncommitted": [],
            "reconciled": [],
            "pending_derived_refresh": [],
            "inconsistencies": [],
            "corrupted_lines": 0,
            "consistent": True,
        }

    entries: list[dict] = []
    started: dict[str, dict] = {}
    committed: dict[str, dict] = {}
    settled: set[str] = set()
    derived_refreshed: set[str] = set()
    derived_failed: dict[str, dict] = {}
    corrupted = 0
    max_committed_rev: int | None = None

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
            elif phase == "committed":
                settled.add(op_id)
                committed[op_id] = obj
                arev = obj.get("after_revision")
                if isinstance(arev, int) and (max_committed_rev is None or arev > max_committed_rev):
                    max_committed_rev = arev
            elif phase in {"failed", "rolled_back"}:
                settled.add(op_id)
            elif phase == "derived_refreshed":
                derived_refreshed.add(op_id)
                derived_failed.pop(op_id, None)
            elif phase == "derived_refresh_failed":
                derived_failed[op_id] = obj

    uncommitted: list[dict] = []
    reconciled: list[dict] = []
    committed_revs = {
        cop.get("after_revision") for cop in committed.values() if isinstance(cop.get("after_revision"), int)
    }
    for oid, op in started.items():
        if oid in settled:
            continue
        after_rev = op.get("after_revision")
        # 若 state.json 明确记录了 last_op_id 或该修订已被其他已提交操作占用，不得将未提交操作误判为已提交
        matched_last_op = isinstance(last_op_id, str) and last_op_id == oid
        rev_claimed_by_other = (
            (isinstance(last_op_id, str) and last_op_id != oid and current_rev == after_rev)
            or (isinstance(after_rev, int) and after_rev in committed_revs)
        )
        if matched_last_op or (
            not rev_claimed_by_other
            and isinstance(current_rev, int)
            and isinstance(after_rev, int)
            and current_rev >= after_rev
        ):
            reconciled.append({**op, "reconciled_by_state_revision": current_rev})
        else:
            uncommitted.append(op)

    pending_derived_refresh: list[dict] = []
    for oid, cop in committed.items():
        sop = started.get(oid, {})
        expect_refresh = cop.get("refresh_derived")
        if expect_refresh is None:
            expect_refresh = sop.get("refresh_derived", False)
        if expect_refresh and oid not in derived_refreshed:
            pending_entry = {**cop}
            if oid in derived_failed:
                pending_entry["derived_error"] = derived_failed[oid].get("error")
            pending_derived_refresh.append(pending_entry)
    for op in reconciled:
        oid = op.get("op_id")
        if op.get("refresh_derived") and isinstance(oid, str) and oid not in derived_refreshed:
            pending_derived_refresh.append({**op, "derived_error": (derived_failed.get(oid) or {}).get("error")})

    inconsistencies: list[dict] = []
    if corrupted > 0:
        inconsistencies.append({
            "code": "corrupted_oplog_lines",
            "message": f"操作日志存在 {corrupted} 行损坏记录",
        })
    if isinstance(current_rev, int) and isinstance(max_committed_rev, int) and max_committed_rev > current_rev:
        inconsistencies.append({
            "code": "oplog_ahead_of_state",
            "message": f"操作日志已提交修订 ({max_committed_rev}) 领先于当前 state.json 修订 ({current_rev})",
        })
    if pending_derived_refresh:
        inconsistencies.append({
            "code": "derived_refresh_incomplete",
            "message": f"存在 {len(pending_derived_refresh)} 次已提交任务流转尚未完成祖先派生状态刷新",
        })

    consistent = not uncommitted and not pending_derived_refresh and not inconsistencies
    return {
        "entries": entries,
        "uncommitted": uncommitted,
        "reconciled": reconciled,
        "pending_derived_refresh": pending_derived_refresh,
        "inconsistencies": inconsistencies,
        "corrupted_lines": corrupted,
        "consistent": consistent,
    }


def _git_run_raw(repo: Path, *args: str) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=10, env=env,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _git_run(repo: Path, *args: str) -> tuple[int, str]:
    rc, out = _git_run_raw(repo, *args)
    return rc, out.strip()


def is_allowed_delivery_record_path(rel_path: str) -> bool:
    """判断仓库相对路径是否属于候选源码冻结后允许补充的交付记录范围（严格限定项目/任务交付位置，排除 spec/**）。"""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "\x00" in rel_path:
        return False
    norm = rel_path
    while norm.startswith("./"):
        norm = norm[2:]
    if ".." in norm.split("/"):
        return False
    if _is_ephemeral_engine_path(norm):
        return False
    return bool(
        _DELIVERY_PROJECT_FILE_RE.match(norm)
        or _DELIVERY_PROJECT_EVIDENCE_RE.match(norm)
        or _DELIVERY_TASK_FILE_RE.match(norm)
        or _DELIVERY_EVIDENCE_RE.match(norm)
        or _DELIVERY_CAPABILITIES_INDEX_RE.match(norm)
    )


def _is_ephemeral_engine_path(rel_path: str) -> bool:
    """判断路径是否为 .elantio/ 下的引擎本地运行态或锁文件，绝不豁免仓库业务源码路径。"""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "\x00" in rel_path:
        return False
    norm = rel_path
    while norm.startswith("./"):
        norm = norm[2:]
    if ".." in norm.split("/"):
        return False
    return bool(_EPHEMERAL_ENGINE_RE.match(norm))


def _parse_porcelain_detailed(repo: Path) -> tuple[bool, list[str], set[str]]:
    """使用 git status --porcelain=v1 -z -uall 精确列出工作树全部未提交路径及纯未跟踪路径集合；失败 fail-closed。"""
    rc, raw = _git_run_raw(repo, "status", "--porcelain=v1", "-z", "-uall")
    if rc != 0:
        return False, [], set()
    if not raw:
        return True, [], set()
    tokens = raw.split("\x00")
    paths: set[str] = set()
    untracked: set[str] = set()
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:].replace("\\", "/")
        if path:
            paths.add(path)
            if xy == "??":
                untracked.add(path)
        if ("R" in xy or "C" in xy) and idx < len(tokens):
            orig = tokens[idx].replace("\\", "/")
            idx += 1
            if orig:
                paths.add(orig)
    return True, sorted(paths), untracked


def _parse_porcelain_paths(repo: Path) -> tuple[bool, list[str]]:
    ok, paths, _ = _parse_porcelain_detailed(repo)
    return ok, paths


def _detect_hidden_index_flags(repo: Path) -> tuple[bool, list[str]]:
    """检测 assume-unchanged / skip-worktree 索引标记，防止隐藏未提交源码修改绕过干净度检查。"""
    rc, raw = _git_run_raw(repo, "ls-files", "-v", "-z")
    if rc != 0:
        return False, []
    flagged: list[str] = []
    for entry in raw.split("\x00"):
        if len(entry) < 3 or entry[1] != " ":
            continue
        flag = entry[0]
        if flag in {"h", "s", "S"}:
            flagged.append(entry[2:].replace("\\", "/"))
    return True, sorted(set(flagged))


def _source_snapshot_for_commit(repo: Path, commit_ref: str) -> dict:
    """计算指定 Git 提交排除允许交付记录路径后的不可变源码树快照摘要。"""
    rc_c, commit = _git_run(repo, "rev-parse", "--verify", f"{commit_ref}^{{commit}}")
    if rc_c != 0 or not commit:
        raise ValueError(f"Git 中不存在提交: {commit_ref}")
    rc_t, tree = _git_run(repo, "rev-parse", "--verify", f"{commit}^{{tree}}")
    if rc_t != 0 or not tree:
        raise ValueError(f"无法读取提交 {commit} 对应的树对象")
    rc_ls, raw = _git_run_raw(repo, "ls-tree", "-r", "-z", commit)
    if rc_ls != 0:
        raise ValueError(f"无法列出提交 {commit} 的源码树")
    records: list[str] = []
    for entry in raw.split("\x00"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        norm = path.replace("\\", "/")
        if is_allowed_delivery_record_path(norm):
            continue
        meta_parts = meta.split()
        if len(meta_parts) >= 3:
            records.append(f"{meta_parts[0]} {meta_parts[2]} {norm}")
    records.sort()
    digest = hashlib.sha256(("\n".join(records)).encode("utf-8")).hexdigest()
    return {
        "commit": commit,
        "tree": tree,
        "source_snapshot_sha256": digest,
        "source_file_count": len(records),
    }


def _git_diff_paths(repo: Path, base_commit: str, target_commit: str) -> list[str]:
    rc, raw = _git_run_raw(repo, "diff", "--no-renames", "--name-only", "-z", base_commit, target_commit)
    if rc != 0:
        raise ValueError(f"无法计算 {base_commit}..{target_commit} 的变更列表")
    return sorted({item.replace("\\", "/") for item in raw.split("\x00") if item})


def _git_info(repo: Path) -> dict:
    rc_h1, head_before = _git_run(repo, "rev-parse", "HEAD")
    rc_b, branch = _git_run(repo, "symbolic-ref", "--short", "HEAD")
    status_ok, porcelain_paths, untracked_paths = _parse_porcelain_detailed(repo)
    flags_ok, flagged_paths = _detect_hidden_index_flags(repo)
    rc_h2, head_after = _git_run(repo, "rev-parse", "HEAD")

    head_stable = (rc_h1 == 0 and rc_h2 == 0 and bool(head_before) and head_before == head_after)
    flagged_set = set(flagged_paths)
    dirty_paths = sorted(set(porcelain_paths) | flagged_set)
    # 仅豁免未跟踪且无隐藏索引标记的引擎临时文件；任何已跟踪文件或 assume-unchanged/skip-worktree 文件均绝不豁免
    dirty_source_paths = [
        p for p in dirty_paths
        if not is_allowed_delivery_record_path(p)
        and not (p in untracked_paths and p not in flagged_set and _is_ephemeral_engine_path(p))
    ]
    dirty_delivery_paths = [p for p in dirty_paths if is_allowed_delivery_record_path(p)]
    candidate_commit = head_before if head_stable else None
    candidate_tree = None
    source_snapshot_sha256 = None
    if candidate_commit is not None:
        try:
            snap = _source_snapshot_for_commit(repo, candidate_commit)
            candidate_tree = snap["tree"]
            source_snapshot_sha256 = snap["source_snapshot_sha256"]
        except ValueError:
            candidate_tree = None
            source_snapshot_sha256 = None
    git_probe_ok = status_ok and flags_ok and head_stable
    return {
        "head_commit": candidate_commit,
        "candidate_commit": candidate_commit,
        "candidate_tree": candidate_tree,
        "source_snapshot_sha256": source_snapshot_sha256,
        "branch": branch if (rc_b == 0 and branch) else "DETACHED",
        "clean": git_probe_ok and len(dirty_paths) == 0,
        "source_clean": git_probe_ok and bool(source_snapshot_sha256) and len(dirty_source_paths) == 0,
        "dirty_paths": dirty_paths,
        "dirty_source_paths": dirty_source_paths,
        "dirty_delivery_paths": dirty_delivery_paths,
        "status_ok": git_probe_ok,
    }


def _verify_delivery_only_commit_pair(repo_path: Path, older_or_a: str, newer_or_b: str,
                                      expected_snapshot: str) -> list[str]:
    """验证两个提交属于同一条祖先链、仅存在允许的交付记录差异，且共享同一不可变源码快照。"""
    if older_or_a == newer_or_b:
        return []
    rc_ab, _ = _git_run(repo_path, "merge-base", "--is-ancestor", older_or_a, newer_or_b)
    rc_ba, _ = _git_run(repo_path, "merge-base", "--is-ancestor", newer_or_b, older_or_a)
    if rc_ab == 0:
        base_c, tip_c = older_or_a, newer_or_b
    elif rc_ba == 0:
        base_c, tip_c = newer_or_b, older_or_a
    else:
        raise ValueError(f"提交 {older_or_a[:12]} 与 {newer_or_b[:12]} 不在同一演化链上，禁止跨分支沿用旧证据")
    changed = _git_diff_paths(repo_path, base_c, tip_c)
    disallowed = [p for p in changed if not is_allowed_delivery_record_path(p)]
    if disallowed:
        raise ValueError(
            f"提交 {base_c[:12]}..{tip_c[:12]} 包含非交付记录源码变更，旧测试/审核结果已失效: {disallowed}"
        )
    if _source_snapshot_for_commit(repo_path, tip_c)["source_snapshot_sha256"] != expected_snapshot:
        raise ValueError("后续提交源码快照与已审核候选快照不一致，旧审核结果不可沿用")
    return changed


def _collect_scoped_source_hashes(repo_path: Path, task_dir: Path) -> dict[str, str]:
    """收集 task.yaml 声明范围内源码/接口/受保护文件的当前 SHA-256，供漂移检测复用。"""
    task_yaml = storage.safe_path(task_dir, "task.yaml")
    if not task_yaml.is_file():
        return {}
    try:
        tdoc = storage.read_doc(task_yaml)
    except ValueError:
        return {}
    raw_paths: list[str] = []
    for key in _SCOPED_SOURCE_KEYS:
        val = tdoc.get(key)
        if isinstance(val, str) and val.strip():
            raw_paths.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    raw_paths.append(item.strip())
    hashes: dict[str, str] = {}
    for rel in sorted(set(raw_paths)):
        try:
            target = storage.safe_path(repo_path, rel)
        except ValueError:
            continue
        if target.is_file():
            hashes[rel] = _sha_file(target)
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if any(part in {".git", "__pycache__"} for part in child.parts):
                    continue
                if child.is_file():
                    crel = child.relative_to(repo_path).as_posix()
                    try:
                        checked = storage.safe_path(repo_path, crel)
                    except ValueError:
                        continue
                    hashes[crel] = _sha_file(checked)
    return hashes


def _verify_collected_evidence_chain(
    repo_path: Path,
    project_id: str,
    task_id: str,
    collected: dict,
    *,
    expected_snapshot: str | None = None,
    expected_commit: str | None = None,
    allow_legacy: bool = False,
    require_local_ledger: bool = True,
) -> dict:
    """统一核验 collected.json 的受控执行证据链、原始产物哈希与权威任务作用域测试覆盖（供审批/完成/集成/审计共用）。"""
    col_tests = collected.get("tests")
    if not isinstance(col_tests, dict):
        if allow_legacy:
            return {
                "valid": False,
                "legacy": True,
                "status": "legacy_unverified_binding",
                "reason": "历史测试回执缺少结构化 tests 执行记录（仅作只读追溯，不可用于新验收）",
            }
        raise ValueError("结构化测试回执缺少有效的 tests 执行对象，禁止通过验收门禁")

    if col_tests.get("stale_for_candidate_commit") is True:
        raise ValueError("测试回执引用的 JUnit 报告早于当前候选提交生成，禁止沿用旧测试结果")

    origin = col_tests.get("evidence_origin")
    if origin is None:
        if allow_legacy:
            return {
                "valid": False,
                "legacy": True,
                "status": "legacy_unverified_binding",
                "reason": "历史测试回执缺少受控执行来源 evidence_origin（仅作只读追溯，需通过引擎受控执行重新验收）",
            }
        raise ValueError("测试回执缺少受控执行来源 evidence_origin，拒绝旧格式回执用于新验收或集成")

    if origin != verification.EVIDENCE_ORIGIN_ENGINE or col_tests.get("verified_execution") is not True:
        raise ValueError(
            f"测试回执来源为 {origin!r}（非 {verification.EVIDENCE_ORIGIN_ENGINE}），"
            "外部导入或未受控命令报告不可冒充引擎受控执行证据"
        )

    if (col_tests.get("all_passed") is not True
            or type(col_tests.get("passed")) is not int or col_tests["passed"] < 1):
        raise ValueError("结构化测试回执缺少有效测试通过结果（all_passed 须为 True 且 passed >= 1）")

    exec_entries = col_tests.get("execution_receipts")
    if not isinstance(exec_entries, list) or not exec_entries:
        raise ValueError("引擎执行测试回执缺少 execution_receipts 证据链")

    # 始终严格校验权威 task.yaml 作用域，拒绝缺失、越界或非字符串路径静默从必需测试集中消失（F3）
    scope = scheduler.resolve_task_scope(repo_path, project_id, task_id, strict=True)
    required_tests = set(scope["categories"].get("test_files", []))
    extra_req = col_tests.get("coverage_required_test_files")
    if isinstance(extra_req, list):
        required_tests.update(p for p in extra_req if isinstance(p, str) and p.strip())

    top_mode = col_tests["evidence_mode"] if "evidence_mode" in col_tests else "current_executed"
    if not isinstance(top_mode, str) or top_mode not in ("current_executed", "scope_inherited"):
        raise ValueError(f"不支持的证据模式: {top_mode!r}")

    verified_exec_receipts: list[dict] = []
    parsed_junits: list[dict] = []
    for entry in exec_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not isinstance(entry.get("sha256"), str):
            raise ValueError("execution_receipts 项格式无效")
        entry_mode = entry["evidence_mode"] if "evidence_mode" in entry else top_mode
        if not isinstance(entry_mode, str) or entry_mode not in ("current_executed", "scope_inherited"):
            raise ValueError(f"execution_receipts 项包含不支持的 evidence_mode: {entry_mode!r}")
        v_rec = verification.verify_execution_receipt(
            repo_path,
            entry["path"],
            expected_project_id=project_id,
            expected_snapshot=None if entry_mode == "scope_inherited" else expected_snapshot,
            require_passed=True,
            require_isolated=True,
            require_local_ledger=require_local_ledger,
        )
        if v_rec["receipt_sha256"] != entry["sha256"]:
            raise ValueError(f"受控执行回执哈希与 collected.json 记录不符: {entry['path']}")
        entry_inh_commit = None
        if entry_mode == "scope_inherited":
            entry_inh_commit = entry["inherited_from_commit"] if "inherited_from_commit" in entry else col_tests.get("inherited_from_commit")
            entry_inh_snap = entry["inherited_from_snapshot"] if "inherited_from_snapshot" in entry else col_tests.get("inherited_from_snapshot")
            entry_scope_sha = entry["unchanged_scope_sha256"] if "unchanged_scope_sha256" in entry else col_tests.get("unchanged_scope_sha256")
            if not isinstance(entry_inh_commit, str) or not entry_inh_commit.strip():
                raise ValueError("作用域级继承证据缺少 inherited_from_commit")
            if not isinstance(entry_inh_snap, str) or not entry_inh_snap.strip():
                raise ValueError("作用域级继承证据缺少 inherited_from_snapshot")
            if not isinstance(entry_scope_sha, str) or not entry_scope_sha.strip():
                raise ValueError("作用域级继承证据缺少 unchanged_scope_sha256")
            if entry_inh_snap != v_rec["source_snapshot_sha256"]:
                raise ValueError("作用域级继承证据记录的快照哈希与受控回执不符")
            if v_rec["candidate_commit"] != entry_inh_commit:
                _verify_delivery_only_commit_pair(
                    repo_path, v_rec["candidate_commit"], entry_inh_commit, v_rec["source_snapshot_sha256"],
                )
            entry_req_env = (
                entry["required_environment"]
                if "required_environment" in entry
                else col_tests.get("required_environment")
            )
            inh = verification.evaluate_scope_inheritance(
                repo_path,
                project_id,
                task_id,
                base_commit=entry_inh_commit,
                target_commit=expected_commit,
                receipt_environment=v_rec.get("environment"),
                required_environment=entry_req_env,
            )
            if not inh.get("eligible"):
                raise ValueError(
                    f"作用域级证据继承已失效: {inh.get('reason')} (affected={inh.get('affected_paths')})"
                )
            if inh.get("unchanged_scope_sha256") != entry_scope_sha:
                raise ValueError("作用域级证据继承摘要不匹配，任务作用域文件已变化")
        elif expected_commit is not None and v_rec["candidate_commit"] != expected_commit:
            _verify_delivery_only_commit_pair(
                repo_path, v_rec["candidate_commit"], expected_commit, v_rec["source_snapshot_sha256"],
            )
        if v_rec.get("parsed_junit") is not None:
            parsed_junits.append(v_rec["parsed_junit"])
        verified_exec_receipts.append({
            "path": v_rec["receipt_path"],
            "run_id": v_rec["run_id"],
            "runner_kind": v_rec["runner_kind"],
            "tier": v_rec["tier"],
            "candidate_commit": v_rec["candidate_commit"],
            "environment": v_rec["environment"],
            "selected_targets": v_rec.get("selected_targets", []),
            "evidence_mode": entry_mode,
            **({"inherited_from_commit": entry_inh_commit} if entry_mode == "scope_inherited" else {}),
        })

    coverage = None
    if required_tests:
        if not parsed_junits:
            raise ValueError("任务声明了必需 test_files，但受控执行回执缺少可验证的 JUnit 产物")
        coverage = verification.check_aggregated_coverage(parsed_junits, sorted(required_tests))
        if not coverage["all_covered"]:
            raise ValueError(
                f"受控执行回执汇总覆盖未满足任务声明的全部 test_files: {coverage['missing_or_failed']}"
            )

    return {
        "valid": True,
        "legacy": False,
        "evidence_origin": origin,
        "execution_receipts": verified_exec_receipts,
        "coverage": coverage,
    }


def record_review_receipt(repo, project_id: str, task_id: str, *,
                          reviewer: str,
                          verdict: str,
                          findings: list[dict] | tuple[dict, ...] = (),
                          evidence_refs: list[str] | tuple[str, ...] = (),
                          summary: str = "",
                          require_clean_source: bool = True) -> dict:
    """将独立审核回执与所核验的证据文件及不可变候选源码快照绑定落盘至 evidence/review.json。"""
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("reviewer 必须是非空标识")
    if verdict not in {"approve", "pass", "approve_with_limitations", "reject", "fail", "change_requested", "unknown"}:
        raise ValueError(f"无效独立审核结论: {verdict!r}")
    if not evidence_refs:
        raise ValueError("独立审核回执必须绑定至少一项已存在的证据文件")
    for item in findings:
        if not isinstance(item, dict) or item.get("severity") not in {"blocking", "major", "minor", "info"}:
            raise ValueError("审核 finding 格式或 severity 无效")
    approved_verdicts = {"approve", "pass", "approve_with_limitations"}
    if verdict in approved_verdicts and any(
        item["severity"] in {"blocking", "major"} and item.get("status", "open") == "open"
        for item in findings
    ):
        raise ValueError("存在未解决的 blocking/major 审核问题时不得签署 approve")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")

    git_info = _git_info(repo_path)
    if verdict in approved_verdicts and require_clean_source:
        if not git_info.get("candidate_commit") or not git_info.get("source_snapshot_sha256"):
            raise ValueError("当前仓库缺少已提交的不可变候选源码版本（HEAD 不存在），禁止签署 approve 审核回执")
        if not git_info.get("source_clean"):
            raise ValueError(
                f"工作树包含未提交的非交付源码变更，禁止签署 approve 审核回执: {git_info.get('dirty_source_paths')}"
            )

    hashed_refs: dict[str, str] = {}
    for rel in evidence_refs:
        target = storage.safe_path(task_dir, rel)
        if not target.is_file():
            raise ValueError(f"独立审核引用的证据文件不存在: {rel}")
        hashed_refs[rel] = _sha_file(target)

    # 若绑定了 evidence/collected.json 且为批准结论，按与 verify_candidate_binding 一致的规则校验快照与纯交付演化链
    if verdict in approved_verdicts and require_clean_source and "evidence/collected.json" in hashed_refs:
        collected_doc = storage.read_doc(storage.safe_path(task_dir, "evidence/collected.json"))
        col_git = collected_doc.get("git") if isinstance(collected_doc.get("git"), dict) else None
        if not col_git or col_git.get("source_clean") is not True:
            raise ValueError("测试回执 evidence/collected.json 基于脏源码工作树或缺少源码快照，禁止签署 approve")
        col_commit = col_git.get("candidate_commit")
        col_tree = col_git.get("candidate_tree")
        col_snap = col_git.get("source_snapshot_sha256")
        if (not isinstance(col_commit, str) or not isinstance(col_tree, str)
                or not isinstance(col_snap, str) or col_snap != git_info.get("source_snapshot_sha256")):
            raise ValueError("测试回执源码快照与当前候选源码快照不一致，请重新运行测试后再签署 approve")
        actual_col = _source_snapshot_for_commit(repo_path, col_commit)
        if actual_col["tree"] != col_tree or actual_col["source_snapshot_sha256"] != col_snap:
            raise ValueError("测试回执声明的提交或源码快照与真实 Git 对象不符，禁止签署 approve")
        if col_commit != git_info["candidate_commit"]:
            _verify_delivery_only_commit_pair(repo_path, col_commit, git_info["candidate_commit"], col_snap)
        _verify_collected_evidence_chain(
            repo_path, project_id, task_id, collected_doc,
            expected_snapshot=col_snap, expected_commit=col_commit, allow_legacy=False,
        )

    receipt = {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "reviewer": reviewer.strip(),
        "verdict": verdict,
        "findings": list(findings),
        "evidence_sha256": hashed_refs,
        "summary": summary.strip(),
        "git": git_info,
        "recorded_at": _now_iso(),
    }
    ev_dir = storage.safe_path(task_dir, "evidence")
    ev_dir.mkdir(exist_ok=True)
    out = storage.safe_path(ev_dir, "review.json")
    storage.write_doc(out, receipt)
    return receipt


def _validate_review_doc_and_history(repo_path, project_id, task_id, task_dir, review_doc):
    from . import review_protocol

    history_path = storage.safe_path(task_dir, "evidence/review-history.jsonl")
    findings = review_doc.get("findings", [])
    if not isinstance(findings, list) or any(not isinstance(item, dict) for item in findings):
        raise ValueError("独立审核回执的 findings 必须为对象列表")
    verdict = review_doc.get("verdict")
    has_history = history_path.is_file()
    state_requires_stage_b = False
    state_file = storage.safe_path(task_dir, "state.json")
    if state_file.is_file():
        try:
            sdoc = storage.read_doc(state_file)
            state_requires_stage_b = sdoc.get("review_protocol") == review_protocol.REVIEW_HISTORY_PROTOCOL
        except (OSError, ValueError):
            state_requires_stage_b = False
    stage_b = (state_requires_stage_b
               or review_doc.get("protocol") == review_protocol.REVIEW_HISTORY_PROTOCOL
               or "authoritative_source" in review_doc or "history_status" in review_doc
               or verdict in ("pass", "approve_with_limitations")
               or any(item.get("status", "open") != "open" for item in findings))
    history_required = stage_b or history_path.exists()
    if history_required:
        if not has_history:
            raise ValueError("缺少权威审核日志 evidence/review-history.jsonl，禁止接受脱节的 Stage B review.json")
        rebuilt = review_protocol.rebuild_review_summary(repo_path, project_id, task_id, write=False)
        if rebuilt.get("consistent") is not True or rebuilt.get("summary") != review_doc:
            raise ValueError("派生审核回执 evidence/review.json 与权威日志 evidence/review-history.jsonl 不一致，请重新派生后再验收")

    approved = ("approve", "pass", "approve_with_limitations") if history_required else ("approve",)
    if (review_doc.get("schema_version") != 1
            or review_doc.get("task_id") != task_dir.name
            or verdict not in approved
            or not isinstance(review_doc.get("reviewer"), str)
            or not review_doc["reviewer"].strip()):
        raise ValueError("独立审核回执无效或结论非批准状态")
    if any(item.get("severity") in {"blocking", "major"}
           and (not history_required or item.get("status") == "open") for item in findings):
        raise ValueError("独立审核回执包含未解决的 blocking/major 问题")


def verify_candidate_binding(repo, project_id: str, task_id: str, *,
                             target_commit: str | None = None,
                             require_clean_worktree: bool = True,
                             allow_legacy: bool = False,
                             require_local_ledger: bool = True) -> dict:
    """严格核验测试回执、独立审核回执（含结论与证据哈希）是否共同绑定至真实不可变候选源码快照。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")

    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    review_path = storage.safe_path(task_dir, "evidence/review.json")
    if not collected_path.is_file():
        raise ValueError("缺少结构化测试/证据收集回执 evidence/collected.json")
    if not review_path.is_file():
        raise ValueError("缺少可核查的独立审核回执 evidence/review.json")

    col_raw = collected_path.read_bytes()
    col_actual_sha = hashlib.sha256(col_raw).hexdigest()
    collected = storage.parse_doc_bytes(col_raw, ".json", str(collected_path))
    review_doc = storage.read_doc(review_path)

    _validate_review_doc_and_history(repo_path, project_id, task_id, task_dir, review_doc)

    col_git = collected.get("git")
    rev_git = review_doc.get("git")

    if not isinstance(col_git, dict) or not isinstance(rev_git, dict):
        if allow_legacy:
            return {
                "valid": False,
                "legacy": True,
                "status": "legacy_unverified_binding",
                "reason": "历史回执缺少 git 版本绑定字段（只读兼容，不可作为新验收或集成依据）",
            }
        raise ValueError("测试回执或审核回执缺少 git 不可变版本绑定信息，禁止标记 completed 或 merged")

    # 识别缺少不可变快照字段的旧版回执（schema_version==1 但无 candidate_commit/source_snapshot_sha256）
    col_legacy = not col_git.get("source_snapshot_sha256") or not col_git.get("candidate_commit")
    rev_legacy = not rev_git.get("source_snapshot_sha256") or not rev_git.get("candidate_commit")
    if col_legacy or rev_legacy:
        if allow_legacy:
            return {
                "valid": False,
                "legacy": True,
                "status": "legacy_unverified_binding",
                "head_commit": rev_git.get("head_commit") or col_git.get("head_commit"),
                "clean": bool(rev_git.get("clean")) and bool(col_git.get("clean")),
                "reason": "历史回执未绑定不可变候选源码快照（candidate_commit/source_snapshot_sha256），保持只读兼容且不可用于新验收或集成",
            }
        raise ValueError("测试或审核回执缺少不可变候选源码快照绑定（candidate_commit/source_snapshot_sha256），拒绝旧格式回执用于新验收或集成")

    ev_hashes = review_doc.get("evidence_sha256")
    if not isinstance(ev_hashes, dict) or not ev_hashes:
        raise ValueError("独立审核回执缺少证据文件哈希绑定")
    if "evidence/collected.json" not in ev_hashes:
        raise ValueError("独立审核回执必须显式绑定当次测试回执 evidence/collected.json 的哈希")
    for rel, expected_sha in ev_hashes.items():
        if rel == "evidence/collected.json":
            if col_actual_sha != expected_sha:
                raise ValueError(f"独立审核回执绑定的证据已变化或缺失: {rel}")
            continue
        ref_file = storage.safe_path(task_dir, rel)
        if not ref_file.is_file() or _sha_file(ref_file) != expected_sha:
            raise ValueError(f"独立审核回执绑定的证据已变化或缺失: {rel}")

    if col_git.get("source_clean") is not True or col_git.get("dirty_source_paths"):
        raise ValueError(f"测试回执基于脏源码工作树生成，禁止用于验收或集成: {col_git.get('dirty_source_paths')}")
    if rev_git.get("source_clean") is not True or rev_git.get("dirty_source_paths"):
        raise ValueError(f"独立审核回执基于脏源码工作树生成，禁止用于验收或集成: {rev_git.get('dirty_source_paths')}")

    col_commit = col_git.get("candidate_commit")
    rev_commit = rev_git.get("candidate_commit")
    col_tree = col_git.get("candidate_tree")
    rev_tree = rev_git.get("candidate_tree")
    col_snap = col_git.get("source_snapshot_sha256")
    rev_snap = rev_git.get("source_snapshot_sha256")

    for label, val in (
        ("collected.candidate_commit", col_commit),
        ("review.candidate_commit", rev_commit),
        ("collected.candidate_tree", col_tree),
        ("review.candidate_tree", rev_tree),
        ("collected.source_snapshot_sha256", col_snap),
        ("review.source_snapshot_sha256", rev_snap),
    ):
        if not isinstance(val, str) or not _HEX_SHA_RE.fullmatch(val):
            raise ValueError(f"回执版本绑定字段格式非法（{label}）")

    if col_snap != rev_snap:
        raise ValueError(
            f"测试回执源码快照 ({col_commit}/{col_snap[:12]}) 与独立审核源码快照 ({rev_commit}/{rev_snap[:12]}) 不一致"
        )

    # 反向重算两个回执对应的真实 Git 对象，防止伪造 candidate_commit / candidate_tree / source_snapshot_sha256
    actual_col = _source_snapshot_for_commit(repo_path, col_commit)
    if (actual_col["commit"] != col_commit
            or actual_col["tree"] != col_tree
            or actual_col["source_snapshot_sha256"] != col_snap):
        raise ValueError("测试回执声明的候选提交、树哈希或源码快照与真实 Git 历史不符（拒绝伪造或篡改绑定）")

    actual_rev = _source_snapshot_for_commit(repo_path, rev_commit)
    if (actual_rev["commit"] != rev_commit
            or actual_rev["tree"] != rev_tree
            or actual_rev["source_snapshot_sha256"] != rev_snap):
        raise ValueError("审核回执声明的候选提交、树哈希或源码快照与真实 Git 历史不符（拒绝伪造或篡改绑定）")

    # 统一校验受控执行证据链（审批/完成/集成/审计共用同一契约）
    chain_check = _verify_collected_evidence_chain(
        repo_path, project_id, task_id, collected,
        expected_snapshot=col_snap, expected_commit=col_commit,
        allow_legacy=allow_legacy, require_local_ledger=require_local_ledger,
    )
    if not chain_check.get("valid"):
        return {
            **chain_check,
            "candidate_commit": rev_commit,
            "source_snapshot_sha256": rev_snap,
        }
    verified_exec_receipts = chain_check["execution_receipts"]
    col_tests = collected.get("tests")

    # 允许测试与审核之间仅存在纯交付记录提交，禁止任何非交付源码差异
    if col_commit != rev_commit:
        _verify_delivery_only_commit_pair(repo_path, col_commit, rev_commit, rev_snap)

    # 校验当前工作树源码干净度（默认即便指定 target_commit 也拒绝在脏源码工作树上签发验收/集成）
    current_git = _git_info(repo_path)
    if require_clean_worktree:
        if not current_git.get("status_ok"):
            raise ValueError("Git 工作树状态查询失败或 HEAD 并发漂移，按 fail-closed 拒绝验收或集成")
        if not current_git.get("source_clean"):
            raise ValueError(
                f"当前工作树存在未提交的非交付源码变更，已审核版本发生漂移: {current_git.get('dirty_source_paths')}"
            )

    if target_commit is None:
        check_commit = current_git.get("candidate_commit")
        if not check_commit:
            raise ValueError("当前仓库缺少有效 HEAD 提交")
    else:
        rc_t, check_commit = _git_run(repo_path, "rev-parse", "--verify", f"{target_commit}^{{commit}}")
        if rc_t != 0 or not check_commit:
            raise ValueError(f"Git 中不存在目标提交: {target_commit}")

    post_freeze_delivery_paths: list[str] = []
    if check_commit != rev_commit:
        rc_anc, _ = _git_run(repo_path, "merge-base", "--is-ancestor", rev_commit, check_commit)
        if rc_anc != 0:
            raise ValueError(f"目标提交 {check_commit} 未包含已审核的候选提交 {rev_commit}，禁止沿用旧审核")
        changed_paths = _git_diff_paths(repo_path, rev_commit, check_commit)
        disallowed = [p for p in changed_paths if not is_allowed_delivery_record_path(p)]
        if disallowed:
            raise ValueError(
                f"候选提交 {rev_commit[:12]} 之后存在非交付记录源码变更，旧测试/审核结果已失效: {disallowed}"
            )
        target_snap = _source_snapshot_for_commit(repo_path, check_commit)
        if target_snap["source_snapshot_sha256"] != rev_snap:
            raise ValueError("目标提交的源码快照与已审核候选快照不一致，旧审核结果不可沿用")
        post_freeze_delivery_paths = changed_paths

    return {
        "valid": True,
        "legacy": False,
        "status": "verified",
        "candidate_commit": rev_commit,
        "candidate_tree": rev_tree,
        "source_snapshot_sha256": rev_snap,
        "verified_target_commit": check_commit,
        "post_freeze_delivery_paths": post_freeze_delivery_paths,
        "evidence_origin": col_tests.get("evidence_origin") if isinstance(col_tests, dict) else None,
        "execution_receipts": verified_exec_receipts,
    }


def _normalize_repo_rel_path(rel: str) -> PurePosixPath | None:
    if not isinstance(rel, str):
        return None
    norm = rel.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return None
    return PurePosixPath(norm)


def _path_matches_protected(changed: PurePosixPath, protected: PurePosixPath) -> bool:
    if os.name == "nt":
        c_norm = PurePosixPath(changed.as_posix().casefold())
        p_norm = PurePosixPath(protected.as_posix().casefold())
        return c_norm == p_norm or c_norm.is_relative_to(p_norm)
    return changed == protected or changed.is_relative_to(protected)


def _match_protected_paths(changed_paths: list[str], protected_paths: list[PurePosixPath]) -> list[str]:
    touched: list[str] = []
    for raw in changed_paths:
        cpath = _normalize_repo_rel_path(raw)
        if cpath is None:
            continue
        if any(_path_matches_protected(cpath, prot) for prot in protected_paths):
            touched.append(cpath.as_posix())
    return sorted(set(touched))


def _verify_protected_files_untouched(repo_path: Path, task_dir: Path, state: dict) -> None:
    """执行引擎独立强制保护 task.yaml 声明的 protected_files（支持目录前缀与规范化路径匹配，fail-closed）。"""
    task_yaml = storage.safe_path(task_dir, "task.yaml")
    if not task_yaml.is_file():
        return
    try:
        tdoc = storage.read_doc(task_yaml)
    except ValueError:
        return
    raw_protected = tdoc.get("protected_files")
    if not isinstance(raw_protected, list) or not raw_protected:
        return
    protected: list[PurePosixPath] = []
    for item in raw_protected:
        norm = _normalize_repo_rel_path(item)
        if norm is not None:
            protected.append(norm)
    if not protected:
        return

    status_ok, dirty_paths = _parse_porcelain_paths(repo_path)
    if not status_ok:
        raise ValueError("无法核查受保护文件的工作树状态（git status 失败），按 fail-closed 阻断")
    touched_dirty = _match_protected_paths(dirty_paths, protected)
    if touched_dirty:
        raise ValueError(f"受保护文件在工作树中被修改，违反执行引擎强制约束: {touched_dirty}")

    base_commit = state.get("base_commit")
    if base_commit is not None:
        if not isinstance(base_commit, str) or not base_commit.strip():
            raise ValueError("任务状态中的 base_commit 无效，拒绝跳过受保护文件基线对比")
        rc_b, resolved_base = _git_run(repo_path, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
        if rc_b != 0 or not resolved_base:
            raise ValueError(f"任务状态中的 base_commit 在 Git 中不存在 ({base_commit})，拒绝跳过受保护文件校验")
        rc_h, resolved_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
        if rc_h == 0 and resolved_base != resolved_head:
            diff_paths = _git_diff_paths(repo_path, resolved_base, resolved_head)
            touched_committed = _match_protected_paths(diff_paths, protected)
            if touched_committed:
                raise ValueError(
                    f"受保护文件相对基线 {resolved_base[:12]} 已被修改，违反执行引擎强制约束: {touched_committed}"
                )


def _verify_completion_gates(repo_path: Path, managed_root: Path, project_id: str, task_rel: str,
                             state: dict, plan_doc: dict | None, workspace: Path | None) -> None:
    """强制验证真实可核查的完成门禁：禁止凭空声明 pass、绕过受保护文件约束或使用脏/漂移版本回执。"""
    from . import delivery_receipt

    acceptance = state.get("acceptance")
    if not isinstance(acceptance, dict) or acceptance.get("verdict") != "pass":
        raise ValueError("转为 completed 需要显式 acceptance.verdict == 'pass'，禁止绕过独立审核门禁")
    gate_ids = acceptance.get("gate_ids")
    if not isinstance(gate_ids, list) or not gate_ids:
        raise ValueError("转为 completed 需要非空的已通过 gate_ids")

    task_dir = storage.safe_path(managed_root, task_rel)
    _verify_protected_files_untouched(repo_path, task_dir, state)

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
                repo_path, project_id, task_dir.name, ws, set(),
            )
            if frozen_project.get("managed_inputs") != current_inputs:
                raise ValueError("绑定运行时验收所对应的托管输入或依赖已漂移，需重新验收")
            if doc_bridge._hash(doc_bridge._prompt_path(task_dir)) != doc_bridge._hash(storage.safe_path(rt_dir, "prompt.md")):
                raise ValueError("绑定运行时验收所对应的托管提示词已漂移，需重新验收")
            verified_via_runtime = True

    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    review_path = storage.safe_path(task_dir, "evidence/review.json")
    history_path = storage.safe_path(task_dir, "evidence/review-history.jsonl")
    state_evidence = state.get("evidence") if isinstance(state.get("evidence"), list) else []
    stage_b_review_required = (
        state.get("review_protocol") == "review_history_v1"
        or any(item in ("evidence/review.json", "evidence/review-history.jsonl") for item in state_evidence)
    )
    if verified_via_runtime and (review_path.exists() or history_path.exists() or stage_b_review_required):
        if not review_path.is_file():
            raise ValueError("缺少可核查的独立审核回执 evidence/review.json")
        if stage_b_review_required and not history_path.is_file():
            raise ValueError("缺少权威审核日志 evidence/review-history.jsonl，禁止绕过 Stage B 审核门禁")
        _validate_review_doc_and_history(
            repo_path, project_id, task_dir.name, task_dir, storage.read_doc(review_path),
        )
    if not verified_via_runtime:
        if not collected_path.is_file():
            raise ValueError("缺少结构化测试/证据收集回执 evidence/collected.json（请先通过 collect_evidence 收集真实测试结果）")
        collected = storage.read_doc(collected_path)
        tests = collected.get("tests")
        if (not isinstance(tests, dict) or tests.get("all_passed") is not True
                or type(tests.get("passed")) is not int or tests["passed"] < 1):
            raise ValueError("结构化测试回执缺少有效测试通过结果（all_passed 须为 True 且 passed >= 1），禁止标记 completed")
        if tests.get("stale_for_candidate_commit") is True:
            raise ValueError("测试回执引用的 JUnit 报告早于当前候选提交生成，禁止沿用旧测试结果标记 completed")
        if (tests.get("evidence_origin") != verification.EVIDENCE_ORIGIN_ENGINE
                or tests.get("verified_execution") is not True):
            raise ValueError(
                f"测试回执来源为 {tests.get('evidence_origin')!r}，非受控引擎执行证据（{verification.EVIDENCE_ORIGIN_ENGINE}），"
                "禁止仅凭外部导入报告标记 completed"
            )

        if not review_path.is_file():
            raise ValueError("缺少可核查的独立审核回执 evidence/review.json（请先通过 record_review_receipt 或绑定运行时验收）")

        # 严格校验不可变候选源码版本绑定，防止脏工作树、伪造版本绑定与审核后源码漂移
        verify_candidate_binding(repo_path, project_id, task_dir.name, target_commit=None, allow_legacy=False)
    elif collected_path.is_file():
        # 若同时存在本地 collected.json，须核对当前仓库不可变快照与统一受控证据链（不信任回执自报空版本，F6）
        collected = storage.read_doc(collected_path)
        col_git = collected.get("git")
        cur_git = _git_info(repo_path)
        if not cur_git.get("status_ok") or not cur_git.get("candidate_commit") or not cur_git.get("source_clean"):
            raise ValueError(f"当前工作树存在未提交的非交付源码变更或缺少 HEAD: {cur_git.get('dirty_source_paths')}")
        if (not isinstance(col_git, dict)
                or col_git.get("source_clean") is not True
                or not isinstance(col_git.get("candidate_commit"), str)
                or not _HEX_SHA_RE.fullmatch(col_git["candidate_commit"])
                or col_git.get("source_snapshot_sha256") != cur_git.get("source_snapshot_sha256")):
            raise ValueError("并存的本地测试回执缺少有效不可变快照绑定或与当前候选源码快照不一致")
        _verify_collected_evidence_chain(
            repo_path, project_id, task_dir.name, collected,
            expected_snapshot=cur_git["source_snapshot_sha256"],
            expected_commit=cur_git["candidate_commit"],
            allow_legacy=False,
        )

    delivery_receipt.enforce_task_verification(
        repo_path, project_id, task_dir.name, task_dir, _git_info(repo_path), workspace=workspace,
    )


def _verify_git_integration(repo_path: Path, project_id: str, task_id: str,
                            task_dir: Path, integration: dict, *, workspace: Path | None = None) -> None:
    """验证 integration.status == 'merged' 时，verified_commit 与不可变已验收源码快照一致且确已被目标分支包含。"""
    from . import delivery_receipt

    target_ref = integration.get("target_ref")
    verified_commit = integration.get("verified_commit")
    if not isinstance(target_ref, str) or not target_ref.strip():
        raise ValueError("登记 merged 集成状态必须提供 target_ref")
    if not isinstance(verified_commit, str) or not verified_commit.strip():
        raise ValueError("登记 merged 集成状态必须提供 verified_commit")
    rc_v, resolved_commit = _git_run(repo_path, "rev-parse", "--verify", f"{verified_commit}^{{commit}}")
    if rc_v != 0:
        raise ValueError(f"Git 中不存在 verified_commit: {verified_commit}")

    verified_tree = integration.get("verified_tree")
    if verified_tree is not None:
        rc_vt, actual_tree = _git_run(repo_path, "rev-parse", "--verify", f"{resolved_commit}^{{tree}}")
        if rc_vt != 0 or actual_tree != verified_tree:
            raise ValueError(f"verified_commit ({verified_commit}) 与声明的 verified_tree 不一致")

    # 优先检查是否通过受信任运行时验收绑定（完整校验 _verified_result + managed_inputs + prompt 哈希 + tree），
    # 否则严格校验本地不可变候选源码绑定（拒绝脏工作树、旧脏回执与仅凭旧提交祖先关系认定）
    runtime_matched = False
    binding_path = storage.safe_path(task_dir, "binding.json")
    if workspace is not None and binding_path.is_file():
        binding = storage.read_doc(binding_path)
        linked = binding.get("runtime_result")
        if isinstance(linked, dict) and isinstance(linked.get("path"), str):
            ws = storage.resolve_workspace(workspace)
            rt_dir = storage.task_path(ws, binding["runtime"]["project_id"], binding["runtime"]["task_id"])
            res_path = storage.safe_path(ws, linked["path"])
            actual, frozen_project = doc_bridge._verified_result(ws, rt_dir, res_path)
            if actual != linked:
                raise ValueError("绑定运行时验收回执哈希不匹配，拒绝登记 merged")
            current_inputs = doc_bridge._effective_inputs(repo_path, project_id, task_id, ws, set())
            if frozen_project.get("managed_inputs") != current_inputs:
                raise ValueError("绑定运行时验收的托管输入已漂移，拒绝登记 merged")
            if doc_bridge._hash(doc_bridge._prompt_path(task_dir)) != doc_bridge._hash(storage.safe_path(rt_dir, "prompt.md")):
                raise ValueError("绑定运行时验收的托管提示词已漂移，拒绝登记 merged")
            res_doc = storage.read_doc(res_path)
            rt_git = res_doc.get("git") if isinstance(res_doc.get("git"), dict) else {}
            rt_commit = rt_git.get("commit")
            rt_tree = rt_git.get("tree")
            if isinstance(rt_commit, str) and rt_commit:
                rc_rt, full_rt = _git_run(repo_path, "rev-parse", "--verify", f"{rt_commit}^{{commit}}")
                rc_rt_t, full_rt_t = _git_run(repo_path, "rev-parse", "--verify", f"{resolved_commit}^{{tree}}")
                if rc_rt == 0 and full_rt == resolved_commit and (rt_tree is None or (rc_rt_t == 0 and full_rt_t == rt_tree)):
                    runtime_matched = True

    # 无论本地回执还是运行时回执，均强制检查当前工作树源码干净度，防止在脏源码工作树上登记 merged
    cur_git = _git_info(repo_path)
    if not cur_git.get("status_ok"):
        raise ValueError("Git 工作树状态查询失败或 HEAD 并发漂移，按 fail-closed 拒绝登记 merged")
    if not cur_git.get("source_clean"):
        raise ValueError(f"当前工作树存在未提交的非交付源码变更，拒绝登记 merged: {cur_git.get('dirty_source_paths')}")

    if not runtime_matched:
        verify_candidate_binding(
            repo_path, project_id, task_id,
            target_commit=resolved_commit,
            require_clean_worktree=True,
            allow_legacy=False,
        )

    rc_t, resolved_target = _git_run(repo_path, "rev-parse", "--verify", f"{target_ref}^{{commit}}")
    if rc_t != 0:
        raise ValueError(f"Git 中不存在 target_ref: {target_ref}")
    rc_anc, _ = _git_run(repo_path, "merge-base", "--is-ancestor", resolved_commit, resolved_target)
    if rc_anc != 0:
        raise ValueError(f"目标分支 {target_ref} 尚未包含已验证提交 {verified_commit}，拒绝登记 merged")

    # 若目标分支就是当前开发分支（无论是分支名还是尖端 SHA）且尖端已领先 verified_commit，均禁止掩盖尖端未验证源码变更
    rc_cur, cur_ref = _git_run(repo_path, "symbolic-ref", "HEAD")
    rc_cur_h, cur_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
    rc_norm_t, norm_target = _git_run(repo_path, "rev-parse", "--symbolic-full-name", target_ref)
    target_is_current_tip = (
        (rc_cur == 0 and rc_norm_t == 0 and bool(cur_ref) and cur_ref == norm_target)
        or (rc_cur_h == 0 and bool(cur_head) and cur_head == resolved_target)
    )
    if target_is_current_tip and resolved_target != resolved_commit:
        if runtime_matched:
            changed = _git_diff_paths(repo_path, resolved_commit, resolved_target)
            disallowed = [p for p in changed if not is_allowed_delivery_record_path(p)]
            if disallowed:
                raise ValueError(
                    f"当前分支尖端 {resolved_target[:12]} 在已验收提交 {resolved_commit[:12]} 之后包含未验证源码变更: {disallowed}"
                )
        else:
            verify_candidate_binding(
                repo_path, project_id, task_id,
                target_commit=resolved_target,
                require_clean_worktree=True,
                allow_legacy=False,
            )

    snapshot = _source_snapshot_for_commit(repo_path, resolved_commit)
    delivery_receipt.enforce_task_verification(
        repo_path, project_id, task_id, task_dir,
        {**cur_git, "candidate_commit": resolved_commit, "candidate_tree": snapshot["tree"],
         "source_snapshot_sha256": snapshot["source_snapshot_sha256"]},
        workspace=workspace,
    )


def transition_task(repo, project_id: str, task_id: str, target_status: str, *,
                    nodes_update: dict[str, str] | None = None,
                    acceptance: dict | None = None,
                    integration: dict | None = None,
                    resources: dict | None = None,
                    remaining: list[str] | None = None,
                    evidence: list[str] | None = None,
                    reason: str | None = None,
                    actor: str = "engine",
                    lease_token: str | None = None,
                    lease_epoch: int | None = None,
                    idempotency_key: str | None = None,
                    workspace=None,
                    authorized: bool | None = None,
                    authorized_integration: bool | None = None,
                    refresh_derived: bool = True,
                    update_readme: bool = True,
                    allow_same_status: bool = False) -> dict:
    """统一确定性状态更新入口：强制校验状态机、授权/预算/租约 fencing/审核/集成门禁，记录操作日志并追踪祖先刷新。"""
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
    idempotent_replay_op: dict | None = None

    with ExitStack() as stack:
        # 严格遵守统一加锁顺序：先任务锁，再始终获取项目租约锁（消除首次建锁与首次 claim 的竞态窗口）
        stack.enter_context(storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")))
        stack.enter_context(storage.file_lock_retry(scheduler._claim_lock_path(repo_path, project_id, ws, create=True)))
        claims_locked = True

        before = storage.read_doc(state_path)
        current_status = before.get("status", "draft")

        # 幂等重放检查：若相同 idempotency_key 对应的流转已提交至 state.json，不重复写入或递增修订。
        if isinstance(idempotency_key, str) and idempotency_key.strip():
            oplog_now = inspect_oplog(repo_path, project_id, task_id)
            for entry in reversed(oplog_now["entries"]):
                if (entry.get("action") == "transition_task"
                        and entry.get("phase") == "committed"
                        and entry.get("idempotency_key") == idempotency_key
                        and entry.get("after_status") == target_status):
                    idempotent_replay_op = entry
                    break
            if idempotent_replay_op is None:
                for entry in reversed(oplog_now["reconciled"]):
                    if (entry.get("action") == "transition_task"
                            and entry.get("idempotency_key") == idempotency_key
                            and entry.get("after_status") == target_status):
                        idempotent_replay_op = entry
                        break

        if idempotent_replay_op is None:
            if current_status != target_status:
                allowed = ALLOWED_TRANSITIONS.get(current_status, frozenset())
                if target_status not in allowed:
                    raise ValueError(f"非法状态流转: {current_status!r} -> {target_status!r}")
            elif not allow_same_status:
                raise ValueError(f"任务已处于 {target_status!r} 状态（如需原状态字段更新请设置 allow_same_status=True）")

            # 全路径租约 fencing 校验：持双锁原位核验调用方令牌，不从共享 state.json 反推旧调用方身份
            recorded_lease = before.get("active_lease") if isinstance(before.get("active_lease"), dict) else None
            if recorded_lease is not None and isinstance(recorded_lease.get("lease_token"), str) and recorded_lease["lease_token"]:
                if lease_token is None:
                    raise ValueError("任务当前绑定活跃令牌化租约，写入必须显式提供匹配的 lease_token")
                if lease_token != recorded_lease["lease_token"] or recorded_lease.get("owner_id") != actor:
                    raise ValueError("提供的 actor 或 lease_token 与任务当前活跃租约不匹配，拒绝旧写入")
            effective_epoch = lease_epoch
            if effective_epoch is None and recorded_lease and isinstance(recorded_lease.get("lease_epoch"), int):
                effective_epoch = recorded_lease["lease_epoch"]
            fence = scheduler.verify_claim_fence(
                repo_path, project_id, task_id,
                actor=actor,
                lease_token=lease_token,
                lease_epoch=effective_epoch,
                require_active_if_claimed=True,
                workspace=ws,
                _already_locked=claims_locked,
            )
            if not fence["allowed"]:
                raise ValueError(fence["reason"] or "任务租约校验失败，拒绝写入")
            active_claim = fence.get("claim")
            if (current_status == "running" and recorded_lease is not None
                    and recorded_lease.get("owner_id") != actor
                    and (active_claim is None or active_claim.get("owner_id") != actor)):
                raise ValueError(
                    f"任务正在由 {recorded_lease.get('owner_id')} 持有租约执行，未获取新租约的 {actor} 禁止覆盖状态"
                )

            # 进入 running 时强制检查执行授权（支持仓库级受信任策略）与预算账本
            from . import policy as vl_policy
            if target_status == "running" and current_status != "running":
                exec_allowed, exec_reason = vl_policy.is_action_authorized(
                    repo_path, "execution", explicit_override=authorized,
                )
                if not exec_allowed:
                    raise ValueError(f"进入 running 状态需要显式执行授权（{exec_reason}）")
                bstat = agent_budget.check_budget(repo_path, project_id, task_id)
                if not bstat["allowed"]:
                    raise ValueError(f"预算门禁阻止任务进入 running: {bstat['reason']}")

            plan_doc = storage.read_doc(plan_path) if plan_path.is_file() else None
            updated = json.loads(json.dumps(before))
            updated["status"] = target_status
            updated["revision"] = int(before.get("revision", 0)) + 1
            updated["last_op_id"] = op_id
            updated["updated_at"] = _today_iso()

            if target_status == "running" and current_status != "running" and not updated.get("base_commit"):
                rc_h, cur_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
                if rc_h == 0 and cur_head:
                    updated["base_commit"] = cur_head

            if target_status == "running":
                if active_claim is not None and active_claim.get("owner_id") == actor:
                    updated["active_lease"] = {
                        "owner_id": actor,
                        "lease_token": active_claim.get("lease_token"),
                        "lease_epoch": active_claim.get("lease_epoch"),
                    }
            else:
                updated.pop("active_lease", None)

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
                    int_allowed, int_reason = vl_policy.is_action_authorized(
                        repo_path, "main_integration", explicit_override=authorized_integration,
                    )
                    if not int_allowed:
                        raise ValueError(f"标记 integration=merged 需要显式主干集成授权（authorized_integration=True / {int_reason}），禁止绕过 Git 集成门禁")
                    if target_status != "completed" or (updated.get("acceptance") or {}).get("verdict") != "pass":
                        raise ValueError("仅允许对已完成且验收通过的任务登记 merged 集成状态")
                    _verify_git_integration(repo_path, project_id, task_id, task_dir, integration, workspace=ws)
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
                    repo_path, project_id, task_id, transitive=True, workspace=ws,
                )

            if target_status == "pending_acceptance" and (updated.get("acceptance") or {}).get("verdict") == "pass":
                raise ValueError("pending_acceptance 与 acceptance.verdict == 'pass' 冲突")
            if target_status == "completed":
                _verify_completion_gates(repo_path, managed, project_id, task_rel, updated, plan_doc, ws)
                current_upstreams = scheduler.capture_upstream_fingerprints(
                    repo_path, project_id, task_id, transitive=True, workspace=ws,
                )
                started_upstreams = updated.get("started_upstream_fingerprints")
                if isinstance(started_upstreams, dict) and started_upstreams != current_upstreams:
                    raise ValueError("任务执行期间上游任务版本已发生变化，旧证据不可直接绑定为 completed，请重新验证")
                updated["upstream_fingerprints"] = current_upstreams
                if updated.get("remaining"):
                    raise ValueError("存在未清空的 remaining 事项，禁止标记 completed")

            start_entry = {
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
                "refresh_derived": bool(refresh_derived),
            }
            if idempotency_key:
                start_entry["idempotency_key"] = idempotency_key
            _append_oplog(log_path, start_entry)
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
            commit_entry = {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "committed",
                "action": "transition_task",
                "actor": actor,
                "project_id": project_id,
                "task_id": task_id,
                "after_status": target_status,
                "after_revision": updated["revision"],
                "refresh_derived": bool(refresh_derived),
            }
            if idempotency_key:
                commit_entry["idempotency_key"] = idempotency_key
            try:
                _append_oplog(log_path, commit_entry)
            except OSError as exc:
                oplog_warning = f"state.json 已提交但 committed 日志写入失败（可按 revision 对账）: {exc}"
        else:
            updated = before
            op_id = str(idempotent_replay_op.get("op_id") or op_id)
            oplog_warning = None

    refreshed = None
    if refresh_derived:
        try:
            refreshed = agg.refresh_ancestors(
                repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
            )
        except BaseException as exc:
            try:
                _append_oplog(log_path, {
                    "op_id": op_id,
                    "timestamp": _now_iso(),
                    "phase": "derived_refresh_failed",
                    "action": "transition_task",
                    "actor": actor,
                    "error": str(exc),
                })
            except OSError:
                pass
            raise
        refresh_ok = (
            isinstance(refreshed, dict)
            and refreshed.get("healthy") is True
            and not (refreshed.get("root") or {}).get("stale_derived_projects")
        )
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "derived_refreshed" if refresh_ok else "derived_refresh_failed",
                "action": "transition_task",
                "actor": actor,
                "written": refreshed.get("written", []) if isinstance(refreshed, dict) else [],
                **({} if refresh_ok else {"error": "ancestor_refresh_unhealthy_or_stale"}),
            })
        except OSError:
            pass
        # 若仓库启用了能力地图（.elantio/capabilities.yaml 或 capabilities.json），增量刷新派生能力索引
        try:
            from . import capability_registry
            cap_def = storage.safe_path(repo_path, capability_registry.CAPABILITIES_DEF_REL)
            cap_idx = storage.safe_path(repo_path, capability_registry.CAPABILITIES_INDEX_REL)
            if cap_def.is_file() or cap_idx.is_file():
                capability_registry.refresh_capability_index(
                    repo_path, affected_tasks=[(project_id, task_id)], workspace=ws, write=True,
                )
        except (OSError, ValueError):
            pass

    out = {
        "schema_version": 1,
        "op_id": op_id,
        "project_id": project_id,
        "task_id": task_id,
        "before_status": current_status,
        "status": updated.get("status", target_status),
        "revision": updated.get("revision", 0),
        "state": updated,
        "refreshed": refreshed,
    }
    if idempotent_replay_op is not None:
        out["idempotent_replay"] = True
    if oplog_warning:
        out["oplog_warning"] = oplog_warning
    return out


def collect_evidence(repo, project_id: str, task_id: str, *,
                     junit_xml: Path | str | None = None,
                     execution_receipt: Path | str | list[Path | str] | tuple[Path | str, ...] | None = None,
                     coverage_test_files: list[str] | tuple[str, ...] | None = None,
                     coverage_from_task_scope: bool = False,
                     evidence_origin: str | None = None,
                     test_command: str | None = None,
                     extra_evidence: tuple[str, ...] | list[str] = (),
                     include_git: bool = True,
                     require_clean_source: bool = False,
                     allow_scope_inheritance: bool = False,
                     git_info_override: dict | None = None,
                     verified_receipt_cache: dict[str, dict] | None = None,
                     required_environment: dict | None = None) -> dict:
    """自动收集结构化测试结果、受控执行回执链、不可变 Git 源码快照及证据文件哈希，写入 evidence/collected.json。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    if evidence_origin == verification.EVIDENCE_ORIGIN_ENGINE and execution_receipt is None:
        raise ValueError("禁止在未提供有效受控执行回执 execution_receipt 时声明 evidence_origin='engine_executed'")

    git_info = git_info_override if git_info_override is not None else (_git_info(repo_path) if include_git else None)
    if require_clean_source:
        if not git_info or not git_info.get("candidate_commit") or not git_info.get("source_clean"):
            raise ValueError(
                f"工作树存在未提交的非交付源码变更或缺少 HEAD，拒绝采集验收证据: {(git_info or {}).get('dirty_source_paths')}"
            )

    existing_collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    junit_snapshot_history: dict[str, str] = {}
    if existing_collected_path.is_file():
        try:
            prev_col = storage.read_doc(existing_collected_path)
            prev_hist = prev_col.get("junit_snapshot_history")
            if isinstance(prev_hist, dict):
                for k, v in prev_hist.items():
                    if isinstance(k, str) and isinstance(v, str):
                        junit_snapshot_history[k] = v
            prev_snap = (prev_col.get("git") or {}).get("source_snapshot_sha256")
            prev_jsha = (prev_col.get("tests") or {}).get("junit_sha256")
            if isinstance(prev_jsha, str) and isinstance(prev_snap, str) and prev_jsha not in junit_snapshot_history:
                junit_snapshot_history[prev_jsha] = prev_snap
        except ValueError:
            pass

    test_metrics = None
    if execution_receipt is not None:
        receipt_list = (
            [execution_receipt]
            if isinstance(execution_receipt, (str, Path))
            else list(execution_receipt)
        )
        if not receipt_list:
            raise ValueError("execution_receipt 列表不能为空")
        # 始终严格校验权威 task.yaml 作用域，拒绝缺失/非法测试路径被静默丢弃（F3）
        scope = scheduler.resolve_task_scope(repo_path, project_id, task_id, strict=True)
        req_set = set(scope["categories"].get("test_files", []))
        if coverage_test_files is not None:
            req_set.update(str(p).strip() for p in coverage_test_files if isinstance(p, str) and p.strip())
        required_cov = sorted(req_set)

        expected_snap = git_info.get("source_snapshot_sha256") if git_info else None
        verified_entries: list[dict] = []
        verified_junits: set[str] = set()
        parsed_junits: list[dict] = []
        evidence_mode = "current_executed"
        inherited_from_commit: str | None = None
        inherited_from_snapshot: str | None = None
        unchanged_scope_sha256: str | None = None
        for raw_rec in receipt_list:
            rec_path = Path(raw_rec)
            abs_rec = (repo_path / rec_path).resolve() if not rec_path.is_absolute() else rec_path.resolve()
            actual_sha = _sha_file(abs_rec) if abs_rec.is_file() else None
            cache_key = (
                str(abs_rec),
                actual_sha,
                project_id,
                None if allow_scope_inheritance else expected_snap,
                bool(require_clean_source),
                True,
            )
            v_rec = verified_receipt_cache.get(cache_key) if verified_receipt_cache is not None else None
            if v_rec is None:
                v_rec = verification.verify_execution_receipt(
                    repo_path,
                    raw_rec,
                    expected_project_id=project_id,
                    expected_snapshot=None if allow_scope_inheritance else expected_snap,
                    require_passed=False,
                    require_isolated=bool(require_clean_source),
                    require_local_ledger=True,
                )
                if verified_receipt_cache is not None:
                    verified_receipt_cache[cache_key] = v_rec
            elif not allow_scope_inheritance and expected_snap is not None and v_rec["source_snapshot_sha256"] != expected_snap:
                raise ValueError(
                    f"受控执行回执源码快照与当前候选快照不一致: {v_rec['source_snapshot_sha256']} != {expected_snap}"
                )

            same_snapshot = expected_snap is None or v_rec["source_snapshot_sha256"] == expected_snap
            entry_mode = "current_executed"
            entry_inh_commit: str | None = None
            entry_inh_snap: str | None = None
            entry_scope_sha: str | None = None
            if same_snapshot:
                if git_info and git_info.get("candidate_commit") and v_rec["candidate_commit"] != git_info["candidate_commit"]:
                    _verify_delivery_only_commit_pair(
                        repo_path, v_rec["candidate_commit"], git_info["candidate_commit"], v_rec["source_snapshot_sha256"],
                    )
            else:
                if not allow_scope_inheritance or not git_info or not git_info.get("candidate_commit"):
                    raise ValueError(
                        f"受控执行回执源码快照与当前候选快照不一致: {v_rec['source_snapshot_sha256']} != {expected_snap}"
                    )
                inh = verification.evaluate_scope_inheritance(
                    repo_path,
                    project_id,
                    task_id,
                    base_commit=v_rec["candidate_commit"],
                    target_commit=git_info["candidate_commit"],
                    receipt_environment=v_rec.get("environment"),
                    required_environment=required_environment,
                )
                if not inh.get("eligible"):
                    raise ValueError(
                        f"不允许作用域级证据继承: {inh.get('reason')} (affected={inh.get('affected_paths')})"
                    )
                if inherited_from_commit is not None and inherited_from_commit != v_rec["candidate_commit"]:
                    raise ValueError("单次作用域级继承的多个回执必须来自同一基准提交")
                entry_mode = "scope_inherited"
                entry_inh_commit = v_rec["candidate_commit"]
                entry_inh_snap = v_rec["source_snapshot_sha256"]
                entry_scope_sha = inh["unchanged_scope_sha256"]
                evidence_mode = "scope_inherited"
                inherited_from_commit = entry_inh_commit
                inherited_from_snapshot = entry_inh_snap
                unchanged_scope_sha256 = entry_scope_sha
            if "junit" in v_rec["artifacts"]:
                verified_junits.add(v_rec["artifacts"]["junit"])
            if v_rec.get("parsed_junit") is not None:
                parsed_junits.append(v_rec["parsed_junit"])
            verified_entries.append({
                "path": v_rec["receipt_path"],
                "sha256": v_rec["receipt_sha256"],
                "run_id": v_rec["run_id"],
                "runner_kind": v_rec["runner_kind"],
                "isolated_snapshot": v_rec["isolated_snapshot"],
                "tier": v_rec["tier"],
                "evidence_mode": entry_mode,
                **({
                    "inherited_from_commit": entry_inh_commit,
                    "inherited_from_snapshot": entry_inh_snap,
                    "unchanged_scope_sha256": entry_scope_sha,
                    **({"required_environment": required_environment} if required_environment is not None else {}),
                } if entry_mode == "scope_inherited" else {}),
                "candidate_commit": v_rec["candidate_commit"],
                "source_snapshot_sha256": v_rec["source_snapshot_sha256"],
                "exit_code": v_rec["exit_code"],
                "timed_out": v_rec["timed_out"],
                "passed": v_rec["passed"],
                "selected_targets": v_rec.get("selected_targets", []),
                "command": v_rec["command"],
                "environment": v_rec["environment"],
                "tests": v_rec["tests"],
                "artifacts": v_rec["artifacts"],
            })

        if junit_xml is not None:
            xml_path = Path(junit_xml).expanduser().resolve(strict=True)
            xml_sha = _sha_file(xml_path)
            if xml_sha not in verified_junits:
                raise ValueError("提供的 junit_xml 哈希与受控执行回执记录的 JUnit 产物不一致")

        agg_coverage = (
            verification.check_aggregated_coverage(parsed_junits, required_cov)
            if required_cov and parsed_junits
            else ({"all_covered": False, "details": {}, "missing_or_failed": required_cov} if required_cov else None)
        )
        primary = verified_entries[0]
        p_tests = primary["tests"] or {
            "source": Path(primary["path"]).name,
            "total": 1 if primary["passed"] else 0,
            "passed": 1 if primary["passed"] else 0,
            "failed": 0 if primary["passed"] else 1,
            "errors": 0,
            "skipped": 0,
            "all_passed": primary["passed"],
        }
        cov_ok = (agg_coverage is None) or bool(agg_coverage.get("all_covered"))
        all_receipts_passed = all(e["passed"] for e in verified_entries) and cov_ok
        if require_clean_source and not all_receipts_passed:
            raise ValueError(
                f"受控执行回执未全部通过或未满足任务测试覆盖映射（missing={agg_coverage.get('missing_or_failed') if agg_coverage else []}），拒绝采集为通过验收证据"
            )
        cur_snap = git_info.get("source_snapshot_sha256") if git_info else None
        p_jsha = primary["artifacts"].get("junit")
        if isinstance(cur_snap, str) and isinstance(p_jsha, str) and p_jsha not in junit_snapshot_history:
            junit_snapshot_history[p_jsha] = cur_snap
        test_metrics = {
            "evidence_origin": verification.EVIDENCE_ORIGIN_ENGINE,
            "evidence_mode": evidence_mode,
            **({
                "inherited_from_commit": inherited_from_commit,
                "inherited_from_snapshot": inherited_from_snapshot,
                "unchanged_scope_sha256": unchanged_scope_sha256,
            } if evidence_mode == "scope_inherited" else {}),
            "verified_execution": True,
            "trust_boundary": verification.TRUST_BOUNDARY_LOCAL_ENGINE,
            "run_id": primary["run_id"],
            "runner_kind": primary["runner_kind"],
            "tier": primary["tier"],
            "exit_code": primary["exit_code"],
            "source": p_tests.get("source") or Path(primary["path"]).name,
            "junit_sha256": p_jsha,
            "stale_for_candidate_commit": False,
            "command": test_command or " ".join(primary["command"]),
            "total": p_tests["total"],
            "passed": p_tests["passed"],
            "failed": p_tests["failed"],
            "errors": p_tests["errors"],
            "skipped": p_tests["skipped"],
            "all_passed": bool(all_receipts_passed and p_tests["passed"] > 0 and p_tests["failed"] == 0 and p_tests["errors"] == 0),
            "coverage_required_test_files": required_cov,
            "coverage": agg_coverage,
            "execution_receipts": verified_entries,
        }
    elif junit_xml is not None:
        xml_path = Path(junit_xml).expanduser().resolve(strict=True)
        root = ElementTree.parse(xml_path).getroot()
        cases = root.findall(".//testcase")
        failed = sum(1 for c in cases if c.find("failure") is not None)
        errors = sum(1 for c in cases if c.find("error") is not None)
        skipped = sum(1 for c in cases if c.find("skipped") is not None)
        passed = len(cases) - failed - errors - skipped
        junit_sha = _sha_file(xml_path)
        junit_mtime = xml_path.stat().st_mtime
        stale_for_commit = False
        cur_snap = git_info.get("source_snapshot_sha256") if git_info else None
        if git_info and git_info.get("candidate_commit"):
            rc_ts, commit_ts_raw = _git_run(repo_path, "show", "-s", "--format=%ct", git_info["candidate_commit"])
            if rc_ts == 0 and commit_ts_raw.isdigit():
                if junit_mtime + 1.0 < float(int(commit_ts_raw)):
                    stale_for_commit = True
        # 持久化跨快照 JUnit 首次绑定历史，防止重复调用 collect_evidence 洗白旧测试报告
        if isinstance(cur_snap, str):
            first_snap = junit_snapshot_history.get(junit_sha)
            if first_snap is not None and first_snap != cur_snap:
                stale_for_commit = True
            elif first_snap is None and not stale_for_commit:
                junit_snapshot_history[junit_sha] = cur_snap
        if require_clean_source and stale_for_commit:
            raise ValueError("提供的 JUnit 测试报告早于候选提交生成或与旧源码快照完全重复，请针对当前候选版本重新执行测试")
        # 外部单独导入的 JUnit 报告明确标记为 imported_unverified，不得仅凭 mtime/hash 冒充引擎执行证据
        test_metrics = {
            "evidence_origin": verification.EVIDENCE_ORIGIN_IMPORTED,
            "verified_execution": False,
            "trust_boundary": verification.TRUST_BOUNDARY_EXTERNAL_IMPORT,
            "source": str(xml_path.name),
            "junit_sha256": junit_sha,
            "junit_mtime_utc": datetime.fromtimestamp(junit_mtime, tz=timezone.utc).isoformat(),
            "stale_for_candidate_commit": stale_for_commit,
            "command": test_command,
            "total": len(cases),
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
            # 全部跳过（passed == 0）或早于候选提交的旧测试绝不判为 all_passed
            "all_passed": (passed > 0 and failed == 0 and errors == 0 and not stale_for_commit),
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

    scoped_source_sha256 = _collect_scoped_source_hashes(repo_path, task_dir)
    receipt = {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "collected_at": _now_iso(),
        "git": git_info,
        "tests": test_metrics,
        "files": files_index,
        "scoped_source_sha256": scoped_source_sha256,
        "junit_snapshot_history": junit_snapshot_history,
    }
    ev_dir = storage.safe_path(task_dir, "evidence")
    ev_dir.mkdir(exist_ok=True)
    out_path = storage.safe_path(ev_dir, "collected.json")
    storage.write_doc(out_path, receipt)
    return receipt


def batch_collect_and_report(
    repo,
    project_id: str,
    task_ids: list[str] | tuple[str, ...],
    *,
    execution_receipt: Path | str | list[Path | str] | tuple[Path | str, ...],
    allow_scope_inheritance: bool = False,
    require_clean_source: bool = True,
    extra_evidence: tuple[str, ...] | list[str] = (),
    workspace=None,
) -> dict:
    """批量收集同项目多任务证据并生成报告：共享一次 Git 快照探测与回执核验缓存，减少收口重复 IO/哈希。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    shared_git = _git_info(repo_path)
    receipt_cache: dict[tuple, dict] = {}
    collected_map: dict[str, dict] = {}
    reports_map: dict[str, str] = {}
    for tid in task_ids:
        rc_head, current_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
        if rc_head != 0 or current_head != shared_git.get("candidate_commit"):
            raise ValueError("批量收口期间仓库 HEAD 发生变化，拒绝复用旧 Git 快照")
        collected_map[tid] = collect_evidence(
            repo_path,
            project_id,
            tid,
            execution_receipt=execution_receipt,
            coverage_from_task_scope=True,
            evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
            extra_evidence=extra_evidence,
            require_clean_source=require_clean_source,
            allow_scope_inheritance=allow_scope_inheritance,
            git_info_override=shared_git,
            verified_receipt_cache=receipt_cache,
        )
        reports_map[tid] = str(generate_report(repo_path, project_id, tid, workspace=workspace))
    return {
        "project_id": project_id,
        "tasks": list(task_ids),
        "shared_git_commit": shared_git.get("candidate_commit"),
        "cached_receipts_count": len(receipt_cache),
        "collected": collected_map,
        "reports": reports_map,
    }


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
        snap = (g.get("source_snapshot_sha256") or "")[:12]
        cand = g.get("candidate_commit") or g.get("head_commit")
        src_clean = g.get("source_clean")
        lines.append(
            f"- Git 基线：branch=`{g.get('branch')}` candidate=`{cand}` "
            f"source_clean=`{src_clean}` clean=`{g.get('clean')}`"
            + (f" snapshot=`{snap}`" if snap else "")
        )
    if collected and collected.get("tests"):
        t = collected["tests"]
        origin_note = f" origin=`{t.get('evidence_origin')}`" if t.get("evidence_origin") else ""
        run_note = f" run_id=`{t.get('run_id')}`" if t.get("run_id") else ""
        lines.append(
            f"- 自动化测试：total={t['total']} passed={t['passed']} failed={t['failed']} "
            f"errors={t['errors']} skipped={t['skipped']} all_passed={t['all_passed']}"
            f"{origin_note}{run_note}（来源：`{t['source']}`）"
        )
    if collected and isinstance(collected.get("scoped_source_sha256"), dict):
        lines.append(f"- 源码作用域映射文件数：{len(collected['scoped_source_sha256'])}")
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


def reconcile_task(repo, project_id: str, task_id: str, *,
                   workspace=None,
                   actor: str = "engine",
                   update_readme: bool = True) -> dict:
    """幂等对账未提交/缺失提交记录的操作日志，并补齐中断的祖先派生状态刷新（不改写权威任务状态）。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    log_path = _oplog_path(repo_path, project_id, task_id, create=True)

    rolled_back: list[str] = []
    committed_reconciled: list[str] = []
    pending_refresh_ids: list[str] = []

    with storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")):
        oplog = inspect_oplog(repo_path, project_id, task_id)
        for op in oplog["uncommitted"]:
            oid = op.get("op_id")
            if isinstance(oid, str):
                _append_oplog(log_path, {
                    "op_id": oid,
                    "timestamp": _now_iso(),
                    "phase": "rolled_back",
                    "action": "reconcile_task",
                    "actor": actor,
                    "reason": "state_not_committed_before_interrupt",
                })
                rolled_back.append(oid)
        for op in oplog["reconciled"]:
            oid = op.get("op_id")
            if isinstance(oid, str):
                rec_entry = {
                    "op_id": oid,
                    "timestamp": _now_iso(),
                    "phase": "committed",
                    "action": op.get("action") or "transition_task",
                    "actor": op.get("actor") or actor,
                    "reconciled_by": "reconcile_task",
                    "after_status": op.get("after_status"),
                    "after_revision": op.get("after_revision"),
                    "refresh_derived": bool(op.get("refresh_derived", True)),
                    "reconciled_by_state_revision": op.get("reconciled_by_state_revision"),
                }
                for passthrough in ("idempotency_key", "mode", "reset_nodes", "retry_count"):
                    if passthrough in op:
                        rec_entry[passthrough] = op[passthrough]
                _append_oplog(log_path, rec_entry)
                committed_reconciled.append(oid)
        for op in oplog["pending_derived_refresh"]:
            oid = op.get("op_id")
            if isinstance(oid, str) and oid not in pending_refresh_ids:
                pending_refresh_ids.append(oid)

    refreshed = agg.refresh_ancestors(
        repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
    )
    refresh_ok = (
        isinstance(refreshed, dict)
        and refreshed.get("healthy") is True
        and not (refreshed.get("root") or {}).get("stale_derived_projects")
    )
    for oid in pending_refresh_ids:
        _append_oplog(log_path, {
            "op_id": oid,
            "timestamp": _now_iso(),
            "phase": "derived_refreshed" if refresh_ok else "derived_refresh_failed",
            "action": "reconcile_task",
            "actor": actor,
            "written": refreshed.get("written", []) if isinstance(refreshed, dict) else [],
            **({} if refresh_ok else {"error": "ancestor_refresh_unhealthy_or_stale"}),
        })
    post_oplog = inspect_oplog(repo_path, project_id, task_id)
    return {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "rolled_back_ops": rolled_back,
        "reconciled_committed_ops": committed_reconciled,
        "refreshed_pending_ops": pending_refresh_ids if refresh_ok else [],
        "refreshed": refreshed,
        "consistent": bool(post_oplog["consistent"] and refresh_ok),
        "inconsistencies": post_oplog["inconsistencies"],
    }


def recover_task(repo, project_id: str, task_id: str, *,
                 max_retries: int = 3,
                 authorized: bool | None = None,
                 force_interrupt_recovery: bool = False,
                 reconcile_only: bool = False,
                 idempotency_key: str | None = None,
                 workspace=None,
                 actor: str = "engine",
                 refresh_derived: bool = True,
                 update_readme: bool = True) -> dict:
    """支持中断恢复（含租约过期/异常残留 running 恢复）、失败重试上限、失效节点局部重跑及派生对账。"""
    if type(max_retries) is not int or max_retries < 0:
        raise ValueError("max_retries 必须是非负整数")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
    if not reconcile_only:
        from . import policy as vl_policy
        exec_allowed, exec_reason = vl_policy.is_action_authorized(
            repo_path, "execution", explicit_override=authorized,
        )
        if not exec_allowed:
            raise ValueError(f"恢复任务执行需要显式执行授权（{exec_reason}）")
    if reconcile_only:
        rec = reconcile_task(repo_path, project_id, task_id, workspace=ws, actor=actor, update_readme=update_readme)
        return {
            "recovered": True,
            "mode": "reconcile_only",
            **rec,
        }

    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    state_path = storage.safe_path(task_dir, "state.json")
    plan_path = storage.safe_path(task_dir, "plan.yaml")
    log_path = _oplog_path(repo_path, project_id, task_id, create=True)
    idempotent_replay_op: dict | None = None

    replacement_claim: dict | None = None
    with ExitStack() as stack:
        # 严格按统一锁顺序始终持任务锁 + 项目租约锁，消除首次 claim 与恢复之间的竞态窗口
        stack.enter_context(storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")))
        stack.enter_context(storage.file_lock_retry(scheduler._claim_lock_path(repo_path, project_id, ws, create=True)))
        claims_locked = True

        state = storage.read_doc(state_path)
        current_status = state.get("status", "draft")
        retry_count = int(state.get("retry_count", 0))
        nodes = dict(state.get("nodes") or {})
        plan_doc = storage.read_doc(plan_path) if plan_path.is_file() else None
        oplog = inspect_oplog(repo_path, project_id, task_id)

        # 幂等重放检查：防止崩溃后重复调用 recover_task 造成 retry_count 重复累加
        if isinstance(idempotency_key, str) and idempotency_key.strip():
            for entry in reversed(oplog["entries"]):
                if (entry.get("action") == "recover_task"
                        and entry.get("phase") == "committed"
                        and entry.get("idempotency_key") == idempotency_key):
                    idempotent_replay_op = entry
                    break
            if idempotent_replay_op is None:
                for entry in reversed(oplog["reconciled"]):
                    if (entry.get("action") == "recover_task"
                            and entry.get("idempotency_key") == idempotency_key):
                        idempotent_replay_op = entry
                        break

        if idempotent_replay_op is None:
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
            claim_expired = scheduler.is_claim_expired(cfile)

            reset_nodes: list[str] = []
            recovery_mode: str

            if current_status == "interrupted" or (
                current_status == "running" and (force_interrupt_recovery or bool(oplog["uncommitted"]) or claim_expired)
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
                for nid, val in list(nodes.items()):
                    st = val.get("status") if isinstance(val, dict) else val
                    if st in {"failed", "blocked", "interrupted", "running"}:
                        nodes[nid] = "pending"
                        reset_nodes.append(nid)
            elif current_status == "stale":
                recovery_mode = "stale_rerun"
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

            # 先收敛未提交的旧 started 操作日志，避免长期堆积
            for uop in oplog["uncommitted"]:
                uoid = uop.get("op_id")
                if isinstance(uoid, str):
                    _append_oplog(log_path, {
                        "op_id": uoid,
                        "timestamp": _now_iso(),
                        "phase": "rolled_back",
                        "action": "recover_task",
                        "actor": actor,
                        "reason": "reconciled_during_recovery",
                    })

            # 若旧租约已过期，在已持双锁下直接为恢复接管者颁发单调递增代次的新租约（避免无租约真空与代次失控）
            effective_claim = active if (active is not None and active.get("owner_id") == actor) else None
            if claim_expired:
                if not claims_locked:
                    stack.enter_context(storage.file_lock_retry(scheduler._claim_lock_path(repo_path, project_id, ws, create=True)))
                    claims_locked = True
                replacement_claim = scheduler._issue_recovery_claim_locked(
                    repo_path, project_id, task_id, owner_id=actor, workspace=ws,
                )
                effective_claim = replacement_claim

            op_id = uuid.uuid4().hex
            updated = dict(state)
            updated["status"] = "running"
            updated["revision"] = int(state.get("revision", 0)) + 1
            updated["last_op_id"] = op_id
            updated["updated_at"] = _today_iso()
            updated["retry_count"] = retry_count
            updated["nodes"] = nodes
            if effective_claim is not None:
                updated["active_lease"] = {
                    "owner_id": actor,
                    "lease_token": effective_claim.get("lease_token"),
                    "lease_epoch": effective_claim.get("lease_epoch"),
                }
            else:
                updated.pop("active_lease", None)
            if not updated.get("base_commit"):
                rc_h, cur_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
                if rc_h == 0 and cur_head:
                    updated["base_commit"] = cur_head
            # 中断恢复保留原启动时的上游指纹基准，防止中断期间上游变更被掩盖；失败/失效重跑刷新基准。
            if recovery_mode != "interrupt_resume" or not isinstance(updated.get("started_upstream_fingerprints"), dict):
                updated["started_upstream_fingerprints"] = scheduler.capture_upstream_fingerprints(
                    repo_path, project_id, task_id, transitive=True, workspace=ws,
                )
            updated.pop("reason", None)
            # 任何恢复路径均清除旧的 acceptance 与 integration 字段，避免陈旧结论沿用。
            updated.pop("acceptance", None)
            updated.pop("integration", None)

            start_entry = {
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
                "refresh_derived": bool(refresh_derived),
            }
            if idempotency_key:
                start_entry["idempotency_key"] = idempotency_key
            _append_oplog(log_path, start_entry)
            try:
                storage.write_doc(state_path, updated)
            except BaseException as exc:
                try:
                    _append_oplog(log_path, {
                        "op_id": op_id,
                        "timestamp": _now_iso(),
                        "phase": "failed",
                        "action": "recover_task",
                        "actor": actor,
                        "error": str(exc),
                    })
                except OSError:
                    pass
                raise

            commit_entry = {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "committed",
                "action": "recover_task",
                "mode": recovery_mode,
                "actor": actor,
                "after_status": "running",
                "after_revision": updated["revision"],
                "refresh_derived": bool(refresh_derived),
            }
            if idempotency_key:
                commit_entry["idempotency_key"] = idempotency_key
            try:
                _append_oplog(log_path, commit_entry)
            except OSError:
                pass
        else:
            op_id = str(idempotent_replay_op.get("op_id") or uuid.uuid4().hex)
            recovery_mode = str(idempotent_replay_op.get("mode") or "idempotent_replay")
            reset_nodes = list(idempotent_replay_op.get("reset_nodes") or [])

    refreshed = None
    if refresh_derived:
        try:
            refreshed = agg.refresh_ancestors(
                repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
            )
        except BaseException as exc:
            try:
                _append_oplog(log_path, {
                    "op_id": op_id,
                    "timestamp": _now_iso(),
                    "phase": "derived_refresh_failed",
                    "action": "recover_task",
                    "actor": actor,
                    "error": str(exc),
                })
            except OSError:
                pass
            raise
        refresh_ok = (
            isinstance(refreshed, dict)
            and refreshed.get("healthy") is True
            and not (refreshed.get("root") or {}).get("stale_derived_projects")
        )
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "derived_refreshed" if refresh_ok else "derived_refresh_failed",
                "action": "recover_task",
                "actor": actor,
                "written": refreshed.get("written", []) if isinstance(refreshed, dict) else [],
                **({} if refresh_ok else {"error": "ancestor_refresh_unhealthy_or_stale"}),
            })
        except OSError:
            pass
        # 若仓库启用了能力地图（.elantio/capabilities.yaml 或 capabilities.json），增量刷新派生能力索引
        try:
            from . import capability_registry
            cap_def = storage.safe_path(repo_path, capability_registry.CAPABILITIES_DEF_REL)
            cap_idx = storage.safe_path(repo_path, capability_registry.CAPABILITIES_INDEX_REL)
            if cap_def.is_file() or cap_idx.is_file():
                capability_registry.refresh_capability_index(
                    repo_path, affected_tasks=[(project_id, task_id)], workspace=ws, write=True,
                )
        except (OSError, ValueError):
            pass

    out = {
        "recovered": True,
        "op_id": op_id,
        "mode": recovery_mode,
        "before_status": current_status,
        "status": "running",
        "retry_count": retry_count,
        "reset_nodes": sorted(reset_nodes),
        "uncommitted_ops_observed": len(oplog["uncommitted"]),
        "reconciled_ops_observed": len(oplog["reconciled"]),
        "corrupted_oplog_lines_observed": oplog["corrupted_lines"],
        "refreshed": refreshed,
    }
    if replacement_claim is not None:
        out["claim"] = replacement_claim
    if idempotent_replay_op is not None:
        out["idempotent_replay"] = True
    return out
