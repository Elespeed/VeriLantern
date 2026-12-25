"""受控测试/仿真执行回执（F003）、分层回归门禁（F004）与工程自举验收审计（F001）。

本地信任边界声明（Trust Boundary）：
- ``engine_executed``（``local_engine_controlled_process``）：仅允许由本地 Elantio 引擎
  注册执行器（``execute_pytest_run`` / ``run_tiered_verification`` 与 ``execute_verilator_run``）
  直接拉起受控子进程生成；在 ``require_clean_source=True`` 时从冻结提交物化独立只读语义的
  临时 detached ``git worktree`` 执行，产物落盘于引擎独占的新目录（禁止复用已存在旧 XML），
  并同步写入引擎本地运行账本 ``.elantio/local/verification-runs/``。
  该边界用于防范旧报告复用、执行期间源码漂移、失败或全跳过冒充通过及仓外输入污染；
  不依赖外部签名服务。
- ``custom_command_unverified``：通用命令执行回执，仅作诊断留档，绝不冒充 ``engine_executed``。
- ``imported_unverified``（``external_unverified_import``）：外部导入的 JUnit 等报告文件，
  可保留追溯，但仅凭 mtime 与哈希绝不视为引擎受控执行证据，亦不可用于新验收。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath, PureWindowsPath
from xml.etree import ElementTree

from .. import config as vl_config
from .. import runner
from . import context_builder, paths as layout, scheduler, state_aggregator as agg, storage


_LOCAL_EVIDENCE_PATH = re.compile(
    r"""(?<![\w/\\>])(?:file://)?(?:[a-z]:[\\/]|/(?:home|Users|tmp|mnt|var/tmp)(?:/|(?=$|[\s"'])))"""
    r"""[^"'\r\n;|<>\[\](),]*""",
    re.IGNORECASE,
)
_CREDENTIAL_NAME = r"password|passwd|token|secret|api[_-]?key|authorization"
_CREDENTIAL_KEY = re.compile(rf"(?:^|[._-])(?:{_CREDENTIAL_NAME}|private[_-]?key)(?:$|[._-])", re.I)
_CREDENTIAL_ASSIGNMENT = re.compile(
    rf"""(?i)((?<![a-z0-9])(?:{_CREDENTIAL_NAME})["']?[ \t]*[:=][ \t]*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:(?:Bearer|Basic)[ \t]+)?[^\s"';|]+)"""
)
_CREDENTIAL_FLAG = re.compile(
    rf"""(?i)((?<![\w-])--?(?:{_CREDENTIAL_NAME})[ \t]+)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"';|]+)"""
)
_TOKEN_VALUE = re.compile(r"(?i)\b(?:Bearer[ \t]+[A-Za-z0-9._~+/=-]+|(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]+)")
_PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S)
_PUBLIC_RECEIPT_FIELDS = (
    "schema_version", "run_id", "tier", "verification_mode", "candidate_commit", "source_clean",
    "exit_code", "all_passed", "passed", "failed", "skipped", "duration_s",
    "evidence_trust_level", "evidence_origin", "trust_boundary",
)
_PUBLIC_ENVIRONMENT_FIELDS = (
    "os_name", "system", "platform", "python_version", "python_executable", "pytest_version",
    "verilator_requested", "verilator_available", "verilator_version", "uvm_home_configured",
    "execution_target", "wsl_distro", "host_os",
)


def sanitize_evidence_payload(payload, *, repo_root=None, extra_roots=None):
    """递归替换证据中的凭据和本机路径，保留原始对象。"""
    roots = [(sys.executable, "<PYTHON_EXECUTABLE>")]
    if repo_root:
        roots.append((str(repo_root), "<REPO_ROOT>"))
    roots.extend((str(root), "<LOCAL_PATH>") for root in (extra_roots or ()) if root)
    patterns = []
    for root, replacement in sorted(roots, key=lambda pair: -len(pair[0])):
        root = root.rstrip("/\\")
        if not root:
            continue
        windows = PureWindowsPath(root).is_absolute()
        expression = r"[\\/]".join(re.escape(part) for part in re.split(r"[\\/]", root))
        patterns.append((re.compile(
            rf"""(?<![\w/\\])(?:file://)?{expression}(?=$|[\\/:"'\s;|,)\]>])""",
            re.IGNORECASE if windows else 0,
        ), replacement))

    def scrub(value):
        if isinstance(value, str):
            value = _PRIVATE_KEY_BLOCK.sub("[REDACTED_PRIVATE_KEY]", value)
            value = _CREDENTIAL_ASSIGNMENT.sub(r"\1[REDACTED]", value)
            value = _CREDENTIAL_FLAG.sub(r"\1[REDACTED]", value)
            value = _TOKEN_VALUE.sub("[REDACTED]", value)
            value = context_builder.redact_sensitive(value)
            for pattern, replacement in patterns:
                value = pattern.sub(replacement, value)
            return _LOCAL_EVIDENCE_PATH.sub("<LOCAL_PATH>", value)
        if isinstance(value, dict):
            return {
                scrub(key): "[REDACTED]" if isinstance(key, str) and _CREDENTIAL_KEY.search(key) else scrub(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, tuple):
            return tuple(scrub(item) for item in value)
        return value

    return scrub(payload)


def export_sanitized_receipt(receipt_path, output_path=None, *, repo_root=None):
    """仅导出公开摘要字段，并记录原始回执字节的哈希。"""
    receipt_path = Path(receipt_path)
    raw = receipt_path.read_bytes()
    receipt = storage.parse_doc_bytes(raw, ".json", str(receipt_path))
    if receipt.get("sanitized_export") is True:
        raise ValueError("必须从原始回执导出")
    tests = receipt.get("tests")
    start_git = receipt.get("start_git")
    summary = {}
    for source, keys in (
        (tests, ("all_passed", "passed", "failed", "skipped")),
        (start_git, ("candidate_commit", "source_clean")),
        (receipt, _PUBLIC_RECEIPT_FIELDS),
    ):
        if isinstance(source, dict):
            summary.update({
                key: source[key] for key in keys
                if key in source and type(source[key]) in (str, int, float, bool, type(None))
            })
    if "duration_s" not in summary and type(receipt.get("elapsed_seconds")) in (int, float):
        summary["duration_s"] = receipt["elapsed_seconds"]
    targets = receipt.get("targets", receipt.get("selected_targets"))
    if targets is None and isinstance(receipt.get("target"), str):
        targets = [receipt["target"]]
    command = receipt.get("command")
    if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
        summary["command"] = [
            "[REDACTED]" if i and re.fullmatch(rf"--?(?:{_CREDENTIAL_NAME})", command[i - 1], re.I) else arg
            for i, arg in enumerate(command)
        ]
    elif isinstance(command, str):
        summary["command"] = command
    if isinstance(targets, list) and all(isinstance(target, str) for target in targets):
        summary["targets"] = targets
    environment = receipt.get("environment")
    if isinstance(environment, dict):
        summary["environment"] = {
            key: environment[key] for key in _PUBLIC_ENVIRONMENT_FIELDS
            if key in environment and type(environment[key]) in (str, int, float, bool, type(None))
        }
    result = sanitize_evidence_payload(summary, repo_root=repo_root)
    result.update(sanitized_export=True, privacy_boundary="sanitized_public_export",
                  source_raw_receipt_sha256=hashlib.sha256(raw).hexdigest())
    if output_path is not None:
        content = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with Path(output_path).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    return result


EVIDENCE_ORIGIN_ENGINE = "engine_executed"
EVIDENCE_ORIGIN_IMPORTED = "imported_unverified"
EVIDENCE_ORIGIN_CUSTOM = "custom_command_unverified"
TRUST_BOUNDARY_LOCAL_ENGINE = "local_engine_controlled_process"
TRUST_BOUNDARY_EXTERNAL_IMPORT = "external_unverified_import"
TRUSTED_RUNNER_KINDS = frozenset({"pytest", "verilator"})

# 按分层回归规模设置默认超时：避免 L3_full 在 Windows 等环境下因沿用 600s 导致无效超时
DEFAULT_TIER_TIMEOUTS: dict[str, float] = {
    "L1_smoke": 180.0,
    "L2_targeted": 600.0,
    "L3_full": 1800.0,
}

# 影响全仓测试行为的全局配置文件：变更时禁止任务作用域级证据继承，保守触发重测
GLOBAL_INHERITANCE_SENSITIVE_PATHS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    ".python-version",
    "requirements.txt",
    "uv.lock",
    "poetry.lock",
    ".elantio/policy.yaml",
    "tests/conftest.py",
    "make/elantio.mk",
    "make/verilantern.mk",
)


def default_timeout_for_tier(tier: str) -> float:
    """根据分层回归级别返回默认超时时间（秒）。"""
    key = (tier or "").strip()
    lower = key.lower()
    if lower in ("l1", "l1_smoke"):
        return DEFAULT_TIER_TIMEOUTS["L1_smoke"]
    if lower in ("l3", "l3_full"):
        return DEFAULT_TIER_TIMEOUTS["L3_full"]
    return DEFAULT_TIER_TIMEOUTS["L2_targeted"]

# L1 smoke：覆盖既有核心能力（Git/资源、建档、状态/调度、上下文/恢复、预算、仿真与调试入口）的轻量确定性子集
L1_SMOKE_TARGETS: tuple[str, ...] = (
    "tests/unit/test_git_manager.py::test_create_isolated_and_idempotent",
    "tests/unit/test_git_manager.py::test_project_delivery_fast_forward_and_repeat",
    "tests/unit/test_resources.py::test_measure_shared_links",
    "tests/unit/test_resources.py::test_minimal_archive_retains_checkpoint_and_respects_dependencies",
    "tests/unit/test_managed_storage.py::test_managed_task_creation_is_separate_from_runtime",
    "tests/unit/test_managed_storage.py::test_nested_managed_project_and_task_registration",
    "tests/unit/test_activation_cli.py::test_unified_lifecycle_commands_parse",
    "tests/unit/test_state_aggregator.py::test_recursive_aggregation_idempotent_and_rebuildable",
    "tests/unit/test_scheduler.py::test_task_and_node_dag_detects_cycles_missing_and_illegal_refs",
    "tests/unit/test_scheduler.py::test_upstream_change_invalidates_downstream_evidence_transitively",
    "tests/unit/test_context_builder.py::test_context_builder_on_demand_redaction_and_formats",
    "tests/unit/test_lifecycle.py::test_recover_interrupt_retry_limit_stale_rerun_and_oplog_reconciliation",
    "tests/unit/test_agent_budget.py::test_budget_no_hardcoded_models_or_prices_and_unknown_usage_semantics",
    "tests/unit/test_diagnostics.py::test_first_error_retained_after_warning_budget",
    "tests/unit/test_wave.py::test_window_and_truncation",
    "tests/unit/test_runner_control.py::test_cancel_active_managed_process",
    "tests/unit/test_policy.py::test_candidate_defaults_and_recursive_escalation_detection",
    "tests/unit/test_publication.py::test_protected_branch",
    "tests/unit/test_review_protocol.py::test_rounds_are_append_only_and_summary_is_derived",
    "tests/unit/test_delivery_receipt.py::test_collects_verified_runs_reviews_and_publication",
    "tests/unit/test_github_handoff.py::test_message_protocol",
    "tests/unit/test_capability_registry.py::test_cache_is_byte_stable_and_incremental_matches_full",
    "tests/integration/test_run.py::test_smoke_and_trace",
    "tests/integration/test_debug_loop.py::test_debug_reproduce_repair_and_regression",
)

