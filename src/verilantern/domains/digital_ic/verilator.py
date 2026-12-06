"""将原 Verilator 运行结果转换为任务评价证据。"""

import hashlib
import os
import re
import shutil
import stat
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ...config import load_target
from ...core.git_manager import _commit_ref, _git_bytes, assert_clean, create_integration, revision
from ...core.storage import repo_lock, safe_path, task_lock, write_doc
from ...runner import run_target


def _sha(path):
    with path.open("rb") as source:
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(worktree):
    assert_clean(worktree)
    entries = _git_bytes(worktree, "ls-files", "--stage", "-z").decode("utf-8").split("\0")
    hashes = {}
    for entry in filter(None, entries):
        header, name = entry.split("\t", 1)
        mode, _, stage = header.split()
        if mode not in {"100644", "100755"} or stage != "0":
            raise ValueError("受管验证暂只支持常规 Git 文件")
        hashes[name] = _sha(safe_path(worktree, name))
    return {**revision(worktree), "files": hashes}


def _scoped_file(worktree, path, read_scopes, files):
    try:
        relative = path.relative_to(worktree).as_posix()
    except ValueError:
        raise ValueError(f"输入位于工作树之外: {path}") from None
    safe_path(worktree, relative)
    if relative not in files or not any(
        Path(relative).is_relative_to(Path(scope)) for scope in read_scopes
    ):
        raise ValueError(f"输入需在授权读取范围内且已提交: {relative}")
    return path


_UVM_PACKAGE = Path("src/uvm_pkg.sv")
_UVM_DPI = Path("src/dpi/uvm_dpi.cc")
_UVM_MACROS = Path("src/uvm_macros.svh")
_UVM_ARG = re.compile(r"\+UVM_TESTNAME(?:=|$)", re.IGNORECASE)
_UVM_INCLUDE = re.compile(r'(?m)^[ \t]*\x60include[ \t]+"uvm_macros\.svh"[ \t]*(?=\r?$)')


def _uvm_library(target, external_read, worktree):
    if not target.uvm_test or not re.fullmatch(r"[A-Za-z_][\w$]*", target.uvm_test, re.ASCII):
        raise ValueError("受管 UVM 仿真需要声明合法的测试类")
    if set(target.build_args) - {"--vpi", "-Wno-fatal"} or target.library_dirs:
        raise ValueError("受管 UVM 仿真只接受预设的构建参数和 include 目录")
    if any(_UVM_ARG.match(arg) for arg in target.run_args):
        raise ValueError("UVM 测试类只允许通过 uvm_test 指定")
    if len(target.include_dirs) != 1 or target.include_dirs[0].name != "src":
        raise ValueError("受管 UVM 仿真需要且只允许授权库的 src 目录")
    root = target.include_dirs[0].parent
    if root.is_relative_to(worktree) or not any(
        Path(path).is_absolute() and Path(path) == root
        and Path(path).resolve(strict=True) == root for path in external_read
    ):
        raise ValueError("请显式授权 UVM 库的规范化绝对根路径")
    for relative in (_UVM_PACKAGE, _UVM_MACROS, _UVM_DPI):
        if not safe_path(root, relative).is_file():
            raise ValueError(f"授权 UVM 库缺少所需文件: {relative}")
    for relative in (_UVM_PACKAGE, _UVM_DPI):
        if root / relative not in target.sources:
            raise ValueError(f"受管 UVM 配置需要声明来源: {relative}")
    return root


def _external_snapshot(root):
    # 已授权的 UVM 源码树同时覆盖传递头文件、宏定义和 DPI 实现。
    paths = [safe_path(root, "src")]
    hashes = {}
    while paths:
        path = paths.pop()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            paths.extend(safe_path(root, child.relative_to(root)) for child in path.iterdir())
        elif stat.S_ISREG(mode):
            hashes[path.relative_to(root).as_posix()] = _sha(path)
        else:
            raise ValueError(f"UVM 源码树包含非普通文件: {path}")
    return {"root": str(root), "files": dict(sorted(hashes.items()))}


