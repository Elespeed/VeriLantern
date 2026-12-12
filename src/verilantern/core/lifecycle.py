"""确定性生命周期自动化：统一状态流转、可验证门禁、证据收集、客观报告、操作日志与恢复。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from ..agents import budget as agent_budget
from . import doc_bridge, scheduler, state_aggregator as agg, storage


REPORT_AUTO_START = "<!-- verilantern:report-auto:start -->"
REPORT_AUTO_END = "<!-- verilantern:report-auto:end -->"

_DELIVERY_EVIDENCE_RE = re.compile(r"^\.verilantern/managed/.+/evidence/.+$")
_DELIVERY_RECORD_FILE_RE = re.compile(
    r"^\.verilantern/managed/.+/(?:report\.md|state\.json|status\.json|README\.md)$"
)
_EPHEMERAL_ENGINE_RE = re.compile(
    r"^(?:\.verilantern/local/.+|(?:.+/)?\.vl-[^/]+\.lock)$"
)
_SCOPED_SOURCE_KEYS = (
    "design_files",
    "implementation_files",
    "source_files",
    "interface_files",
    "protected_files",
    "outputs",
    "contracts",
)
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")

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
    """读取任务操作日志，结合当前 state.json 修订号对账未提交操作、派生刷新缺口与日志异常。"""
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
    for oid, op in started.items():
        if oid in settled:
            continue
        after_rev = op.get("after_revision")
        if isinstance(current_rev, int) and isinstance(after_rev, int) and current_rev >= after_rev:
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
            ["git", "-C", str(repo), *args],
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
    """判断仓库相对路径是否属于候选源码冻结后允许补充的交付记录范围。"""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "\x00" in rel_path:
        return False
    norm = rel_path
    while norm.startswith("./"):
        norm = norm[2:]
    if ".." in norm.split("/"):
        return False
    return bool(_DELIVERY_EVIDENCE_RE.match(norm) or _DELIVERY_RECORD_FILE_RE.match(norm))


def _is_ephemeral_engine_path(rel_path: str) -> bool:
    """判断路径是否为引擎本地运行态文件（.verilantern/local/** 或 .vl-*.lock），不视为候选源码改动。"""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "\x00" in rel_path:
        return False
    norm = rel_path
    while norm.startswith("./"):
        norm = norm[2:]
    if ".." in norm.split("/"):
        return False
    return bool(_EPHEMERAL_ENGINE_RE.match(norm))


def _parse_porcelain_paths(repo: Path) -> list[str]:
    """使用 git status --porcelain=v1 -z -uall 精确列出工作树全部未提交及未跟踪路径。"""
    rc, raw = _git_run_raw(repo, "status", "--porcelain=v1", "-z", "-uall")
    if rc != 0 or not raw:
        return []
    tokens = raw.split("\x00")
    paths: set[str] = set()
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
        if ("R" in xy or "C" in xy) and idx < len(tokens):
            orig = tokens[idx].replace("\\", "/")
            idx += 1
            if orig:
                paths.add(orig)
    return sorted(paths)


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
    rc, raw = _git_run_raw(repo, "diff", "--name-only", "-z", base_commit, target_commit)
    if rc != 0:
        raise ValueError(f"无法计算 {base_commit}..{target_commit} 的变更列表")
    return sorted({item.replace("\\", "/") for item in raw.split("\x00") if item})


def _git_info(repo: Path) -> dict:
    rc_h, head = _git_run(repo, "rev-parse", "HEAD")
    rc_b, branch = _git_run(repo, "symbolic-ref", "--short", "HEAD")
    dirty_paths = _parse_porcelain_paths(repo)
    dirty_source_paths = [
        p for p in dirty_paths
        if not is_allowed_delivery_record_path(p) and not _is_ephemeral_engine_path(p)
    ]
    dirty_delivery_paths = [p for p in dirty_paths if is_allowed_delivery_record_path(p)]
    candidate_commit = head if rc_h == 0 and head else None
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
    return {
        "head_commit": candidate_commit,
        "candidate_commit": candidate_commit,
        "candidate_tree": candidate_tree,
        "source_snapshot_sha256": source_snapshot_sha256,
        "branch": branch if (rc_b == 0 and branch) else "DETACHED",
        "clean": len(dirty_paths) == 0,
        "source_clean": bool(candidate_commit) and len(dirty_source_paths) == 0,
        "dirty_paths": dirty_paths,
        "dirty_source_paths": dirty_source_paths,
        "dirty_delivery_paths": dirty_delivery_paths,
    }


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

    git_info = _git_info(repo_path)
    if verdict == "approve" and require_clean_source:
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

    # 若绑定了 evidence/collected.json 且为 approve，核对测试回执与当前不可变源码快照完全一致。
    if verdict == "approve" and require_clean_source and "evidence/collected.json" in hashed_refs:
        collected_doc = storage.read_doc(storage.safe_path(task_dir, "evidence/collected.json"))
        col_git = collected_doc.get("git") if isinstance(collected_doc.get("git"), dict) else None
        if not col_git or not col_git.get("source_clean"):
            raise ValueError("测试回执 evidence/collected.json 基于脏源码工作树或缺少源码快照，禁止签署 approve")
        if col_git.get("source_snapshot_sha256") != git_info.get("source_snapshot_sha256"):
            raise ValueError("测试回执源码快照与当前候选源码快照不一致，请重新运行测试后再签署 approve")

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


def verify_candidate_binding(repo, project_id: str, task_id: str, *,
                             target_commit: str | None = None,
                             allow_legacy: bool = False) -> dict:
    """严格核验测试回执与独立审核回执是否共同绑定至真实不可变候选源码快照，防止漂移与伪造。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")

    collected_path = storage.safe_path(task_dir, "evidence/collected.json")
    review_path = storage.safe_path(task_dir, "evidence/review.json")
    if not collected_path.is_file():
        raise ValueError("缺少结构化测试/证据收集回执 evidence/collected.json")
    if not review_path.is_file():
        raise ValueError("缺少可核查的独立审核回执 evidence/review.json")

    collected = storage.read_doc(collected_path)
    review_doc = storage.read_doc(review_path)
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
        if not isinstance(val, str) or not _HEX_SHA_RE.match(val):
            raise ValueError(f"回执版本绑定字段格式非法（{label}）")

    if col_commit != rev_commit or col_tree != rev_tree or col_snap != rev_snap:
        raise ValueError(
            f"测试回执候选版本 ({col_commit}/{col_snap[:12]}) 与独立审核候选版本 ({rev_commit}/{rev_snap[:12]}) 不一致"
        )

    # 反向重算 Git 对象，防止伪造 candidate_commit / candidate_tree / source_snapshot_sha256
    actual_snap = _source_snapshot_for_commit(repo_path, rev_commit)
    if (actual_snap["commit"] != rev_commit
            or actual_snap["tree"] != rev_tree
            or actual_snap["source_snapshot_sha256"] != rev_snap):
        raise ValueError("回执声明的候选提交、树哈希或源码快照与真实 Git 历史不符（拒绝伪造或篡改绑定）")

    # 校验目标提交（或当前仓库工作树 + HEAD）是否未发生非交付源码漂移
    if target_commit is None:
        current_git = _git_info(repo_path)
        if not current_git.get("source_clean"):
            raise ValueError(
                f"当前工作树存在未提交的非交付源码变更，已审核版本发生漂移: {current_git.get('dirty_source_paths')}"
            )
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
    }


def _verify_protected_files_untouched(repo_path: Path, task_dir: Path, state: dict) -> None:
    """执行引擎独立强制保护 task.yaml 声明的 protected_files，不依赖 Agent 上下文自觉遵守。"""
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
    protected = {
        item.strip().replace("\\", "/")
        for item in raw_protected
        if isinstance(item, str) and item.strip()
    }
    if not protected:
        return

    dirty = set(_parse_porcelain_paths(repo_path))
    touched_dirty = sorted(protected & dirty)
    if touched_dirty:
        raise ValueError(f"受保护文件在工作树中被修改，违反执行引擎强制约束: {touched_dirty}")

    base_commit = state.get("base_commit")
    if isinstance(base_commit, str) and base_commit.strip():
        rc_b, resolved_base = _git_run(repo_path, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
        rc_h, resolved_head = _git_run(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
        if rc_b == 0 and rc_h == 0 and resolved_base != resolved_head:
            diff_paths = set(_git_diff_paths(repo_path, resolved_base, resolved_head))
            touched_committed = sorted(protected & diff_paths)
            if touched_committed:
                raise ValueError(
                    f"受保护文件相对基线 {resolved_base[:12]} 已被修改，违反执行引擎强制约束: {touched_committed}"
                )


def _verify_completion_gates(repo_path: Path, managed_root: Path, project_id: str, task_rel: str,
                             state: dict, plan_doc: dict | None, workspace: Path | None) -> None:
    """强制验证真实可核查的完成门禁：禁止凭空声明 pass、绕过受保护文件约束或使用脏/漂移版本回执。"""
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

        # 严格校验不可变候选源码版本绑定，防止脏工作树、伪造版本绑定与审核后源码漂移
        verify_candidate_binding(repo_path, project_id, task_dir.name, target_commit=None, allow_legacy=False)
    elif collected_path.is_file():
        # 即使通过运行时回链核验，本地已存在的 collected.json 仍须严格校验 tests 为对象且 all_passed is True 且 passed >= 1。
        collected = storage.read_doc(collected_path)
        tests = collected.get("tests")
        if (not isinstance(tests, dict) or tests.get("all_passed") is not True
                or type(tests.get("passed")) is not int or tests["passed"] < 1):
            raise ValueError("本地结构化测试回执缺失有效 tests 对象或存在失败/0 通过用例，禁止标记 completed")


def _verify_git_integration(repo_path: Path, project_id: str, task_id: str,
                            task_dir: Path, integration: dict, *, workspace: Path | None = None) -> None:
    """验证 integration.status == 'merged' 时，verified_commit 与不可变已验收源码快照一致且确已被目标分支包含。"""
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

    # 优先检查是否通过受信任运行时验收绑定，否则严格校验本地不可变候选源码绑定（拒绝脏回执与仅凭旧提交祖先关系认定）
    runtime_matched = False
    binding_path = storage.safe_path(task_dir, "binding.json")
    if workspace is not None and binding_path.is_file():
        binding = storage.read_doc(binding_path)
        linked = binding.get("runtime_result")
        if isinstance(linked, dict) and isinstance(linked.get("path"), str):
            ws = storage.resolve_workspace(workspace)
            res_doc = storage.read_doc(storage.safe_path(ws, linked["path"]))
            rt_commit = (res_doc.get("git") or {}).get("commit")
            if isinstance(rt_commit, str) and rt_commit:
                rc_rt, full_rt = _git_run(repo_path, "rev-parse", "--verify", f"{rt_commit}^{{commit}}")
                if rc_rt == 0 and full_rt == resolved_commit:
                    runtime_matched = True

    if not runtime_matched:
        verify_candidate_binding(
            repo_path, project_id, task_id, target_commit=resolved_commit, allow_legacy=False,
        )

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
                    lease_token: str | None = None,
                    lease_epoch: int | None = None,
                    idempotency_key: str | None = None,
                    workspace=None,
                    authorized: bool = False,
                    authorized_integration: bool = False,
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

    with storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")):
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

            # 全路径租约 fencing 校验：防止租约过期后旧 Agent 继续写入或覆盖其他 Agent 正在执行的任务
            recorded_lease = before.get("active_lease") if isinstance(before.get("active_lease"), dict) else None
            effective_epoch = lease_epoch
            if effective_epoch is None and recorded_lease and recorded_lease.get("owner_id") == actor:
                rec_ep = recorded_lease.get("lease_epoch")
                if isinstance(rec_ep, int):
                    effective_epoch = rec_ep
            fence = scheduler.verify_claim_fence(
                repo_path, project_id, task_id,
                actor=actor,
                lease_token=lease_token,
                lease_epoch=effective_epoch,
                require_active_if_claimed=True,
                workspace=ws,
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

            # 进入 running 时强制检查执行授权与预算账本
            if target_status == "running" and current_status != "running":
                if not authorized:
                    raise ValueError("进入 running 状态需要显式执行授权（authorized=True）")
                bstat = agent_budget.check_budget(repo_path, project_id, task_id)
                if not bstat["allowed"]:
                    raise ValueError(f"预算门禁阻止任务进入 running: {bstat['reason']}")

            plan_doc = storage.read_doc(plan_path) if plan_path.is_file() else None
            updated = json.loads(json.dumps(before))
            updated["status"] = target_status
            updated["revision"] = int(before.get("revision", 0)) + 1
            updated["updated_at"] = _today_iso()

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
                    if not authorized_integration:
                        raise ValueError("标记 integration=merged 需要显式 authorized_integration=True，禁止绕过 Git 集成门禁")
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
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "derived_refreshed",
                "action": "transition_task",
                "actor": actor,
                "written": refreshed.get("written", []),
            })
        except OSError:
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
                     test_command: str | None = None,
                     extra_evidence: tuple[str, ...] | list[str] = (),
                     include_git: bool = True,
                     require_clean_source: bool = False) -> dict:
    """自动收集结构化测试结果（JUnit XML）、不可变 Git 源码快照及证据文件哈希，写入 evidence/collected.json。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    git_info = _git_info(repo_path) if include_git else None
    if require_clean_source:
        if not git_info or not git_info.get("candidate_commit") or not git_info.get("source_clean"):
            raise ValueError(
                f"工作树存在未提交的非交付源码变更或缺少 HEAD，拒绝采集验收证据: {(git_info or {}).get('dirty_source_paths')}"
            )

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
                _append_oplog(log_path, {
                    "op_id": oid,
                    "timestamp": _now_iso(),
                    "phase": "committed",
                    "action": "reconcile_task",
                    "actor": actor,
                    "after_revision": op.get("after_revision"),
                    "refresh_derived": bool(op.get("refresh_derived", True)),
                    "reconciled_by_state_revision": op.get("reconciled_by_state_revision"),
                })
                committed_reconciled.append(oid)
        for op in oplog["pending_derived_refresh"]:
            oid = op.get("op_id")
            if isinstance(oid, str) and oid not in pending_refresh_ids:
                pending_refresh_ids.append(oid)

    refreshed = agg.refresh_ancestors(
        repo_path, project_id, workspace=ws, write=True, update_readme=update_readme,
    )
    for oid in pending_refresh_ids:
        _append_oplog(log_path, {
            "op_id": oid,
            "timestamp": _now_iso(),
            "phase": "derived_refreshed",
            "action": "reconcile_task",
            "actor": actor,
            "written": refreshed.get("written", []),
        })
    post_oplog = inspect_oplog(repo_path, project_id, task_id)
    return {
        "schema_version": 1,
        "project_id": project_id,
        "task_id": task_id,
        "rolled_back_ops": rolled_back,
        "reconciled_committed_ops": committed_reconciled,
        "refreshed_pending_ops": pending_refresh_ids,
        "refreshed": refreshed,
        "consistent": post_oplog["consistent"],
        "inconsistencies": post_oplog["inconsistencies"],
    }


def recover_task(repo, project_id: str, task_id: str, *,
                 max_retries: int = 3,
                 authorized: bool = False,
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
    if not authorized and not reconcile_only:
        raise ValueError("恢复任务执行需要显式授权（authorized=True）")

    repo_path = Path(repo).expanduser().resolve(strict=True)
    ws = Path(workspace).expanduser().resolve() if workspace else None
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

    with storage.file_lock_retry(storage.safe_path(task_dir, ".vl-task.lock")):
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

            # 若旧租约已过期，显式释放旧过期租约（保留单调 lease_epoch 供 fencing）
            if claim_expired:
                scheduler.release_claim(repo_path, project_id, task_id, owner_id=actor, force=True, workspace=ws)

            op_id = uuid.uuid4().hex
            updated = dict(state)
            updated["status"] = "running"
            updated["revision"] = int(state.get("revision", 0)) + 1
            updated["updated_at"] = _today_iso()
            updated["retry_count"] = retry_count
            updated["nodes"] = nodes
            if active is not None and active.get("owner_id") == actor:
                updated["active_lease"] = {
                    "owner_id": actor,
                    "lease_token": active.get("lease_token"),
                    "lease_epoch": active.get("lease_epoch"),
                }
            else:
                updated.pop("active_lease", None)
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
        try:
            _append_oplog(log_path, {
                "op_id": op_id,
                "timestamp": _now_iso(),
                "phase": "derived_refreshed",
                "action": "recover_task",
                "actor": actor,
                "written": refreshed.get("written", []),
            })
        except OSError:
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
    if idempotent_replay_op is not None:
        out["idempotent_replay"] = True
    return out