TIER_ALIASES: dict[str, str] = {
    "l0": "L0_static",
    "l0_static": "L0_static",
    "static": "L0_static",
    "l1": "L1_smoke",
    "l1_smoke": "L1_smoke",
    "smoke": "L1_smoke",
    "l2": "L2_targeted",
    "l2_targeted": "L2_targeted",
    "targeted": "L2_targeted",
    "l3": "L3_full",
    "l3_full": "L3_full",
    "full": "L3_full",
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _repo_rel(repo_path: Path, target: Path) -> str:
    resolved_repo = repo_path.resolve(strict=True)
    resolved_target = target.resolve()
    rel = resolved_target.relative_to(resolved_repo).as_posix()
    storage.safe_path(resolved_repo, rel)
    return rel


def _resolve_verilator_executable(verilator: str, env: dict[str, str] | None = None) -> tuple[str, str | None]:
    """基于与子进程一致的环境解析 Verilator 路径，避免探测与运行使用不同二进制。"""
    candidate = verilator.strip() if isinstance(verilator, str) and verilator.strip() else "verilator"
    if os.sep in candidate or (os.altsep and os.altsep in candidate):
        p = Path(candidate).expanduser()
        if p.is_file():
            resolved = str(p.resolve())
            return resolved, resolved
        return candidate, None
    path_env = (env or os.environ).get("PATH")
    found = shutil.which(candidate, path=path_env)
    return (found or candidate), found


def _probe_environment(repo_path: Path, verilator: str = "verilator", *,
                       env: dict[str, str] | None = None, probe_verilator: bool = True) -> dict:
    """采集当前测试执行环境信息（与子进程共用同一环境，不泄露敏感路径或密钥）。"""
    effective_env = env if env is not None else os.environ
    try:
        pytest_ver = version("pytest")
    except PackageNotFoundError:
        pytest_ver = None
    _, ver_found = _resolve_verilator_executable(verilator, dict(effective_env)) if probe_verilator else (None, None)
    verilator_ver = runner._version(ver_found, repo_path, 5, env=dict(effective_env)) if ver_found else None
    return {
        "os_name": os.name,
        "system": platform.system(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "pytest_version": pytest_ver,
        "verilator_requested": verilator,
        "verilator_available": bool(ver_found and verilator_ver),
        "verilator_version": verilator_ver,
        "uvm_home_configured": bool(str(effective_env.get("UVM_HOME", "")).strip()),
    }


class GitSuppliedLedgerError(ValueError):
    """本地运行账本路径已进入 Git 索引或 HEAD。"""

    def __init__(self) -> None:
        super().__init__("检测到受 Git 跟踪或暂存的伪造本地运行账本，拒绝采信")


def _local_ledger_path(repo_path: Path, run_id: str) -> Path:
    from . import lifecycle

    rel = f".elantio/local/verification-runs/{storage._id(run_id)}.json"
    rel_cf = rel.casefold()
    idx_rc, idx_out = lifecycle._git_run_raw(repo_path, "ls-files", "-z")
    if idx_rc != 0:
        raise ValueError("无法核验本地运行账本的 Git 索引状态")
    if any(item.casefold() == rel_cf for item in idx_out.split("\0") if item):
        raise GitSuppliedLedgerError
    head_rc, head_out = lifecycle._git_run_raw(repo_path, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    if head_rc == 0:
        if any(item.casefold() == rel_cf for item in head_out.split("\0") if item):
            raise GitSuppliedLedgerError
    elif head_rc != 128:
        raise ValueError("无法核验本地运行账本的 Git HEAD 来源")
    return storage.safe_path(repo_path, rel)


def _repo_common_dir_sha256(repo_path: Path) -> str:
    from . import policy
    return hashlib.sha256(policy._path_identity(storage._common_dir(repo_path)).encode("utf-8")).hexdigest()


def _record_local_run_ledger(repo_path: Path, receipt_rel: str, receipt_sha: str, receipt: dict) -> None:
    """将引擎本次受控执行摘要登记至仓库本地运行账本 `.elantio/local/verification-runs/`。"""
    run_id = receipt["run_id"]
    ledger_file = _local_ledger_path(repo_path, run_id)
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    storage.write_doc(ledger_file, {
        "schema_version": 1,
        "run_id": run_id,
        "repo_common_dir_sha256": _repo_common_dir_sha256(repo_path),
        "runner_kind": receipt.get("runner_kind"),
        "evidence_origin": receipt.get("evidence_origin"),
        "project_id": receipt.get("project_id"),
        "task_id": receipt.get("task_id"),
        "tier": receipt.get("tier"),
        "selected_targets": receipt.get("selected_targets", []),
        "isolated_snapshot": bool(receipt.get("isolated_snapshot")),
        "candidate_commit": (receipt.get("start_git") or {}).get("candidate_commit"),
        "source_snapshot_sha256": (receipt.get("start_git") or {}).get("source_snapshot_sha256"),
        "receipt_path": receipt_rel,
        "receipt_sha256": receipt_sha,
        "all_passed": receipt.get("all_passed"),
        "recorded_at": _now_utc().isoformat(),
    })


@contextmanager
def _isolated_snapshot_worktree(repo_path: Path, commit_sha: str):
    """从不可变冻结提交物化临时 detached git worktree，隔离用户可写工作树并在退出时彻底清理。"""
    from . import lifecycle

    wt_parent = Path(tempfile.mkdtemp(prefix="vl-verify-wt-"))
    wt_dir = wt_parent / "checkout"
    rc, out = lifecycle._git_run(repo_path, "worktree", "add", "--detach", str(wt_dir), commit_sha)
    if rc != 0:
        shutil.rmtree(wt_parent, ignore_errors=True)
        raise ValueError(f"无法为冻结提交 {commit_sha[:12]} 创建隔离只读工作树: {out}")
    try:
        yield wt_dir
    finally:
        # 只移除本次创建的工作树。另一宿主的绝对路径在当前系统上可能不可解析。
        lifecycle._git_run(repo_path, "worktree", "remove", "--force", str(wt_dir))
        shutil.rmtree(wt_parent, ignore_errors=True)


def parse_junit_xml(xml_path: Path) -> dict:
    """解析 JUnit XML，返回详细统计、跳过原因及按模块聚合的用例结果。"""
    root = ElementTree.parse(xml_path).getroot()
    cases = root.findall(".//testcase")
    failed = 0
    errors = 0
    skipped = 0
    passed = 0
    skip_reasons: list[dict] = []
    by_module: dict[str, dict[str, int]] = {}
    for case in cases:
        classname = str(case.attrib.get("classname") or "")
        name = str(case.attrib.get("name") or "")
        mod_key = classname.split("::", 1)[0]
        bucket = by_module.setdefault(mod_key, {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0})
        bucket["total"] += 1
        fail_el = case.find("failure")
        err_el = case.find("error")
        skip_el = case.find("skipped")
        if fail_el is not None:
            failed += 1
            bucket["failed"] += 1
        elif err_el is not None:
            errors += 1
            bucket["errors"] += 1
        elif skip_el is not None:
            skipped += 1
            bucket["skipped"] += 1
            msg = str(skip_el.attrib.get("message") or (skip_el.text or "")).strip()
            skip_reasons.append({"case": f"{classname}::{name}" if classname else name, "reason": msg or "skipped"})
        else:
            passed += 1
            bucket["passed"] += 1
    return {
        "total": len(cases),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "skip_reasons": skip_reasons,
        "by_module": dict(sorted(by_module.items())),
    }


def _test_file_to_module_prefix(rel_path: str) -> str:
    norm = PurePosixPath(rel_path.replace("\\", "/")).as_posix().lstrip("./")
    if norm.endswith(".py"):
        norm = norm[:-3]
    return norm.replace("/", ".")


def check_aggregated_coverage(parsed_junits: list[dict], required_test_files: list[str] | tuple[str, ...]) -> dict:
    """跨多份已验证运行回执汇总测试覆盖，确保任务声明的每个 test_file 均至少有 1 项通过且零失败/零错误。"""
    merged_by_module: dict[str, dict[str, int]] = {}
    for pj in parsed_junits:
        for mod, counts in (pj.get("by_module") or {}).items():
            bucket = merged_by_module.setdefault(mod, {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0})
            for key in ("total", "passed", "failed", "errors", "skipped"):
                bucket[key] += int(counts.get(key, 0))

    covered: dict[str, dict] = {}
    missing_or_failed: list[str] = []
    for rel in sorted(set(required_test_files)):
        prefix = _test_file_to_module_prefix(rel)
        matched = {
            mod: counts
            for mod, counts in merged_by_module.items()
            if mod == prefix or mod.startswith(prefix + ".")
        }
        tot = sum(c["total"] for c in matched.values())
        pas = sum(c["passed"] for c in matched.values())
        fai = sum(c["failed"] for c in matched.values())
        err = sum(c["errors"] for c in matched.values())
        skp = sum(c["skipped"] for c in matched.values())
        ok = pas >= 1 and fai == 0 and err == 0
        covered[rel] = {
            "module_prefix": prefix,
            "total": tot,
            "passed": pas,
            "failed": fai,
            "errors": err,
            "skipped": skp,
            "covered_passed": ok,
        }
        if not ok:
            missing_or_failed.append(
                f"{rel} (total={tot}, passed={pas}, failed={fai}, errors={err}, skipped={skp})"
            )
    return {
        "all_covered": len(missing_or_failed) == 0,
        "details": covered,
        "missing_or_failed": missing_or_failed,
    }


def _validate_pytest_target(exec_root: Path, target: str) -> str:
    """校验 pytest 目标位于仓库内部（拒绝绝对路径或路径穿越）。"""
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"无效 pytest 目标: {target!r}")
    file_part = target.split("::", 1)[0].replace("\\", "/")
    checked = storage.safe_path(exec_root, file_part)
    if not checked.exists():
        raise ValueError(f"pytest 目标不存在于快照内: {target}")
    rel = checked.relative_to(exec_root.resolve()).as_posix()
    if "::" in target:
        return f"{rel}::{target.split('::', 1)[1]}"
    return rel


def _prepare_fresh_output(repo_path: Path, default_dir: Path, raw: Path | str | None, default_name: str, *,
                          reserve_file: bool = True) -> Path:
    """分配本次运行独占产物路径并以 O_CREAT|O_EXCL 原子占位，防止并发冲突、重用旧文件或同次运行路径重叠。"""
    if raw is None:
        out = storage.safe_path(default_dir, default_name)
    else:
        candidate = Path(raw)
        if not candidate.is_absolute():
            out = storage.safe_path(repo_path, candidate)
        else:
            out = storage.safe_path(repo_path, _repo_rel(repo_path, candidate))
    out.parent.mkdir(parents=True, exist_ok=True)
    if reserve_file:
        try:
            fd = os.open(str(out), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError as exc:
            raise ValueError(f"运行产物目标已存在或路径冲突，禁止复用旧文件路径: {out}") from exc
    elif out.exists():
        raise ValueError(f"运行产物目录已存在，禁止复用旧路径: {out}")
    return out


def execute_pytest_run(
    repo,
    project_id: str,
    task_id: str,
    *,
    targets: list[str] | tuple[str, ...],
    tier: str = "L2_targeted",
    timeout: float | None = None,
    require_clean_source: bool = True,
    log_path: Path | str | None = None,
    junit_xml: Path | str | None = None,
    receipt_path: Path | str | None = None,
    verilator: str = "verilator",
    isolate_snapshot: bool | None = None,
) -> dict:
    """受控 pytest 引擎执行器：独占输出目录、冻结配置环境，并在干净快照上物化隔离 worktree 运行。"""
    from . import lifecycle

    if not targets:
        raise ValueError("pytest 目标列表不能为空")
    timeout = default_timeout_for_tier(tier) if timeout is None else float(timeout)
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    start_git = lifecycle._git_info(repo_path)
    if require_clean_source:
        if not start_git.get("status_ok") or not start_git.get("candidate_commit"):
            raise ValueError("当前仓库缺少有效 HEAD 或 Git 状态探测失败，拒绝启动受控验收测试")
        if not start_git.get("source_clean"):
            raise ValueError(
                f"工作树包含未提交的非交付源码变更，拒绝启动受控验收测试: {start_git.get('dirty_source_paths')}"
            )

    if require_clean_source and isolate_snapshot is False:
        raise ValueError("require_clean_source=True 时禁止关闭冻结快照隔离执行（isolate_snapshot 不能为 False）")
    use_isolation = True if require_clean_source else bool(isolate_snapshot)
    if tier == "L3_full" and not use_isolation:
        raise ValueError("L3_full 全量回归必须启用 --require-clean-source 并在冻结隔离快照上运行")
    if use_isolation and (not start_git.get("candidate_commit") or not start_git.get("source_clean")):
        raise ValueError("启用快照隔离执行要求当前工作树源码干净且存在有效 HEAD")

    now = _now_utc()
    run_id = f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:10]}"
    run_dir = storage.safe_path(task_dir, f"evidence/runs/{run_id}")
    run_dir.mkdir(parents=True, exist_ok=False)

    log_file = _prepare_fresh_output(repo_path, run_dir, log_path, "pytest.txt")
    junit_file = _prepare_fresh_output(repo_path, run_dir, junit_xml, "junit.xml")
    rec_file = _prepare_fresh_output(repo_path, run_dir, receipt_path, "receipt.json")
    if len({log_file.resolve(), junit_file.resolve(), rec_file.resolve()}) != 3:
        raise ValueError("单次运行的 log、junit 与 receipt 输出路径必须互不相同")

    def _run_in_root(exec_root: Path) -> tuple[dict, list[str], dict, list[str]]:
        validated_targets = [_validate_pytest_target(exec_root, t) for t in targets]
        if tier == "L3_full" and validated_targets != ["tests"]:
            raise ValueError(f"L3_full 全量回归必须以完整 ['tests'] 作为唯一选测目标，拒绝子集: {validated_targets}")
        # 冻结影响选测与工具发现的子进程环境（清除 PYTEST_ADDOPTS，统一 VERILATOR 与 PYTHONPATH）
        run_env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
        run_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        src_path = str(exec_root / "src")
        run_env["PYTHONPATH"] = src_path
        run_env.setdefault("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        ver_cmd, _ = _resolve_verilator_executable(verilator, run_env)
        run_env["VERILATOR"] = ver_cmd
        env_info = _probe_environment(exec_root, verilator=ver_cmd, env=run_env)

        argv = [
            sys.executable, "-B", "-m", "pytest",
            "-q", "-p", "no:cacheprovider", "-rs",
            f"--junitxml={junit_file}",
            "--", *validated_targets,
        ]
        exec_st = runner._execute(argv, exec_root, log_file, float(timeout), env=run_env)

        iso_drift: list[str] = []
        if use_isolation:
            wt_git = lifecycle._git_info(exec_root)
            if not wt_git.get("status_ok"):
                iso_drift.append("isolated_worktree_git_probe_failed")
            if not wt_git.get("clean"):
                iso_drift.append(f"isolated_worktree_mutated:{wt_git.get('dirty_paths')}")
            if wt_git.get("candidate_commit") != start_git.get("candidate_commit"):
                iso_drift.append("isolated_worktree_commit_changed")
            if wt_git.get("candidate_tree") != start_git.get("candidate_tree"):
                iso_drift.append("isolated_worktree_tree_changed")
        return exec_st, validated_targets, env_info, iso_drift

    if use_isolation:
        with _isolated_snapshot_worktree(repo_path, start_git["candidate_commit"]) as wt_dir:
            exec_status, validated_targets, environment, iso_drift = _run_in_root(wt_dir)
    else:
        exec_status, validated_targets, environment, iso_drift = _run_in_root(repo_path)

    finished_at = _now_utc().isoformat()
    end_git = lifecycle._git_info(repo_path)

    drift_reasons = list(iso_drift)
    if not start_git.get("status_ok") or not end_git.get("status_ok"):
        drift_reasons.append("git_status_probe_failed")
    if start_git.get("source_clean") is not True:
        drift_reasons.append("start_source_dirty")
    if end_git.get("source_clean") is not True:
        drift_reasons.append(f"end_source_dirty:{end_git.get('dirty_source_paths')}")
    if start_git.get("candidate_commit") != end_git.get("candidate_commit"):
        drift_reasons.append(
            f"commit_changed:{start_git.get('candidate_commit')}->{end_git.get('candidate_commit')}"
        )
    if start_git.get("source_snapshot_sha256") != end_git.get("source_snapshot_sha256"):
        drift_reasons.append("source_snapshot_changed_during_run")
    drifted = bool(drift_reasons)

    artifacts: dict[str, dict] = {
        "log": {
            "path": _repo_rel(repo_path, log_file),
            "exists": log_file.is_file(),
            "bytes": log_file.stat().st_size if log_file.is_file() else None,
            "sha256": _sha_file(log_file) if log_file.is_file() else None,
        },
        "junit": {
            "path": _repo_rel(repo_path, junit_file),
            "exists": junit_file.is_file(),
            "bytes": junit_file.stat().st_size if junit_file.is_file() else None,
            "sha256": _sha_file(junit_file) if junit_file.is_file() else None,
        },
    }

    parsed_tests: dict | None = None
    junit_parse_error: str | None = None
    if junit_file.is_file():
        try:
            parsed = parse_junit_xml(junit_file)
            parsed_tests = {
                "source": junit_file.name,
                "junit_sha256": artifacts["junit"]["sha256"],
                "total": parsed["total"],
                "passed": parsed["passed"],
                "failed": parsed["failed"],
                "errors": parsed["errors"],
                "skipped": parsed["skipped"],
                "skip_reasons": parsed["skip_reasons"],
                "all_passed": (
                    exec_status["exit_code"] == 0
                    and not exec_status["timed_out"]
                    and "launch_error" not in exec_status
                    and not drifted
                    and parsed["passed"] > 0
                    and parsed["failed"] == 0
                    and parsed["errors"] == 0
                ),
            }
        except ElementTree.ParseError as exc:
            junit_parse_error = f"JUnit XML 解析失败: {exc}"
    else:
        junit_parse_error = "执行结束后未生成预期 JUnit XML 产物"

    overall_passed = bool(
        exec_status["exit_code"] == 0
        and not exec_status["timed_out"]
        and "launch_error" not in exec_status
        and not drifted
        and junit_parse_error is None
        and parsed_tests is not None
        and parsed_tests["all_passed"] is True
    )

    receipt = {
        "schema_version": 1,
        "kind": "verification_run",
        "runner_kind": "pytest",
        "evidence_origin": EVIDENCE_ORIGIN_ENGINE,
        "trust_boundary": TRUST_BOUNDARY_LOCAL_ENGINE,
        "isolated_snapshot": use_isolation,
        "run_id": run_id,
        "tier": tier,
        "project_id": project_id,
        "task_id": task_id,
        "selected_targets": validated_targets,
        "started_at": now.isoformat(),
        "finished_at": finished_at,
        "command": list(exec_status["argv"]),
        "cwd": ".",
        "environment": environment,
        "start_git": start_git,
        "end_git": end_git,
        "source_drifted_during_run": drifted,
        "drift_reasons": drift_reasons,
        "exit_code": exec_status["exit_code"],
        "timed_out": bool(exec_status["timed_out"]),
        "elapsed_seconds": exec_status["elapsed_seconds"],
        "launch_error": exec_status.get("launch_error"),
        "junit_parse_error": junit_parse_error,
        "tests": parsed_tests,
        "artifacts": artifacts,
        "all_passed": overall_passed,
    }
    storage.write_doc(rec_file, receipt)
    rec_rel = _repo_rel(repo_path, rec_file)
    rec_sha = _sha_file(rec_file)
    _record_local_run_ledger(repo_path, rec_rel, rec_sha, receipt)
    return {
        "receipt_path": rec_rel,
        "receipt_sha256": rec_sha,
        "receipt": receipt,
    }


def execute_test_run(
    repo,
    project_id: str,
    task_id: str,
    *,
    argv: list[str] | tuple[str, ...],
    junit_xml: Path | str | None = None,
    log_path: Path | str | None = None,
    receipt_path: Path | str | None = None,
    cwd: Path | str | None = None,
    timeout: float = 600.0,
    tier: str = "custom",
    env: dict[str, str] | None = None,
    require_clean_source: bool = True,
    verilator: str = "verilator",
) -> dict:
    """通用命令诊断执行器：产出 `custom_command_unverified` 诊断回执，绝不可冒充 `engine_executed` 验收证据。"""
    from . import lifecycle

    if not argv:
        raise ValueError("执行命令 argv 不能为空")
    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    start_git = lifecycle._git_info(repo_path)
    if require_clean_source:
        if not start_git.get("status_ok") or not start_git.get("candidate_commit") or not start_git.get("source_clean"):
            raise ValueError(
                f"工作树包含未提交的非交付源码变更或缺少 HEAD: {start_git.get('dirty_source_paths')}"
            )

    now = _now_utc()
    run_id = f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:10]}"
    run_dir = storage.safe_path(task_dir, f"evidence/runs/{run_id}")
    run_dir.mkdir(parents=True, exist_ok=False)

    log_file = _prepare_fresh_output(repo_path, run_dir, log_path, "command.log")
    junit_file = _prepare_fresh_output(repo_path, run_dir, junit_xml, "junit.xml") if junit_xml is not None else None
    rec_file = _prepare_fresh_output(repo_path, run_dir, receipt_path, "receipt.json")

    if cwd is not None:
        cwd_p = Path(cwd).expanduser().resolve(strict=True)
        _repo_rel(repo_path, cwd_p)
        run_cwd = cwd_p
    else:
        run_cwd = repo_path
    environment = _probe_environment(repo_path, verilator=verilator, env=env)

    exec_status = runner._execute(list(argv), run_cwd, log_file, float(timeout), env=env)
    finished_at = _now_utc().isoformat()
    end_git = lifecycle._git_info(repo_path)

    drift_reasons: list[str] = []
    if not start_git.get("status_ok") or not end_git.get("status_ok"):
        drift_reasons.append("git_status_probe_failed")
    if start_git.get("source_clean") is not True or end_git.get("source_clean") is not True:
        drift_reasons.append("source_dirty_during_run")
    if start_git.get("candidate_commit") != end_git.get("candidate_commit"):
        drift_reasons.append("commit_changed_during_run")
    if start_git.get("source_snapshot_sha256") != end_git.get("source_snapshot_sha256"):
        drift_reasons.append("source_snapshot_changed_during_run")
    drifted = bool(drift_reasons)

    artifacts: dict[str, dict] = {
        "log": {
            "path": _repo_rel(repo_path, log_file),
            "exists": log_file.is_file(),
            "bytes": log_file.stat().st_size if log_file.is_file() else None,
            "sha256": _sha_file(log_file) if log_file.is_file() else None,
        }
    }
    parsed_tests = None
    if junit_file is not None:
        artifacts["junit"] = {
            "path": _repo_rel(repo_path, junit_file),
            "exists": junit_file.is_file(),
            "bytes": junit_file.stat().st_size if junit_file.is_file() else None,
            "sha256": _sha_file(junit_file) if junit_file.is_file() else None,
        }
        if junit_file.is_file():
            try:
                parsed = parse_junit_xml(junit_file)
                parsed_tests = {
                    "source": junit_file.name,
                    "junit_sha256": artifacts["junit"]["sha256"],
                    **parsed,
                    "all_passed": (
                        exec_status["exit_code"] == 0 and not exec_status["timed_out"]
                        and not drifted and parsed["passed"] > 0 and parsed["failed"] == 0 and parsed["errors"] == 0
                    ),
                }
            except ElementTree.ParseError:
                parsed_tests = None

    receipt = {
        "schema_version": 1,
        "kind": "verification_run",
        "runner_kind": "custom_command",
        "evidence_origin": EVIDENCE_ORIGIN_CUSTOM,
        "trust_boundary": TRUST_BOUNDARY_EXTERNAL_IMPORT,
        "isolated_snapshot": False,
        "run_id": run_id,
        "tier": tier,
        "project_id": project_id,
        "task_id": task_id,
        "started_at": now.isoformat(),
        "finished_at": finished_at,
        "command": list(argv),
        "cwd": _repo_rel(repo_path, run_cwd) if run_cwd != repo_path else ".",
        "environment": environment,
        "start_git": start_git,
        "end_git": end_git,
        "source_drifted_during_run": drifted,
        "drift_reasons": drift_reasons,
        "exit_code": exec_status["exit_code"],
        "timed_out": bool(exec_status["timed_out"]),
        "elapsed_seconds": exec_status["elapsed_seconds"],
        "launch_error": exec_status.get("launch_error"),
        "tests": parsed_tests,
        "artifacts": artifacts,
        "all_passed": False,
    }
    storage.write_doc(rec_file, receipt)
    return {
        "receipt_path": _repo_rel(repo_path, rec_file),
        "receipt_sha256": _sha_file(rec_file),
        "receipt": receipt,
    }


