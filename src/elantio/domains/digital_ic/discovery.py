"""发现注册提交中的数字 IC 验证配置与本机工具。"""

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from ...config import tomllib
from ...core.paths import CONFIG_FILE, LEGACY_CONFIG_FILE
from ...core.git_manager import _git_bytes, _registered_base


_TARGET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_PATH_FIELDS = ("filelists", "sources", "include_dirs", "library_dirs", "runtime_files")


def _fingerprint(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _tracked_configs(repo, commit, scopes):
    entries = _git_bytes(repo, "ls-tree", "-r", "-z", commit)
    prefixes = [PurePosixPath(scope) for scope in scopes]
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, name_bytes = entry.split(b"\t", 1)
        mode, kind, blob = metadata.decode("ascii").split()
        name = name_bytes.decode("utf-8")
        path = PurePosixPath(name)
        if (path.name in {CONFIG_FILE, LEGACY_CONFIG_FILE}
                and any(path.is_relative_to(scope) for scope in prefixes)):
            if kind == "blob" and mode in {"100644", "100755"}:
                yield name, blob
            else:
                yield name, None


def _text(config, field, default=None):
    value = config.get(field, default)
    if field in config and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{field} 需要非空字符串")
    return value


def _target(name, config, path, blob):
    if not _TARGET_NAME.fullmatch(name) or not isinstance(config, dict):
        raise ValueError("无效的 target 名称或表")
    mode = _text(config, "mode", "simulation")
    top = _text(config, "top")
    uvm_test = _text(config, "uvm_test")
    reporter = _text(config, "reporter", "uvm" if uvm_test else "markers")
    seed = config.get("seed")
    if seed is not None and (type(seed) is not int or not 0 < seed < 2**31):
        raise ValueError("无效的 target seed")
    if mode not in {"simulation", "lint"} or (mode == "simulation" and top is None):
        raise ValueError("无效的 mode 或缺少 simulation top")
    if reporter not in {"uvm", "markers", "exit_code"}:
        raise ValueError("未识别的 reporter")
    if (uvm_test and reporter != "uvm") or (reporter == "uvm" and mode != "simulation"):
        raise ValueError("UVM 验证需要 simulation 和 uvm reporter")
    paths = {}
    for field in _PATH_FIELDS:
        values = config.get(field, [])
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise ValueError(f"{field} 需要非空字符串组成的数组")
        paths[field] = values
    if not paths["filelists"] and not paths["sources"]:
        raise ValueError("需要 filelists 或 sources")
    method = "uvm" if reporter == "uvm" else "sv_tb"
    return mode, top, method, {
        "id": f"target-{_fingerprint([path, name])}",
        "config": path,
        "config_blob": blob,
        "target": name,
        "mode": mode,
        "reporter": reporter,
        "uvm_test": uvm_test,
        "seed": seed,
        "declared_inputs": paths,
    }


def _resources(repo, commit, scopes):
    resources = {}
    diagnostics = []
    for path, blob in _tracked_configs(repo, commit, scopes):
        try:
            if blob is None:
                raise ValueError("配置须是 Git 中的普通文件")
            data = _git_bytes(repo, "show", f"{commit}:{path}")
            config = tomllib.loads(data.decode("utf-8"))
            if type(config.get("version")) is not int or config["version"] != 1:
                raise ValueError("配置需要 version=1")
            tables = config.get("targets")
            if not isinstance(tables, dict) or not tables:
                raise ValueError("配置缺少 targets 表")
        except ValueError as error:
            diagnostics.append({"path": path, "target": None, "reason": str(error)})
            continue
        for name, item in sorted(tables.items()):
            try:
                mode, top, method, target = _target(name, item, path, blob)
            except ValueError as error:
                diagnostics.append({"path": path, "target": name, "reason": str(error)})
                continue
            key = path, mode, method, top
            resource = resources.get(key)
            if resource is None:
                resource = {
                    "id": f"environment-{_fingerprint(key)}",
                    "kind": "verification_environment" if mode == "simulation" else "lint_environment",
                    "status": "discovered",
                    "top": top,
                    "supported_simulators": ["verilator"],
                    "targets": [],
                }
                if mode == "simulation":
                    resource["method"] = method
                resources[key] = resource
            resource["targets"].append(target)
    return list(resources.values()), diagnostics


def _probe(executable, flag, cwd):
    path = shutil.which(executable)
    if path is None:
        return {"status": "unavailable", "executable": None, "version": None}
    binary = str(Path(path).resolve())
    result = {"status": "unknown", "executable": binary, "version": None}
    if Path(binary).suffix.lower() in {".cmd", ".bat"}:
        return result
    try:
        process = subprocess.run(
            [binary, flag],
            cwd=cwd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return result
    lines = (process.stdout or process.stderr).strip().splitlines()
    if process.returncode == 0 and lines:
        result.update(status="available", version=lines[0][:512])
    return result


def _capabilities():
    # 工具探测在临时目录完成，不运行工程声明的命令。版本成功不代表许可可用。
    with TemporaryDirectory(prefix="verilantern-probe-") as cwd:
        verilator = _probe(os.environ.get("VERILATOR") or "verilator", "--version", cwd)
        vcs = _probe("vcs", "-ID", cwd)
        vsim = _probe("vsim", "-version", cwd)
    commercial = {}
    for product in ("modelsim", "questa"):
        info = dict(vsim, license="unknown")
        if vsim["status"] == "available" and product not in vsim["version"].casefold():
            info.update(status="unknown", version=None)
        commercial[product] = info
    uvm_home = os.environ.get("UVM_HOME")
    uvm_package = bool(uvm_home and (Path(uvm_home) / "src/uvm_pkg.sv").is_file())
    return {
        "verilator": verilator,
        "vcs": dict(vcs, license="unknown"),
        **commercial,
        "uvm": {"status": "available" if uvm_package else "unavailable", "version": None},
    }


def discover(project: dict) -> dict:
    """从登记提交读取发现清单，不读取用户工作树中临时编辑的工程文件。"""
    if project["domain"] != "digital_ic":
        raise ValueError("工程扫描需要 digital_ic")
    repo, _, commit = _registered_base(project)
    resources, diagnostics = _resources(repo, commit, project["scope"]["read"])
    inventory = {
        "schema_version": 1,
        "project_id": project["id"],
        "observed_commit": commit,
        "resources": resources,
        "capabilities": _capabilities(),
        "diagnostics": diagnostics,
    }
    inventory["fingerprint"] = _fingerprint(inventory)
    inventory["generated_at"] = datetime.now(timezone.utc).isoformat()
    return inventory
