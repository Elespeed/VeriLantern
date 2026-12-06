"""将原 Verilator 运行结果转换为任务评价证据。"""

import hashlib
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ...config import load_target
from ...core.git_manager import _git_bytes, assert_clean, create_integration, revision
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


def _target(worktree, config_ref, name, read_scopes, files):
    def check(path):
        return _scoped_file(worktree, path, read_scopes, files)

    config = check(safe_path(worktree, config_ref))
    target = load_target(config, name)
    if target.top and not re.fullmatch(r"[A-Za-z_][\w$]*", target.top, re.ASCII):
        raise ValueError("受管仿真需要合法的顶层模块名称")
    if target.build_args or target.include_dirs or target.library_dirs or target.uvm_test:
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
    for source in sources:
        checked = check(source)
        if checked.suffix not in {".v", ".sv"}:
            raise ValueError(f"受管仿真不支持源文件类型: {source}")
        if re.search(r"\x60(?:include|pragma|ifdef|ifndef)\b|\b(?:import|export)\s+\"DPI",
                     checked.read_text(encoding="utf-8")):
            raise ValueError(f"P2 受管入口暂不接受带预处理依赖或 DPI 的源文件: {source}")
    for path in target.runtime_files:
        check(target.root / path)
    return target


def classify(result):
    reason = result["reason"]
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


def evaluate(workspace, task, project, config, target_id, executable):
    with task_lock(task), repo_lock(project):
        evidence = safe_path(task, f"evidence/verilator-{uuid.uuid4().hex}")
        evidence.mkdir(parents=True)
        manifest = {
            "schema_version": 1, "source": "real", "tool": "verilator",
            "task_id": task.name, "node_id": "evaluation", "run_id": evidence.name,
            "target": target_id, "config": config, "acceptance": "unknown",
            "started_at": _now(), "simulator_executed": False,
        }
        try:
            worktree = create_integration(workspace, project, task.name)
            before = _snapshot(worktree)
            manifest["snapshot"] = before
            target = _target(worktree, config, target_id, project["scope"]["read"], before["files"])
            command = shutil.which(executable)
            if not command:
                manifest.update(verdict="blocked", failure_class="infrastructure",
                                reason="Verilator executable unavailable")
            else:
                binary = Path(command).resolve(strict=True)
                binary_hash = _sha(binary)
                result_path, result = run_target(target, evidence / "simulator", command)
                files = [result_path]
                files.extend(safe_path(result_path.parent, name) for name in result["artifacts"].values())
                manifest.update(
                    simulator_result=result_path.relative_to(task).as_posix(),
                    files={path.relative_to(task).as_posix(): _sha(path) for path in files},
                    stages=result["stages"], seed=result["seed"], phase=result["phase"],
                    simulation_started_at=result["started_at"], version=result["verilator_version"],
                    simulator_executed=any(stage.get("exit_code") is not None
                                           for stage in result["stages"].values()),
                    executable=str(binary), executable_sha256=binary_hash, reason=result["reason"],
                )
                verdict, failure = classify(result)
                if verdict == "pass" and not result["verilator_version"]:
                    verdict, failure = "unknown", "insufficient_evidence"
                if _snapshot(worktree) != before or _sha(binary) != binary_hash:
                    raise ValueError("仿真前后的源码或工具指纹不一致")
                manifest.update(verdict=verdict, failure_class=failure)
        except ValueError as error:
            manifest.update(verdict="blocked", failure_class="policy_violation", reason=str(error))
        except OSError as error:
            manifest.update(verdict="blocked", failure_class="infrastructure", reason=str(error))
        output = evidence / "manifest.json"
        manifest["ended_at"] = _now()
        write_doc(output, manifest)
        return {**manifest, "manifest": output.relative_to(task).as_posix()}