def _validate_filelist_within_root(
    resolved_root: Path,
    target_root: Path,
    filelist_path: Path,
    seen: set[tuple[Path, bool]],
    *,
    relative_to_file: bool = True,
) -> None:
    """按 Verilator 真实解析语义递归校验 -F/-f 清单：先用父清单基准定位子清单，再按子选项切换基准并按 (路径, 模式) 去重。"""
    import shlex

    fl_resolved = filelist_path.resolve(strict=True)
    if not fl_resolved.is_relative_to(resolved_root):
        raise ValueError(f"Verilator 文件清单超出快照边界: {filelist_path}")
    key = (fl_resolved, bool(relative_to_file))
    if key in seen:
        return
    seen.add(key)
    base_dir = fl_resolved.parent if relative_to_file else target_root.resolve(strict=True)
    for raw_line in fl_resolved.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.split("//", 1)[0].split("#", 1)[0].strip()
        if not line:
            continue
        tokens = shlex.split(line)
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            idx += 1
            # Verilator 选项解析对双横线与单横线等价处理（如 --f / --F / --y / --I / --v）
            norm_tok = "-" + tok[2:] if tok.startswith("--") and len(tok) > 2 else tok
            if norm_tok in {"-CFLAGS", "-LDFLAGS"} or norm_tok.startswith(("-CFLAGS=", "-LDFLAGS=")):
                raise ValueError(f"Verilator 文件清单禁止传入编译器/链接器注入选项: {tok!r}")
            if norm_tok in {"-f", "-F"} and idx < len(tokens):
                sub_raw = tokens[idx]
                idx += 1
                sub = (base_dir / sub_raw).resolve()
                _validate_filelist_within_root(
                    resolved_root, target_root, sub, seen, relative_to_file=(norm_tok == "-F"),
                )
            elif norm_tok in {"-y", "-I", "-v"} and idx < len(tokens):
                ref = (base_dir / tokens[idx]).resolve()
                idx += 1
                if not ref.is_relative_to(resolved_root):
                    raise ValueError(f"Verilator 文件清单包含仓外引用: {ref}")
            elif tok.startswith("+incdir+"):
                # Verilator +incdir+dir1+dir2 支持加号分隔多目录，逐段校验
                for seg in tok[len("+incdir+"):].split("+"):
                    if seg:
                        ref = (base_dir / seg).resolve()
                        if not ref.is_relative_to(resolved_root):
                            raise ValueError(f"Verilator 文件清单 +incdir+ 包含仓外目录: {ref}")
            elif norm_tok.startswith(("-I", "-y")) and len(norm_tok) > 2:
                val = norm_tok[2:]
                ref = (base_dir / val).resolve()
                if not ref.is_relative_to(resolved_root):
                    raise ValueError(f"Verilator 文件清单包含仓外目录或文件: {ref}")
            elif not tok.startswith(("-", "+")):
                ref = (base_dir / tok).resolve()
                if not ref.is_relative_to(resolved_root):
                    raise ValueError(f"Verilator 文件清单包含仓外源文件: {ref}")