def _target(worktree, config_ref, name, read_scopes, files, external_read):
    def check(path):
        return _scoped_file(worktree, path, read_scopes, files)

    config = check(safe_path(worktree, config_ref))
    target = load_target(config, name)
    if target.top and not re.fullmatch(r"[A-Za-z_][\w$]*", target.top, re.ASCII):
        raise ValueError("受管仿真需要合法的顶层模块名称")
    uvm_root = None
    if target.reporter == "uvm":
        uvm_root = _uvm_library(target, external_read, worktree)
    elif target.build_args or target.include_dirs or target.library_dirs:
        raise ValueError("P2 受管入口仅支持仓库内普通 SV 源文件和简单 filelist")
    sources = list(target.sources)
    for filelist in target.filelists:
        for line in check(filelist).read_text(encoding="utf-8").splitlines():
            source = line.strip()
            if not source or source.startswith(("//", "#")):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_./-]+\.(?:s?v)", source) or source.startswith(("-", "/")):
                raise ValueError(f"受管 filelist 不支持条目: {source}")
            sources.append(Path(os.path.abspath(filelist.parent / source)))
    if not sources:
        raise ValueError("受管仿真没有 HDL 输入")
    # Verilator 也从当前工程目录搜索头文件，先拒绝同名文件抢占受信宏文件。
    if uvm_root is not None and any(Path(name).name.casefold() == _UVM_MACROS.name for name in files):
        raise ValueError("工程内存在与授权 UVM 头文件同名的文件")
    for source in sources:
        if uvm_root is not None and source in {uvm_root / _UVM_PACKAGE, uvm_root / _UVM_DPI}:
            continue
        checked = check(source)
        if checked.suffix not in {".v", ".sv"}:
            raise ValueError(f"受管仿真不支持源文件类型: {source}")
        text = checked.read_text(encoding="utf-8")
        if uvm_root is not None:
            text = _UVM_INCLUDE.sub("", text)
        if re.search(r"\x60(?:include|pragma|ifdef|ifndef)\b|\b(?:import|export)\s+\"DPI", text):
            raise ValueError(f"受管入口不接受未授权的预处理依赖或工程内 DPI 源文件: {source}")
    for path in target.runtime_files:
        check(target.root / path)
    return target, uvm_root


def classify(result):
    reason = result["reason"]
    if reason == "cancelled":
        return "blocked", "cancelled"
    if reason in {"launch_error", "filesystem_error"}:
        return "blocked", "infrastructure"
    if reason == "timeout":
        return "blocked", "timeout"
    if result["status"] == "unknown":
        return "unknown", "insufficient_evidence"
    if result["status"] == "pass":
        return "pass", "none"
    if any(item["severity"] == "error" for item in result["diagnostics"]):
        return "fail", "insufficient_evidence"
    return "unknown", "insufficient_evidence"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _checks(log):
    if log is None:
        return None
    markers = []
    with log.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            if line.startswith("VL_CHECKS="):
                markers.append(line.strip().partition("=")[2])
                if len(markers) > 1:
                    return None
    if len(markers) == 1 and re.fullmatch(r"[0-9]{1,12}", markers[0]):
        return int(markers[0])
    return None


def evaluate(workspace, task, project, config, target_id, executable, *, external_read=(),
             require_checks=False, seed=None):
    with task_lock(task), repo_lock(project):
        return evaluate_locked(workspace, task, project, config, target_id, executable,
                               external_read=external_read, require_checks=require_checks, seed=seed)