def _is_unsafe_build_arg(arg: str) -> bool:
    """拒绝外部清单/包含/路径穿越/绝对路径或编译器注入标志（区分完整选项，避免误伤 --flatten 等合法选项）。"""
    norm = "-" + arg[2:] if arg.startswith("--") and len(arg) > 2 else arg
    if (norm in {"-f", "-F", "-y", "-I", "-v", "-CFLAGS", "-LDFLAGS"}
            or norm.startswith(("-CFLAGS=", "-LDFLAGS=", "-I", "-y"))
            or arg.startswith("+incdir+")
            or "/" in arg
            or "\\" in arg
            or ".." in arg):
        return True
    candidates = [arg]
    if "=" in arg:
        candidates.append(arg.split("=", 1)[1])
    for cand in candidates:
        if not cand:
            continue
        if os.path.isabs(cand) or PureWindowsPath(cand).is_absolute() or bool(PureWindowsPath(cand).anchor):
            return True
    return False


def _validate_target_within_root(root: Path, target: vl_config.Target) -> None:
    """确认 Verilator 目标配置、源文件、传递文件清单、runtime_files 与 build_args 均位于受控快照根目录内。"""
    resolved_root = root.resolve(strict=True)
    for path_item in (
        target.root,
        *target.sources,
        *target.include_dirs,
        *target.library_dirs,
        *target.filelists,
    ):
        resolved_item = Path(path_item).resolve()
        if not resolved_item.is_relative_to(resolved_root):
            raise ValueError(f"Verilator 输入超出受控快照根目录边界: {path_item}")
    seen_fl: set[tuple[Path, bool]] = set()
    for fl in target.filelists:
        _validate_filelist_within_root(resolved_root, target.root, Path(fl), seen_fl, relative_to_file=True)
    for rel in target.runtime_files:
        rt_file = storage.safe_path(target.root, rel)
        if not rt_file.resolve().is_relative_to(resolved_root):
            raise ValueError(f"Verilator runtime_file 超出受控快照根目录边界: {rel}")
    for arg in target.build_args:
        if not isinstance(arg, str):
            raise ValueError(f"Verilator build_args 含非法项: {arg!r}")
        if _is_unsafe_build_arg(arg):
            raise ValueError(f"Verilator 受控执行拒绝可能引入仓外输入的 build_arg: {arg!r}")


def execute_verilator_run(
    repo,
    project_id: str,
    task_id: str,
    *,
    config_path: Path | str,
    target_name: str,
    output_root: Path | str | None = None,
    receipt_path: Path | str | None = None,
    executable: str = "verilator",
    total_timeout: float | None = None,
    require_clean_source: bool = True,
    execution_target: str | None = None,
    wsl_distro: str | None = None,
) -> dict:
    """复用 runner.run_target 在受控快照边界内执行 Verilator 目标并产出 engine_executed 回执。"""
    from . import lifecycle

    repo_path = Path(repo).expanduser().resolve(strict=True)
    project_dir = storage.managed_project_dir(repo_path, project_id)
    task_dir = storage.safe_path(project_dir, f"tasks/{storage._id(task_id)}")
    if not task_dir.is_dir():
        raise ValueError(f"托管任务不存在: {project_id}/{task_id}")

    # 强制要求 config_path 位于仓库内部（拒绝仓外绝对路径）
    cfg_raw = Path(config_path)
    cfg_rel = _repo_rel(repo_path, cfg_raw) if cfg_raw.is_absolute() else storage.safe_path(repo_path, cfg_raw).relative_to(repo_path).as_posix()

    start_git = lifecycle._git_info(repo_path)
    if require_clean_source:
        if not start_git.get("status_ok") or not start_git.get("candidate_commit") or not start_git.get("source_clean"):
            raise ValueError(
                f"工作树存在未提交非交付源码变更或缺少 HEAD，拒绝执行 Verilator 受控验收: {start_git.get('dirty_source_paths')}"
            )

    now = _now_utc()
    run_id_prefix = f"verilator-{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    run_dir = storage.safe_path(task_dir, f"evidence/runs/{run_id_prefix}")
    run_dir.mkdir(parents=True, exist_ok=False)
    out_root = (
        storage.safe_path(run_dir, "verilator-out")
        if output_root is None
        else _prepare_fresh_output(repo_path, run_dir, output_root, "verilator-out", reserve_file=False)
    )
    out_root.mkdir(parents=True, exist_ok=False)
    rec_file = _prepare_fresh_output(repo_path, run_dir, receipt_path, "receipt.json")

    started_at = now.isoformat()
    iso_drift: list[str] = []

    def _exec_in(exec_root: Path):
        cfg_file = storage.safe_path(exec_root, cfg_rel)
        target = vl_config.load_target(cfg_file, target_name)
        _validate_target_within_root(exec_root, target)
        eff_target = execution_target if execution_target is not None else getattr(target, "execution_target", "native")
        eff_distro = wsl_distro if wsl_distro is not None else getattr(target, "wsl_distro", None)
        ver_cmd = executable if eff_target == "wsl" else _resolve_verilator_executable(executable)[0]
        env_info = _probe_environment(exec_root, verilator=ver_cmd, probe_verilator=eff_target != "wsl")
        res_file, sim_res = runner.run_target(
            target, out_root, ver_cmd, total_timeout=total_timeout,
            execution_target=eff_target, wsl_distro=eff_distro,
        )
        env_info.update(execution_target=eff_target, wsl_distro=eff_distro)
        if eff_target == "wsl":
            env_info.update(verilator_available=bool(sim_res.get("verilator_version")),
                            verilator_version=sim_res.get("verilator_version"))
        if require_clean_source:
            wt_git = lifecycle._git_info(exec_root)
            if not wt_git.get("clean") or wt_git.get("candidate_commit") != start_git.get("candidate_commit"):
                iso_drift.append("isolated_worktree_mutated_during_verilator_run")
        return res_file, sim_res, env_info

    if require_clean_source:
        with _isolated_snapshot_worktree(repo_path, start_git["candidate_commit"]) as wt_dir:
            result_file, sim_result, environment = _exec_in(wt_dir)
    else:
        result_file, sim_result, environment = _exec_in(repo_path)

    finished_at = _now_utc().isoformat()
    end_git = lifecycle._git_info(repo_path)

    drift_reasons = list(iso_drift)
    if not start_git.get("status_ok") or not end_git.get("status_ok"):
        drift_reasons.append("git_status_probe_failed")
    if start_git.get("source_clean") is not True or end_git.get("source_clean") is not True:
        drift_reasons.append("source_dirty_during_verilator_run")
    if start_git.get("candidate_commit") != end_git.get("candidate_commit"):
        drift_reasons.append("commit_changed_during_verilator_run")
    if start_git.get("source_snapshot_sha256") != end_git.get("source_snapshot_sha256"):
        drift_reasons.append("source_snapshot_changed_during_verilator_run")
    drifted = bool(drift_reasons)

    sim_dir = result_file.parent
    artifacts: dict[str, dict] = {
        "result": {
            "path": _repo_rel(repo_path, result_file),
            "exists": result_file.is_file(),
            "bytes": result_file.stat().st_size,
            "sha256": _sha_file(result_file),
        }
    }
    for key, rel_name in (sim_result.get("artifacts") or {}).items():
        if isinstance(rel_name, str):
            art_file = sim_dir / rel_name
            if art_file.is_file():
                artifacts[key] = {
                    "path": _repo_rel(repo_path, art_file),
                    "exists": True,
                    "bytes": art_file.stat().st_size,
                    "sha256": _sha_file(art_file),
                }

    sim_status = sim_result.get("status")
    stages = sim_result.get("stages") or {}
    last_stage = stages.get("simulation") or stages.get("build") or stages.get("lint") or {}
    exit_code = last_stage.get("exit_code")
    timed_out = bool(last_stage.get("timed_out", False))
    passed_count = 1 if (sim_status == "pass" and not drifted) else 0
    failed_count = 0 if sim_status == "pass" else 1
    overall_passed = bool(sim_status == "pass" and not drifted and exit_code == 0 and not timed_out)

    receipt = {
        "schema_version": 1,
        "kind": "verification_run",
        "runner_kind": "verilator",
        "evidence_origin": EVIDENCE_ORIGIN_ENGINE,
        "trust_boundary": TRUST_BOUNDARY_LOCAL_ENGINE,
        "isolated_snapshot": bool(require_clean_source),
        "run_id": sim_result["run_id"],
        "tier": "verilator_target",
        "execution_target": environment["execution_target"],
        "wsl_distro": environment["wsl_distro"],
        "project_id": project_id,
        "task_id": task_id,
        "target": target_name,
        "config_path": cfg_rel,
        "started_at": started_at,
        "finished_at": finished_at,
        "command": list(last_stage.get("argv") or [environment.get("verilator_requested") or executable]),
        "cwd": ".",
        "environment": environment,
        "start_git": start_git,
        "end_git": end_git,
        "source_drifted_during_run": drifted,
        "drift_reasons": drift_reasons,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": last_stage.get("elapsed_seconds", 0.0),
        "verilator_status": sim_status,
        "verilator_reason": sim_result.get("reason"),
        "tests": {
            "source": result_file.name,
            "total": 1,
            "passed": passed_count,
            "failed": failed_count,
            "errors": 0,
            "skipped": 0,
            "skip_reasons": [],
            "all_passed": overall_passed,
        },
        "artifacts": artifacts,
        "all_passed": overall_passed,
    }
    storage.write_doc(rec_file, receipt)
    rec_rel = _repo_rel(repo_path, rec_file)
    rec_sha = _sha_file(rec_file)
    _record_local_run_ledger(repo_path, rec_rel, rec_sha, receipt)
    return {
        "receipt_path": rec_rel,
        "receipt_sha256": rec_sha,
        "receipt": receipt,
    }


def verify_execution_receipt(
    repo,
    receipt_path: Path | str,
    *,
    expected_project_id: str | None = None,
    expected_snapshot: str | None = None,
    required_test_files: list[str] | tuple[str, ...] | None = None,
    require_passed: bool = True,
    require_isolated: bool = False,
    require_local_ledger: bool = True,
    allowed_workflows: tuple[str, ...] | list[str] = (),
) -> dict:
    """严格核验 engine_executed 运行回执的本地运行账本、执行器类型、快照一致性、原始产物与测试覆盖。"""
    from . import lifecycle

    repo_path = Path(repo).expanduser().resolve(strict=True)
    raw_p = Path(receipt_path)
    resolved = (
        storage.safe_path(repo_path, raw_p)
        if not raw_p.is_absolute()
        else storage.safe_path(repo_path, _repo_rel(repo_path, raw_p))
    )
    if not resolved.is_file():
        raise ValueError(f"受控执行回执不存在: {receipt_path}")
    # 单次读取原始字节同时计算哈希并解析 JSON，消除读取与哈希校验间的 TOCTOU 窗口（F1）
    raw_bytes = resolved.read_bytes()
    rec_sha = hashlib.sha256(raw_bytes).hexdigest()
    receipt = storage.parse_doc_bytes(raw_bytes, ".json", str(resolved))
    rec_rel = _repo_rel(repo_path, resolved)
    if receipt.get("schema_version") != 1 or receipt.get("kind") != "verification_run":
        raise ValueError(f"无效受控执行回执格式: {receipt_path}")
    if receipt.get("evidence_origin") != EVIDENCE_ORIGIN_ENGINE:
        raise ValueError(
            f"运行回执来源为 {receipt.get('evidence_origin')!r}（非 {EVIDENCE_ORIGIN_ENGINE}），拒绝作为引擎受控执行证据"
        )
    runner_kind = receipt.get("runner_kind")
    if runner_kind not in TRUSTED_RUNNER_KINDS:
        raise ValueError(
            f"运行回执执行器类型 {runner_kind!r} 非受控注册执行器（仅允许 {sorted(TRUSTED_RUNNER_KINDS)}）"
        )
    if expected_project_id is not None and receipt.get("project_id") != expected_project_id:
        raise ValueError(
            f"运行回执所属项目 ({receipt.get('project_id')!r}) 与当前验收项目 ({expected_project_id!r}) 不一致"
        )
    if require_isolated and receipt.get("isolated_snapshot") is not True:
        raise ValueError("验收回执必须在冻结源码隔离快照上执行（isolated_snapshot 须为 True）")
    if receipt.get("tier") == "L3_full":
        if runner_kind != "pytest" or receipt.get("selected_targets") != ["tests"] or receipt.get("isolated_snapshot") is not True:
            raise ValueError(
                f"L3_full 回执必须由隔离快照 pytest 完整运行 ['tests'] 产出，拒绝伪标 L3_full: "
                f"runner={runner_kind!r}, targets={receipt.get('selected_targets')!r}, isolated={receipt.get('isolated_snapshot')!r}"
            )

    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("运行回执缺少有效 run_id")
    # 本地信任边界核验：核对 .elantio/local/verification-runs/<run_id>.json 账本；
    # 跨机器/重新 clone 缺少本地账本时，按 review_protocol.evaluate_receipt_trust 判定外部证明或降级为未验证便携声明（绝不升格为 engine_executed）。
    from . import review_protocol

    ledger_file = _local_ledger_path(repo_path, run_id)
    local_ledger_verified = False
    local_ledger_errors: list[str] = []
    if ledger_file.is_file():
        ledger = storage.read_doc(ledger_file)
        if (ledger.get("schema_version") != 1
                or ("repo_common_dir_sha256" in ledger
                    and ledger["repo_common_dir_sha256"] != _repo_common_dir_sha256(repo_path))
                or ledger.get("run_id") != run_id
                or ledger.get("runner_kind") != runner_kind
                or ledger.get("evidence_origin") != EVIDENCE_ORIGIN_ENGINE
                or ledger.get("project_id") != receipt.get("project_id")
                or ledger.get("task_id") != receipt.get("task_id")
                or ledger.get("tier") != receipt.get("tier")
                or ledger.get("selected_targets") != receipt.get("selected_targets", [])
                or ledger.get("isolated_snapshot") is not bool(receipt.get("isolated_snapshot"))
                or ledger.get("all_passed") is not receipt.get("all_passed")
                or ledger.get("receipt_path") != rec_rel
                or ledger.get("receipt_sha256") != rec_sha
                or ledger.get("candidate_commit") != (receipt.get("start_git") or {}).get("candidate_commit")
                or ledger.get("source_snapshot_sha256") != (receipt.get("start_git") or {}).get("source_snapshot_sha256")):
            local_ledger_errors.append(f"ledger_mismatch:{run_id}")
            raise ValueError(f"运行回执与本地引擎运行账本不符，拒绝伪造或篡改回执: {run_id}")
        local_ledger_verified = True
    cmd = receipt.get("command")
    if not isinstance(cmd, list) or not cmd or any(not isinstance(item, str) for item in cmd):
        raise ValueError("运行回执缺少有效执行命令 command")
    if not isinstance(receipt.get("environment"), dict):
        raise ValueError("运行回执缺少 environment 字段")
    if receipt.get("source_drifted_during_run") is not False:
        raise ValueError(f"测试执行期间发生源码漂移，运行回执无效: {receipt.get('drift_reasons')}")

    start_git = receipt.get("start_git")
    end_git = receipt.get("end_git")
    if not isinstance(start_git, dict) or not isinstance(end_git, dict):
        raise ValueError("运行回执缺少 start_git / end_git 版本状态")
    if start_git.get("source_clean") is not True or end_git.get("source_clean") is not True:
        raise ValueError("运行回执在脏源码工作树上执行，禁止作为验收依据")
    s_commit = start_git.get("candidate_commit")
    e_commit = end_git.get("candidate_commit")
    s_tree = start_git.get("candidate_tree")
    e_tree = end_git.get("candidate_tree")
    s_snap = start_git.get("source_snapshot_sha256")
    e_snap = end_git.get("source_snapshot_sha256")
    if not all(isinstance(v, str) and bool(v) for v in (s_commit, e_commit, s_tree, e_tree, s_snap, e_snap)):
        raise ValueError("运行回执缺少不可变候选提交或源码快照哈希")
    if s_commit != e_commit or s_tree != e_tree or s_snap != e_snap:
        raise ValueError("运行回执起止提交或源码快照不一致，执行期间发生版本漂移")

    actual_snap = lifecycle._source_snapshot_for_commit(repo_path, s_commit)
    if actual_snap["commit"] != s_commit or actual_snap["tree"] != s_tree or actual_snap["source_snapshot_sha256"] != s_snap:
        raise ValueError("运行回执声明的提交或源码快照与真实 Git 对象不符")
    if expected_snapshot is not None and s_snap != expected_snapshot:
        raise ValueError(
            f"运行回执源码快照 ({s_snap[:12]}) 与当前候选源码快照 ({expected_snapshot[:12]}) 不一致"
        )

    artifacts = receipt.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("运行回执缺少原始产物哈希清单 artifacts")
    verified_artifacts: dict[str, str] = {}
    junit_path: Path | None = None
    for art_key, meta in artifacts.items():
        if not isinstance(meta, dict) or not isinstance(meta.get("path"), str) or not isinstance(meta.get("sha256"), str):
            raise ValueError(f"运行回执产物记录格式无效: {art_key}")
        art_file = storage.safe_path(repo_path, meta["path"])
        if not art_file.is_file():
            raise ValueError(f"运行回执声明的原始产物缺失: {meta['path']}")
        actual_sha = _sha_file(art_file)
        if actual_sha != meta["sha256"]:
            raise ValueError(f"运行回执声明的原始产物哈希被篡改或变化: {meta['path']}")
        verified_artifacts[art_key] = actual_sha
        if art_key == "junit":
            junit_path = art_file

    parsed_junit = None
    verilator_raw_passed: bool | None = None
    if runner_kind == "pytest":
        if junit_path is None:
            raise ValueError("pytest 受控执行回执必须包含原始 junit 产物")
        parsed_junit = parse_junit_xml(junit_path)
        rec_tests = receipt.get("tests")
        if not isinstance(rec_tests, dict):
            raise ValueError("运行回执包含 junit 产物但缺少 tests 统计")
        for field in ("total", "passed", "failed", "errors", "skipped"):
            if rec_tests.get(field) != parsed_junit[field]:
                raise ValueError(f"运行回执 tests.{field} 与原始 JUnit XML 解析结果不符")
    elif runner_kind == "verilator":
        res_meta = artifacts.get("result")
        if not isinstance(res_meta, dict) or not isinstance(res_meta.get("path"), str):
            raise ValueError("Verilator 受控执行回执必须包含原始 result.json 产物")
        raw_res = storage.read_doc(storage.safe_path(repo_path, res_meta["path"]))
        raw_stages = raw_res.get("stages") if isinstance(raw_res.get("stages"), dict) else {}
        raw_last = raw_stages.get("simulation") or raw_stages.get("build") or raw_stages.get("lint") or {}
        verilator_raw_passed = (
            raw_res.get("run_id") == run_id
            and raw_res.get("status") == "pass"
            and raw_last.get("exit_code") == 0
            and not bool(raw_last.get("timed_out", False))
        )
        if receipt.get("verilator_status") != raw_res.get("status"):
            raise ValueError("Verilator 运行回执状态与原始 result.json 不符")

    exit_code = receipt.get("exit_code")
    timed_out = bool(receipt.get("timed_out", False))
    rec_tests = receipt.get("tests") if isinstance(receipt.get("tests"), dict) else None
    passed_ok = (
        exit_code == 0
        and not timed_out
        and not receipt.get("launch_error")
        and receipt.get("all_passed") is True
        and (verilator_raw_passed is None or verilator_raw_passed is True)
        and (
            rec_tests is not None
            and type(rec_tests.get("passed")) is int
            and rec_tests["passed"] >= 1
            and rec_tests.get("failed") == 0
            and rec_tests.get("errors") == 0
        )
    )
    if require_passed and not passed_ok:
        raise ValueError(
            f"受控执行回执未通过验收条件（exit_code={exit_code}, timed_out={timed_out}, "
            f"all_passed={receipt.get('all_passed')}, tests={rec_tests}）"
        )

    coverage = None
    if required_test_files:
        if parsed_junit is None:
            raise ValueError("校验任务测试覆盖映射需要运行回执包含有效 JUnit XML 产物")
        coverage = check_aggregated_coverage([parsed_junit], required_test_files)
        if require_passed and not coverage["all_covered"]:
            raise ValueError(
                f"受控执行回执未覆盖或未通过任务声明的全部测试文件: {coverage['missing_or_failed']}"
            )

    trust_info = review_protocol.evaluate_receipt_trust(
        repo_path,
        resolved,
        receipt,
        local_ledger_verified=local_ledger_verified,
        local_ledger_errors=local_ledger_errors,
        artifacts_verified=True,
        git_binding_verified=True,
        allowed_workflows=allowed_workflows,
    )
    if trust_info.get("reason") == "git_supplied_ledger_rejected":
        raise GitSuppliedLedgerError
    if require_local_ledger and not trust_info.get("trusted_as_engine_executed"):
        raise ValueError(
            f"缺少本地引擎运行账本记录（.elantio/local/verification-runs/{run_id}.json）且无有效外部证明"
            f"（trust_level={trust_info.get('trust_level')}），拒绝接受未经本机注册执行器登记的自声明回执"
        )

    return {
        "valid": True,
        "passed": passed_ok,
        "receipt_path": rec_rel,
        "receipt_sha256": rec_sha,
        "local_ledger_verified": local_ledger_verified,
        "trust_level": trust_info.get("trust_level"),
        "trusted_as_engine_executed": bool(trust_info.get("trusted_as_engine_executed")),
        "portable_status": trust_info.get("portable_status"),
        "run_id": run_id,
        "runner_kind": runner_kind,
        "isolated_snapshot": bool(receipt.get("isolated_snapshot")),
        "tier": receipt.get("tier"),
        "project_id": receipt.get("project_id"),
        "task_id": receipt.get("task_id"),
        "selected_targets": receipt.get("selected_targets", []),
        "evidence_origin": EVIDENCE_ORIGIN_ENGINE,
        "trust_boundary": receipt.get("trust_boundary") or TRUST_BOUNDARY_LOCAL_ENGINE,
        "candidate_commit": s_commit,
        "candidate_tree": s_tree,
        "source_snapshot_sha256": s_snap,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "environment": receipt.get("environment"),
        "command": cmd,
        "tests": rec_tests,
        "parsed_junit": parsed_junit,
        "artifacts": verified_artifacts,
        "coverage": coverage,
    }