def evaluate_locked(workspace, task, project, config, target_id, executable, *, external_read=(),
                    require_checks=False, seed=None, candidate_worktree=None, timeout_seconds=None,
                    cancelled=None):
    """在调用方持有 Task 及 repo 写锁时执行独立仿真。"""
    evidence = safe_path(task, f"evidence/verilator-{uuid.uuid4().hex}")
    evidence.mkdir(parents=True)
    manifest = {
        "schema_version": 1, "source": "real", "tool": "verilator",
        "task_id": task.name, "node_id": "evaluation", "run_id": evidence.name,
        "target": target_id, "config": config, "acceptance": "unknown",
        "started_at": _now(), "simulator_executed": False,
    }
    try:
        if candidate_worktree is None:
            worktree = create_integration(workspace, project, task.name)
        else:
            candidate = Path(candidate_worktree)
            relative = f"{project['id']}/{task.name}/{candidate.name}"
            worktree = safe_path(workspace, f"worktrees/{relative}")
            if (candidate != worktree or not worktree.is_dir()
                    or _commit_ref(worktree, project) != f"refs/heads/vl/{relative}"):
                raise ValueError("候选工作树与当前任务或仓库不匹配")
        before = _snapshot(worktree)
        manifest["snapshot"] = before
        target, uvm_root = _target(worktree, config, target_id, project["scope"]["read"],
                                   before["files"], external_read)
        if seed is not None:
            if type(seed) is not int or not 1 <= seed <= 2**31 - 1:
                raise ValueError("显式 seed 必须是 1..2147483647 内的整数")
            if any(arg.casefold().startswith("+verilator+seed+") for arg in target.run_args):
                raise ValueError("显式 seed 与运行参数中的 +verilator+seed+ 冲突")
            target = replace(target, seed=seed)
        external = _external_snapshot(uvm_root) if uvm_root is not None else None
        if external is not None:
            manifest["external_library"] = external
        command = shutil.which(executable)
        if not command:
            manifest.update(verdict="blocked", failure_class="infrastructure",
                            reason="Verilator executable unavailable")
        else:
            binary = Path(command).resolve(strict=True)
            binary_hash = _sha(binary)
            result_path, result = run_target(target, evidence / "simulator", command,
                                             total_timeout=timeout_seconds, cancelled=cancelled)
            files = [result_path]
            files.extend(safe_path(result_path.parent, name) for name in result["artifacts"].values())
            log = result["artifacts"].get("sim_log")
            checks = _checks(safe_path(result_path.parent, log) if log else None)
            manifest.update(
                simulator_result=result_path.relative_to(task).as_posix(),
                files={path.relative_to(task).as_posix(): _sha(path) for path in files},
                stages=result["stages"], seed=result["seed"], phase=result["phase"],
                simulation_started_at=result["started_at"], version=result["verilator_version"],
                simulator_executed=any(stage.get("exit_code") is not None
                                       for stage in result["stages"].values()),
                executable=str(binary), executable_sha256=binary_hash, reason=result["reason"],
                checks=checks,
            )
            if uvm_root is not None:
                manifest["uvm"] = {"requested_test": target.uvm_test,
                                   **result.get("uvm", {"test": None, "counts": None})}
            verdict, failure = classify(result)
            if verdict == "pass" and not result["verilator_version"]:
                verdict, failure = "unknown", "insufficient_evidence"
            if verdict == "pass" and require_checks and not checks:
                verdict, failure = "unknown", "insufficient_evidence"
                manifest["reason"] = "需要仿真记录唯一且为正的 VL_CHECKS 计数"
            if _snapshot(worktree) != before or _sha(binary) != binary_hash:
                raise ValueError("仿真前后的源码或工具指纹不一致")
            if uvm_root is not None and _external_snapshot(uvm_root) != external:
                raise ValueError("仿真前后的 UVM 源码树指纹不一致")
            manifest.update(verdict=verdict, failure_class=failure)
    except ValueError as error:
        manifest.update(verdict="blocked", failure_class="policy_violation", reason=str(error))
    except OSError as error:
        manifest.update(verdict="blocked", failure_class="infrastructure", reason=str(error))
    output = evidence / "manifest.json"
    manifest["ended_at"] = _now()
    write_doc(output, manifest)
    return {**manifest, "manifest": output.relative_to(task).as_posix()}