def resolve_tier_targets(
    repo,
    project_id: str,
    *,
    tier: str,
    task_id: str | None = None,
    extra_targets: list[str] | tuple[str, ...] = (),
    workspace=None,
) -> tuple[str, list[str]]:
    """解析分层回归（L1_smoke / L2_targeted / L3_full）对应的既有 pytest 目标列表。"""
    norm_tier = TIER_ALIASES.get(tier.strip().lower(), tier)
    repo_path = Path(repo).expanduser().resolve(strict=True)
    if norm_tier == "L0_static":
        if extra_targets:
            raise ValueError("L0_static 使用仓库预检，无需 pytest 目标")
        return norm_tier, []
    if norm_tier == "L1_smoke":
        targets = list(L1_SMOKE_TARGETS)
    elif norm_tier == "L2_targeted":
        targets = []
        if task_id:
            scope = scheduler.resolve_task_scope(repo_path, project_id, task_id, workspace=workspace, strict=True)
            targets.extend(scope["categories"].get("test_files", []))
            targets.extend(scope["runtime_paths"].get("tests", []))
        for item in extra_targets:
            if isinstance(item, str) and item.strip() and item not in targets:
                targets.append(item.strip())
        if not targets:
            raise ValueError("L2_targeted 回归需要任务 task.yaml 声明 test_files 或显式传入 --target")
    elif norm_tier == "L3_full":
        targets = ["tests"]
    else:
        raise ValueError(f"未知分层回归级别: {tier!r}（支持 l0/l1/l2/l3）")

    if norm_tier != "L2_targeted":
        for item in extra_targets:
            if isinstance(item, str) and item.strip() and item not in targets:
                targets.append(item.strip())
    return norm_tier, targets


def run_tiered_verification(
    repo,
    project_id: str,
    *,
    tier: str,
    task_id: str | None = None,
    extra_targets: list[str] | tuple[str, ...] = (),
    timeout: float | None = None,
    require_clean_source: bool = False,
    log_path: Path | str | None = None,
    junit_xml: Path | str | None = None,
    receipt_path: Path | str | None = None,
    workspace=None,
    verilator: str = "verilator",
) -> dict:
    """复用现有 pytest 套件执行 L1/L2/L3 分层回归，并输出 engine_executed 受控执行回执。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    norm_tier, targets = resolve_tier_targets(
        repo_path, project_id, tier=tier, task_id=task_id, extra_targets=extra_targets, workspace=workspace,
    )
    if norm_tier == "L0_static":
        preflight = run_preflight_checks(repo_path, project_id)
        return {**preflight, "tier": norm_tier}
    effective_timeout = default_timeout_for_tier(norm_tier) if timeout is None else float(timeout)
    if task_id is None:
        pdir = storage.managed_project_dir(repo_path, project_id)
        pdoc = storage.read_doc(storage.safe_path(pdir, "project.yaml"))
        task_entries = pdoc.get("tasks") or []
        if not task_entries:
            raise ValueError(f"项目 {project_id} 下没有可归档回执的任务，请显式指定 --task")
        last_rel = str(task_entries[-1])
        task_id = PurePosixPath(last_rel.replace("\\", "/")).parent.name

    return execute_pytest_run(
        repo_path,
        project_id,
        task_id,
        targets=targets,
        tier=norm_tier,
        timeout=effective_timeout,
        require_clean_source=require_clean_source,
        log_path=log_path,
        junit_xml=junit_xml,
        receipt_path=receipt_path,
        verilator=verilator,
    )


def _baseline_pending_acceptance_tasks(repo_path: Path, exclude_project: str) -> tuple[set[str] | None, str | None]:
    """从 main 分支固定提交 SHA fail-closed 读取历史 pending_acceptance 任务基线清单，防止静默删除或升级。"""
    from . import lifecycle

    rc, main_sha = lifecycle._git_run(repo_path, "rev-parse", "--verify", "main^{commit}")
    if rc != 0 or not main_sha:
        return None, "main_branch_missing"
    rc_ls, raw = lifecycle._git_run_raw(repo_path, "ls-tree", "-r", "--name-only", "-z", main_sha, "--",
                                            f"{layout.METADATA_DIR}/managed", f"{layout.LEGACY_METADATA_DIR}/managed")
    if rc_ls != 0:
        return None, "main_ls_tree_failed"
    baseline: set[str] = set()
    for entry in raw.split("\x00"):
        norm = entry.replace("\\", "/")
        if not norm.endswith("/state.json") or "/tasks/" not in norm:
            continue
        parts = PurePosixPath(norm).parts
        try:
            t_idx = parts.index("tasks")
            pid = parts[t_idx - 1]
            tid = parts[t_idx + 1]
        except (ValueError, IndexError):
            return None, f"malformed_baseline_task_path:{norm}"
        if pid == exclude_project:
            continue
        rc_show, body = lifecycle._git_run_raw(repo_path, "show", f"{main_sha}:{norm}")
        if rc_show != 0:
            return None, f"main_show_failed:{norm}"
        try:
            doc = storage.parse_doc_bytes(body.encode("utf-8"), ".json", f"{main_sha}:{norm}")
        except ValueError as exc:
            return None, f"main_state_parse_failed:{norm}:{exc}"
        if doc.get("status") == "pending_acceptance":
            baseline.add(f"{pid}/{tid}")
    return baseline, None


def normalize_verification_mode(mode: str | None) -> str:
    """规范化验证强度模式（fast/balanced/strict），与模型思考等级及 L1/L2/L3 测试等级分离。"""
    if mode is None:
        return "fast"
    if not isinstance(mode, str):
        raise ValueError(f"无效验证模式: {mode!r}")
    norm = mode.strip().lower()
    if norm not in ("fast", "balanced", "strict"):
        raise ValueError(f"不支持的验证模式: {mode!r}，仅支持 fast / balanced / strict")
    return norm


def verification_failed(receipt: dict) -> bool:
    """检查执行退出码及失败或错误计数。"""
    counts = receipt.get("tests")
    if not isinstance(counts, dict):
        counts = receipt
    exit_code = receipt.get("exit_code")
    return (
        (exit_code is not None and exit_code != 0)
        or any(isinstance(counts.get(key), int) and counts[key] > 0 for key in ("failed", "errors"))
        or receipt.get("timed_out") is True
        or receipt.get("passed") is False
        or receipt.get("all_passed") is False
        or receipt.get("verification_passed") is False
    )


def can_reuse_verification_evidence(receipt, *, current_commit, current_tree_sha, current_env, required_targets) -> bool:
    """核对已核验回执的源码身份、环境和选测范围。"""
    if not isinstance(receipt, dict) or verification_failed(receipt):
        return False
    start_git = receipt.get("start_git") or {}
    if not isinstance(start_git, dict):
        return False
    commit = receipt.get("candidate_commit") or start_git.get("candidate_commit")
    tree = receipt.get("candidate_tree") or start_git.get("candidate_tree")
    selected = receipt.get("selected_targets")
    if (
        not current_commit or commit != current_commit
        or not current_tree_sha or tree != current_tree_sha
        or not isinstance(current_env, dict) or not current_env or receipt.get("environment") != current_env
        or not isinstance(selected, (list, tuple)) or not selected
        or not isinstance(required_targets, (list, tuple, set, frozenset))
    ):
        return False
    if not all(isinstance(target, str) and target.strip() for target in (*selected, *required_targets)):
        return False
    return all(any(
        target == item or target.startswith((f"{item}::", f"{item.rstrip('/')}/"))
        for item in selected
    ) for target in required_targets)


_HIGH_RISK_PATH = re.compile(
    r"(?:^|[/_.-])(?:migrat\w*|storage|data[_-]?integrity|policy|security|evidence|"
    r"saniti[sz]\w*|agent[_-]?(?:comm\w*|messag\w*)|communication|handoff|rollback|recover\w*)(?:$|[/_.-])"
)


def high_risk_targeted_gate(paths, required_targets, runs) -> dict:
    """高风险变更需要候选源码上通过的 L2 定向覆盖。"""
    risky = sorted({path for path in paths if _HIGH_RISK_PATH.search(path.lower().replace(chr(92), "/"))
                    or path.lower().replace(chr(92), "/").startswith(("src/elantio/core/", "src/elantio/agents/"))})
    covered = {
        target for run in runs
        if run.get("tier") == "L2_targeted" and run.get("trusted_as_engine_executed")
        and run.get("verification_passed") and run.get("matches_candidate")
        and run.get("evidence_mode") not in {"scope_inherited", "invalid"}
        for target in run.get("covered_target_files", ())
    }
    missing = sorted(set(required_targets) - covered) if risky else []
    return {"required": bool(risky), "paths": risky, "missing_targets": missing,
            "passed": not risky or (bool(required_targets) and not missing)}


def full_regression_status(runs, *, required: bool, dual_env_ok: bool = True) -> str:
    """仅用绑定候选源码的可信 L3 回执确定全量状态。"""
    l3 = [run for run in runs if run.get("tier") == "L3_full" and run.get("matches_candidate")]
    if any(verification_failed(run) for run in l3):
        return "failed"
    if dual_env_ok and any(
        run.get("trusted_as_engine_executed") and run.get("verification_passed")
        and run.get("evidence_mode") not in {"scope_inherited", "invalid"} for run in l3
    ):
        return "passed"
    return "pending" if required else "deferred"


def audit_project_self_hosting(
    repo,
    project_id: str,
    *,
    workspace=None,
    target_commit: str | None = None,
    verification_mode: str = "fast",
    require_dual_env_l3: bool | None = None,
    require_full_regression: bool = False,
    require_historical_baseline: bool = True,
    require_local_ledger: bool = True,
) -> dict:
    """对真实托管项目执行工程自举门禁审计：聚合、调度、证据快照绑定、按模式核验 L3、作用域、日志与历史基线保护。"""
    from . import delivery_receipt, lifecycle, policy, review_protocol

    mode = normalize_verification_mode(verification_mode)
    effective_dual_env_l3 = (mode == "strict") if require_dual_env_l3 is None else bool(require_dual_env_l3)

    repo_path = Path(repo).expanduser().resolve(strict=True)
    git = lifecycle._git_info(repo_path)
    if target_commit is not None:
        snapshot = lifecycle._source_snapshot_for_commit(repo_path, target_commit)
        git.update(candidate_commit=snapshot["commit"], candidate_tree=snapshot["tree"],
                   source_snapshot_sha256=snapshot["source_snapshot_sha256"])
    full_required = effective_dual_env_l3 or policy.verification_requires_full(
        mode, require_full_regression=require_full_regression,
    )
    all_runs: list[dict] = []
    ws = Path(workspace).expanduser().resolve() if workspace else None
    repo_agg = agg.aggregate_repository(repo_path, workspace=ws, write=False)
    proj_agg = agg.aggregate_project(repo_path, project_id, workspace=ws, write=False)
    sched = scheduler.schedule_project(repo_path, project_id, workspace=ws)

    tasks_audit: dict[str, dict] = {}
    blocking_issues: list[str] = []
    l3_envs_by_snapshot: dict[str, set[str]] = {}
    verified_snapshots: set[str] = set()

    for tid in sorted(proj_agg["summary"]["tasks"]):
        scope = scheduler.resolve_task_scope(repo_path, project_id, tid, workspace=ws, strict=False)
        oplog = lifecycle.inspect_oplog(repo_path, project_id, tid, workspace=ws)
        t_summary = proj_agg["summary"]["tasks"][tid]
        binding_check: dict
        try:
            binding_check = lifecycle.verify_candidate_binding(
                repo_path,
                project_id,
                tid,
                target_commit=target_commit,
                require_clean_worktree=True,
                allow_legacy=True,
                require_local_ledger=require_local_ledger,
            )
        except ValueError as exc:
            binding_check = {"valid": False, "legacy": False, "status": "invalid", "reason": str(exc)}

        if binding_check.get("valid") is True:
            snap = binding_check.get("source_snapshot_sha256")
            if isinstance(snap, str):
                verified_snapshots.add(snap)
            for rec in binding_check.get("execution_receipts") or []:
                if (rec.get("tier") == "L3_full"
                        and rec.get("runner_kind") == "pytest"
                        and rec.get("selected_targets") == ["tests"]
                        and rec.get("evidence_mode") != "scope_inherited"
                        and isinstance(snap, str)):
                    env_sys = str((rec.get("environment") or {}).get("system") or "").lower()
                    os_name = str((rec.get("environment") or {}).get("os_name") or "").lower()
                    if env_sys == "windows" or os_name == "nt":
                        l3_envs_by_snapshot.setdefault(snap, set()).add("windows")
                    elif env_sys in {"linux", "darwin"} or os_name == "posix":
                        l3_envs_by_snapshot.setdefault(snap, set()).add("posix")

        task_dir = storage.safe_path(storage.managed_project_dir(repo_path, project_id), f"tasks/{tid}")
        runs, _, _ = delivery_receipt._task_evidence(
            repo_path, task_dir, project_id, tid, git, scope_test_targets(scope),
        )
        all_runs.extend(runs)
        gate = delivery_receipt._task_verification_gate(repo_path, task_dir, scope, runs, git)
        failures = any(
            verification_failed(run) or run.get("trust_level") == review_protocol.TRUST_TAMPERED
            for run in runs
        )
        delivery_tier_ok = any(
            rec.get("tier") in {"L2_targeted", "L3_full"}
            for rec in binding_check.get("execution_receipts", ())
        )
        if failures:
            blocking_issues.append(f"{project_id}/{tid}: verification_failed")
        if binding_check.get("valid") and not delivery_tier_ok:
            blocking_issues.append(f"{project_id}/{tid}: missing_targeted_or_full_verification")
        if not gate["passed"]:
            blocking_issues.append(f"{project_id}/{tid}: high_risk_targeted_gate")

        scope_ok = bool(scope["all_paths"]) and not scope["missing_paths"] and not scope["invalid_paths"]
        task_ok = (
            t_summary["status"] == "completed"
            and t_summary["acceptance"]["verdict"] == "pass"
            and binding_check.get("valid") is True
            and oplog.get("consistent") is True
            and tid not in sched.get("stale_downstream", {})
            and tid not in sched.get("source_drifted", {})
            and scope_ok
            and not failures and gate["passed"] and delivery_tier_ok
        )
        if not task_ok:
            reasons = []
            if t_summary["status"] != "completed":
                reasons.append(f"status={t_summary['status']}")
            if not binding_check.get("valid"):
                reasons.append(f"binding={binding_check.get('status')}:{binding_check.get('reason')}")
            if not oplog.get("consistent"):
                reasons.append("oplog_inconsistent")
            if tid in sched.get("stale_downstream", {}):
                reasons.append("stale_downstream")
            if tid in sched.get("source_drifted", {}):
                reasons.append("source_drifted")
            if not scope["all_paths"]:
                reasons.append("empty_source_scope")
            if scope["missing_paths"]:
                reasons.append(f"missing_scope_paths:{scope['missing_paths']}")
            if scope["invalid_paths"]:
                reasons.append(f"invalid_scope_paths:{scope['invalid_paths']}")
            if reasons:
                blocking_issues.append(f"{project_id}/{tid}: {', '.join(reasons)}")

        tasks_audit[tid] = {
            "status": t_summary["status"],
            "acceptance": t_summary["acceptance"],
            "scoped_paths_count": len(scope["all_paths"]),
            "missing_scope_paths": scope["missing_paths"],
            "invalid_scope_paths": scope["invalid_paths"],
            "test_files_count": len(scope["categories"].get("test_files", [])),
            "binding": binding_check,
            "high_risk_targeted_gate": gate,
            "oplog_consistent": oplog.get("consistent"),
            "stale_reasons": sched.get("stale_downstream", {}).get(tid, []),
            "source_drifted": sched.get("source_drifted", {}).get(tid, []),
            "ok": task_ok,
        }

    # 核查项目所有已验证任务是否绑定同一冻结快照，且具备双环境（Windows + WSL/POSIX）真实 L3 回执
    dual_env_l3_ok = False
    l3_envs_found: list[str] = []
    if len(verified_snapshots) == 1:
        only_snap = next(iter(verified_snapshots))
        l3_envs_found = sorted(l3_envs_by_snapshot.get(only_snap, set()))
        dual_env_l3_ok = {"windows", "posix"}.issubset(set(l3_envs_found))
    elif len(verified_snapshots) > 1:
        blocking_issues.append(f"inconsistent_task_snapshots:{sorted(s[:12] for s in verified_snapshots)}")
    if effective_dual_env_l3 and not dual_env_l3_ok:
        blocking_issues.append(f"missing_dual_env_l3_receipts:found={l3_envs_found}")

    full_status = full_regression_status(
        all_runs, required=full_required, dual_env_ok=not effective_dual_env_l3 or dual_env_l3_ok,
    )
    if full_required and full_status != "passed" and (not effective_dual_env_l3 or dual_env_l3_ok):
        blocking_issues.append("missing_full_regression_receipt")

    # 从 main 基线核对历史待验收任务。
    pending_history: list[str] = []
    manifest = storage.managed_manifest(repo_path)
    managed = storage.managed_root(repo_path)
    for pid, rel in sorted(manifest.get("projects", {}).items()):
        if pid == project_id:
            continue
        pfile = storage.safe_path(managed, rel)
        tparent = storage.safe_path(pfile.parent, "tasks")
        if not tparent.is_dir():
            continue
        for tdir in sorted(p for p in tparent.iterdir() if p.is_dir() and not p.name.startswith(".vl-")):
            spath = storage.safe_path(tdir, "state.json")
            if spath.is_file():
                try:
                    st = storage.read_doc(spath).get("status")
                    if st == "pending_acceptance":
                        pending_history.append(f"{pid}/{tdir.name}")
                except ValueError:
                    continue

    baseline_pending, baseline_err = _baseline_pending_acceptance_tasks(repo_path, project_id)
    missing_historical_pending: list[str] = []
    if baseline_err is not None:
        if require_historical_baseline:
            blocking_issues.append(f"historical_baseline_probe_failed:{baseline_err}")
    elif baseline_pending is not None:
        missing_historical_pending = sorted(baseline_pending - set(pending_history))
        if missing_historical_pending:
            blocking_issues.append(f"historical_pending_acceptance_modified_or_removed:{missing_historical_pending}")

    stale_derived = sorted({
        pid for root in repo_agg["roots"] for pid in root.get("stale_derived_projects", [])
    })
    if not proj_agg.get("healthy", False):
        blocking_issues.append("project_aggregation_unhealthy")
    if not sched.get("valid", False):
        blocking_issues.append("schedule_invalid")
    if stale_derived:
        blocking_issues.append(f"stale_derived_projects:{','.join(stale_derived)}")

    return {
        "schema_version": 1,
        "project_id": project_id,
        "verification_mode": mode,
        "require_dual_env_l3": effective_dual_env_l3,
        "require_full_regression": full_required,
        "full_regression_status": full_status,
        "verification_scope": "full_verified" if full_status == "passed" else "lightweight_candidate",
        "passed": len(blocking_issues) == 0,
        "healthy": bool(proj_agg.get("healthy") and repo_agg.get("healthy")),
        "schedule_valid": bool(sched.get("valid")),
        "stale_derived_projects": stale_derived,
        "completed_tasks": sched.get("completed", []),
        "blocked_tasks": sched.get("blocked", {}),
        "stale_downstream": sched.get("stale_downstream", {}),
        "source_drifted": sched.get("source_drifted", {}),
        "dual_env_l3_verified": dual_env_l3_ok,
        "l3_environments_verified": l3_envs_found,
        "tasks": tasks_audit,
        "blocking_issues": blocking_issues,
        "preserved_pending_acceptance_history": pending_history,
        "missing_historical_pending_acceptance": missing_historical_pending,
    }


def _scope_paths_digest_at_commit(repo_path: Path, commit_sha: str, paths: list[str]) -> str:
    """基于不可变 Git 提交对象计算任务作用域全部文件的确定性树摘要，避免受工作树状态干扰。"""
    from . import lifecycle

    hasher = hashlib.sha256()
    for rel in sorted(set(paths)):
        norm = rel.replace("\\", "/")
        rc, out = lifecycle._git_run_raw(repo_path, "ls-tree", "-r", "-z", commit_sha, "--", norm)
        if rc != 0 or not out.strip("\x00"):
            raise ValueError(f"提交 {commit_sha[:12]} 中缺少作用域路径: {norm}")
        entries = sorted(e for e in out.split("\x00") if e)
        for entry in entries:
            if entry.startswith(("120000 ", "160000 ")):
                raise ValueError(f"提交 {commit_sha[:12]} 中作用域包含符号链接或子模块条目: {entry}")
            hasher.update(f"{entry}\n".encode("utf-8"))
    return hasher.hexdigest()


def _task_yaml_rel_from_commit(repo_path: Path, commit_sha: str, project_id: str, task_id: str) -> str:
    """从不可变 Git 提交树的 .elantio/managed.yaml 解析任务声明相对路径，不信任可变工作树。"""
    from . import lifecycle

    rc, _ = lifecycle._git_run(repo_path, "cat-file", "-e", f"{commit_sha}:{layout.METADATA_DIR}")
    base = layout.METADATA_DIR if rc == 0 else layout.LEGACY_METADATA_DIR
    location = f"{commit_sha}:{base}/managed.yaml"
    rc, body = lifecycle._git_run_raw(repo_path, "show", location)
    if rc != 0 or not body:
        raise ValueError(f"提交 {commit_sha[:12]} 缺少 {base}/managed.yaml")
    manifest = storage.parse_doc_bytes(body.encode("utf-8"), ".yaml", location)
    projects = manifest.get("projects")
    if not isinstance(projects, dict) or project_id not in projects or not isinstance(projects[project_id], str):
        raise ValueError(f"提交 {commit_sha[:12]} 中未注册托管项目: {project_id}")
    proj_rel = PurePosixPath(projects[project_id].replace("\\", "/"))
    if proj_rel.is_absolute() or ".." in proj_rel.parts:
        raise ValueError(f"提交 {commit_sha[:12]} 中项目路径越界: {projects[project_id]}")
    tid = storage._id(task_id)
    return (PurePosixPath(base, "managed") / proj_rel.parent / "tasks" / tid / "task.yaml").as_posix()


def _scope_paths_from_commit(repo_path: Path, commit_sha: str, task_yaml_rel: str) -> tuple[list[str], dict]:
    """从不可变 Git 提交树读取 task.yaml 并解析其声明的作用域路径（拒绝工作树缩小作用域绕过）。"""
    from . import lifecycle

    rc, body = lifecycle._git_run_raw(repo_path, "show", f"{commit_sha}:{task_yaml_rel}")
    if rc != 0 or not body:
        raise ValueError(f"提交 {commit_sha[:12]} 缺少任务声明 {task_yaml_rel}")
    doc = storage.parse_doc_bytes(body.encode("utf-8"), ".yaml", f"{commit_sha}:{task_yaml_rel}")
    paths: set[str] = set()
    for field in scheduler.SCOPED_SOURCE_KEYS:
        valid_items, invalid_items = scheduler._raw_declared_entries(doc, field)
        if invalid_items:
            raise ValueError(f"提交 {commit_sha[:12]} 中 {field} 声明无效: {invalid_items[0]}")
        for item in valid_items:
            norm = PurePosixPath(item.replace("\\", "/")).as_posix()
            if norm.startswith("/") or ".." in PurePosixPath(norm).parts:
                raise ValueError(f"提交 {commit_sha[:12]} 中 {field} 含越界路径: {item}")
            paths.add(norm)
    return sorted(paths), doc


def _transitive_scope_from_commit(
    repo_path: Path, commit_sha: str, project_id: str, task_id: str,
) -> tuple[list[str], list[str], list[tuple[str, tuple[str, ...]]]]:
    """从不可变提交树递归收集目标任务及其全部上游 depends_on 任务的作用域路径与声明文件。"""
    yaml_rels: set[str] = set()
    all_paths: set[str] = set()
    dep_graph: dict[str, tuple[str, ...]] = {}
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(tid: str) -> None:
        if tid in visited:
            return
        if tid in visiting:
            raise ValueError(f"提交 {commit_sha[:12]} 中任务依赖成环: {tid}")
        visiting.add(tid)
        yaml_rel = _task_yaml_rel_from_commit(repo_path, commit_sha, project_id, tid)
        paths, doc = _scope_paths_from_commit(repo_path, commit_sha, yaml_rel)
        if not paths:
            raise ValueError(f"提交 {commit_sha[:12]} 中任务 {project_id}/{tid} 作用域为空")
        dep_errors: list[dict] = []
        parsed_deps = scheduler._parse_dependency_entries(
            doc.get("depends_on", []),
            owner_id=tid,
            errors=dep_errors,
            kind="task",
        )
        if dep_errors:
            raise ValueError(f"提交 {commit_sha[:12]} 中任务 {project_id}/{tid} 依赖声明无效: {dep_errors[0]['message']}")
        dep_ids = tuple(sorted(dep["id"] for dep in parsed_deps))
        yaml_rels.add(yaml_rel)
        all_paths.update(paths)
        dep_graph[tid] = dep_ids
        for dep_id in dep_ids:
            _visit(dep_id)
        visiting.remove(tid)
        visited.add(tid)

    _visit(task_id)
    return sorted(yaml_rels), sorted(all_paths), sorted(dep_graph.items())


def _ancestor_python_inits(paths: list[str]) -> set[str]:
    """收集作用域内 Python 文件的祖先 __init__.py（含根目录 __init__.py），防止包初始化变更被误判为无影响。"""
    inits: set[str] = set()
    for rel in paths:
        if not rel.endswith(".py"):
            continue
        inits.add("__init__.py")
        parent = PurePosixPath(rel).parent
        while parent != PurePosixPath(".") and str(parent):
            inits.add((parent / "__init__.py").as_posix())
            parent = parent.parent
    return inits


def current_pytest_environment(repo: Path, run_environment: dict | None) -> dict:
    """使用当前宿主重新核验 pytest 运行环境。"""
    requested = (run_environment or {}).get("verilator_requested", "verilator")
    return _probe_environment(repo, verilator=requested)


def scope_test_targets(scope: dict) -> list[str]:
    return sorted(set(scope["categories"].get("test_files", [])) |
                  set(scope["runtime_paths"].get("tests", [])))


def dual_env_full_verified(runs) -> bool:
    envs = set()
    for run in runs:
        if full_regression_status([run], required=True) != "passed":
            continue
        system = str(run.get("system") or "").lower()
        os_name = str(run.get("os_name") or "").lower()
        if system == "windows" or os_name == "nt":
            envs.add("windows")
        elif system in {"linux", "darwin"} or os_name == "posix":
            envs.add("posix")
    return envs == {"windows", "posix"}


def _check_inheritance_environment(
    receipt_environment: dict | None,
    required_environment: dict | None,
) -> str | None:
    """当显式要求目标环境约束时，核对回执环境元数据是否兼容（缺失或冲突保守拒绝）。"""
    if required_environment is None:
        return None
    if not isinstance(required_environment, dict):
        return "invalid_required_environment"
    if not required_environment:
        return None
    if not isinstance(receipt_environment, dict):
        return "missing_receipt_environment"
    for key, expected in required_environment.items():
        if key == "python_major_minor":
            actual_ver = receipt_environment.get("python_version")
            if not isinstance(actual_ver, str) or not isinstance(expected, str):
                return "incompatible_environment:python_major_minor"
            parts = actual_ver.split(".")
            actual_mm = ".".join(parts[:2]) if len(parts) >= 2 else actual_ver
            if actual_mm != expected.strip():
                return f"incompatible_environment:python_major_minor({actual_mm}!={expected.strip()})"
        elif key in ("os_name", "system"):
            actual_val = receipt_environment.get(key)
            if not isinstance(actual_val, str) or not isinstance(expected, str):
                return f"incompatible_environment:{key}"
            if actual_val.strip().lower() != expected.strip().lower():
                return f"incompatible_environment:{key}({actual_val}!={expected})"
        else:
            if key not in receipt_environment or receipt_environment.get(key) != expected:
                return f"incompatible_environment:{key}"
    return None


def evaluate_scope_inheritance(
    repo,
    project_id: str,
    task_id: str,
    *,
    base_commit: str,
    target_commit: str | None = None,
    global_config_paths: tuple[str, ...] = GLOBAL_INHERITANCE_SENSITIVE_PATHS,
    receipt_environment: dict | None = None,
    required_environment: dict | None = None,
) -> dict:
    """判定任务在 base_commit -> target_commit 之间是否允许作用域级证据继承（不可变提交对账，覆盖上游依赖与环境约束，未知范围保守拒绝）。"""
    from . import lifecycle

    repo_path = Path(repo).expanduser().resolve(strict=True)
    if not isinstance(base_commit, str) or not base_commit.strip():
        return {"eligible": False, "reason": "missing_base_commit", "affected_paths": [], "changed_files": []}

    env_reason = _check_inheritance_environment(receipt_environment, required_environment)
    if env_reason is not None:
        return {"eligible": False, "reason": env_reason, "affected_paths": [], "changed_files": []}

    rc_base, base_sha = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
    if rc_base != 0 or not base_sha:
        return {"eligible": False, "reason": "invalid_base_commit", "affected_paths": [], "changed_files": []}

    target_ref = target_commit if (isinstance(target_commit, str) and target_commit.strip()) else "HEAD"
    rc_target, target_sha = lifecycle._git_run(repo_path, "rev-parse", "--verify", f"{target_ref}^{{commit}}")
    if rc_target != 0 or not target_sha:
        return {"eligible": False, "reason": "invalid_target_commit", "affected_paths": [], "changed_files": []}

    # 从 base_sha 与 target_sha 两个不可变提交树直接解析 managed.yaml、任务及其上游依赖声明的作用域，不信任可变工作树
    try:
        base_yamls, base_paths, base_deps = _transitive_scope_from_commit(repo_path, base_sha, project_id, task_id)
        target_yamls, target_paths, target_deps = _transitive_scope_from_commit(repo_path, target_sha, project_id, task_id)
    except ValueError as exc:
        return {
            "eligible": False,
            "reason": f"invalid_or_unknown_scope:{exc}",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": [],
            "changed_files": [],
        }

    if not base_paths or not target_paths:
        return {
            "eligible": False,
            "reason": "empty_or_unknown_scope",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": [],
            "changed_files": [],
        }
    if base_yamls != target_yamls or base_deps != target_deps:
        changed_manifests = sorted(set(base_yamls) ^ set(target_yamls)) or target_yamls
        return {
            "eligible": False,
            "reason": "scope_or_dependency_declaration_changed_between_commits",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": changed_manifests,
            "changed_files": changed_manifests,
        }
    if base_paths != target_paths:
        return {
            "eligible": False,
            "reason": "scope_declaration_changed_between_commits",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": target_yamls,
            "changed_files": target_yamls,
        }
    all_paths = target_paths
    watched_yamls = set(target_yamls)
    ancestor_inits = _ancestor_python_inits(all_paths)

    rc_diff, raw_diff = lifecycle._git_run_raw(
        repo_path, "diff", "--name-only", "--no-renames", "-z", base_sha, target_sha,
    )
    if rc_diff != 0:
        return {
            "eligible": False,
            "reason": "git_diff_failed",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": [],
            "changed_files": [],
        }

    changed_files = sorted({
        entry.replace("\\", "/") for entry in raw_diff.split("\x00") if entry.strip()
    })
    scope_set = set(all_paths)
    global_set = {p.replace("\\", "/").lower() for p in global_config_paths}
    nested_test_configs = {
        "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
        "pyproject.toml", "tox.ini", "setup.cfg",
    }
    affected: list[str] = []
    for rel in changed_files:
        rel_low = rel.lower()
        base_name = PurePosixPath(rel).name.lower()
        if (
            rel in scope_set
            or rel in watched_yamls
            or rel in ancestor_inits
            or rel_low in global_set
            or base_name in nested_test_configs
            or (base_name.startswith("requirements") and base_name.endswith(".txt"))
            or any(rel.startswith(f"{sp.rstrip('/')}/") for sp in scope_set)
        ):
            affected.append(rel)

    if affected:
        return {
            "eligible": False,
            "reason": "scope_affected_by_changes",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": affected,
            "changed_files": changed_files,
        }

    try:
        base_digest = _scope_paths_digest_at_commit(repo_path, base_sha, all_paths)
        target_digest = _scope_paths_digest_at_commit(repo_path, target_sha, all_paths)
    except ValueError as exc:
        return {
            "eligible": False,
            "reason": f"scope_hash_failed:{exc}",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": [],
            "changed_files": changed_files,
        }

    if base_digest != target_digest:
        return {
            "eligible": False,
            "reason": "scope_tree_digest_mismatch",
            "base_commit": base_sha,
            "target_commit": target_sha,
            "affected_paths": list(all_paths),
            "changed_files": changed_files,
        }

    return {
        "eligible": True,
        "reason": None,
        "base_commit": base_sha,
        "target_commit": target_sha,
        "affected_paths": [],
        "changed_files": changed_files,
        "unchanged_scope_sha256": target_digest,
    }


def run_preflight_checks(
    repo,
    project_id: str | None = None,
    *,
    branch: str | None = None,
    base_sha: str | None = None,
    check_syntax: bool = True,
    check_publication_scan: bool = True,
    check_working_artifacts: bool = True,
    check_capabilities: bool = True,
    check_delivery_receipt: bool = False,
    artifact_paths: list[Path | str] | tuple[Path | str, ...] | None = None,
) -> dict:
    """廉价前置预检流水线：在昂贵回归前快速检查语法、敏感信息（含未提交产物）、能力索引与可选交付回执。"""
    from . import capability_registry, delivery_receipt, publication

    repo_path = Path(repo).expanduser().resolve(strict=True)
    checks: dict[str, dict] = {}
    blocking: list[str] = []

    if check_syntax:
        syntax_errors: list[dict] = []
        checked_count = 0
        for root_name in ("src", "tests"):
            sub = repo_path / root_name
            if not sub.is_dir():
                continue
            for py_file in sorted(sub.rglob("*.py")):
                checked_count += 1
                try:
                    ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                except (SyntaxError, UnicodeDecodeError) as exc:
                    syntax_errors.append({
                        "path": py_file.relative_to(repo_path).as_posix(),
                        "error": str(exc),
                    })
        checks["syntax"] = {
            "status": "ok" if not syntax_errors else "blocked",
            "checked_files": checked_count,
            "errors": syntax_errors,
        }
        if syntax_errors:
            blocking.append(f"syntax_errors:{len(syntax_errors)}")

    if check_publication_scan:
        scan_res = publication.scan_publication_range(repo_path, branch=branch, base_sha=base_sha)
        checks["publication_scan"] = scan_res
        if scan_res.get("status") != "ok":
            blocking.append(f"publication_scan:{scan_res.get('reason')}")

    if check_working_artifacts:
        art_res = publication.scan_working_artifacts(repo_path, paths=artifact_paths)
        checks["working_artifacts_scan"] = art_res
        if art_res.get("status") != "ok":
            blocking.append(f"working_artifacts_scan:{art_res.get('reason')}")

    if check_capabilities:
        cap_yaml = repo_path / ".elantio" / "capabilities.yaml"
        if cap_yaml.is_file():
            cap_res = capability_registry.check_capability_registry(repo_path)
            cap_ok = bool(cap_res.get("healthy")) and not bool(cap_res.get("stale"))
            checks["capability_index"] = {
                "status": "ok" if cap_ok else "blocked",
                "stale": cap_res.get("stale"),
                "issues": cap_res.get("issues", []),
            }
            if not cap_ok:
                blocking.append("capability_index_unhealthy")
        else:
            checks["capability_index"] = {"status": "skipped", "reason": "no_capabilities_yaml"}

    if check_delivery_receipt and project_id:
        try:
            rec = delivery_receipt.build_delivery_receipt(repo_path, project_id)
            checks["delivery_receipt"] = {
                "status": "ok",
                "delivery_status": rec.get("status"),
                "objective_sha256": rec.get("objective_sha256"),
            }
        except ValueError as exc:
            checks["delivery_receipt"] = {"status": "blocked", "reason": str(exc)}
            blocking.append(f"delivery_receipt:{exc}")

    return {
        "schema_version": 1,
        "repository": str(repo_path),
        "project_id": project_id,
        "passed": len(blocking) == 0,
        "blocking_issues": blocking,
        "checks": checks,
    }
