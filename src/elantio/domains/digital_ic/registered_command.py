"""执行工作区预先注册的商业仿真命令并记录验收证据。"""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from ...core.storage import read_doc, safe_path, write_doc, write_text
from ...diagnostics import analyze_log


_PRODUCTS = {"vcs": r"\bVCS\b", "modelsim": r"\bModelSim\b", "questa": r"\bQuesta\w*"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LICENSE_ERROR = re.compile(
    r"cannot (?:obtain|check ?out|connect to).{0,80}licen[cs]e"
    r"|(?:unable|failed)\s+to\s+(?:obtain|acquire|check ?out).{0,80}licen[cs]e"
    r"|licen[cs]e.{0,40}(?:checkout failed|is unavailable|not available|has expired)"
    r"|(?:invalid|no valid)\s+licen[cs]e|FlexNet Licensing error",
    re.IGNORECASE,
)
_TOOL_ERROR = re.compile(r"^\s*(?:#\s*)?\*\*\s*(?:Error|Fatal)\s*:", re.IGNORECASE)
_SUMMARY_ERROR = re.compile(r"^\s*(?:#\s*)?Errors:\s*[1-9][0-9]*\b", re.IGNORECASE)


class _Blocked(ValueError):
    def __init__(self, failure_class, reason):
        super().__init__(reason)
        self.failure_class = failure_class


def _now():
    return datetime.now(timezone.utc).isoformat()


def _digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _fields(doc, required, optional=()):
    if not isinstance(doc, dict) or not set(required) <= doc.keys() <= set(required) | set(optional):
        raise ValueError("注册命令配置字段不符")


def _identifier(value, label):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"无效 {label}")
    return value


def _command(config, substitutions, *, probe=False):
    _fields(config, {"executable", "argv", "timeout"})
    exe = config["executable"]
    if not isinstance(exe, str) or not exe or not Path(exe).is_absolute():
        raise ValueError("注册工具需要绝对可执行文件路径")
    executable = shutil.which(exe)
    if not executable:
        raise _Blocked("infrastructure", "注册的可执行文件不可用")
    executable = Path(executable).resolve(strict=True)
    if ((os.name == "nt" and executable.suffix.lower() != ".exe")
            or executable.stem.casefold() in {"cmd", "powershell", "pwsh", "bash", "sh", "dash", "zsh", "fish"}):
        raise ValueError("注册项需要直接工具入口")
    template = config["argv"]
    if not isinstance(template, list) or len(template) > 256 or any(
        not isinstance(item, str) or any(ord(char) < 32 for char in item) for item in template
    ):
        raise ValueError("argv 必须是有效字符串数组")
    timeout = config["timeout"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("超时必须是 1–3600 秒之间的整数")

    def substitute(item):
        remainder = _TOKEN.sub("", item)
        if "{" in remainder or "}" in remainder:
            raise ValueError("无效 argv 占位符")

        def replace(match):
            name = match.group(1)
            if probe or name not in substitutions:
                raise ValueError(f"未注册或未提供的 argv 占位符: {name}")
            return str(substitutions[name])

        return _TOKEN.sub(replace, item)

    arguments = [substitute(item) for item in template]
    if not probe and Path(executable).stem.casefold() == "vsim" and not {"-c", "-batch"}.intersection(arguments):
        raise ValueError("ModelSim/Questa 注册步骤需要无图形界面的批处理模式")
    if {"-gui", "--gui"}.intersection(arguments):
        raise ValueError("受管注册命令不支持图形界面")
    return [str(executable), *arguments], timeout


def _stop(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        system = Path(os.environ.get("SystemRoot", "C:/Windows"))
        try:
            subprocess.run([str(system / "System32/taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()


def _execute(argv, timeout, cwd, log):
    outcome = {"argv": argv, "timeout": timeout, "exit_code": None, "timed_out": False, "log": log.name}
    with log.open("xb") as stream:
        try:
            with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stream,
                                  stderr=subprocess.STDOUT, start_new_session=os.name == "posix") as process:
                try:
                    outcome["exit_code"] = process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _stop(process)
                    outcome["timed_out"] = True
                except BaseException:
                    _stop(process)
                    raise
        except OSError as error:
            outcome["launch_error"] = str(error)
    return outcome


def _registration(workspace, registration_id, simulator):
    document = read_doc(safe_path(workspace, "config/simulators.yaml"))
    _fields(document, {"schema_version", "registrations"})
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("不支持的仿真器注册版本")
    entries = document["registrations"]
    if not isinstance(entries, dict) or registration_id not in entries:
        raise ValueError("缺少预先登记的仿真注册项")
    config = entries[registration_id]
    _fields(config, {"simulator", "probe", "steps", "inputs", "parser"},
            {"setup_files", "output_files"})
    if simulator not in _PRODUCTS or config["simulator"] != simulator:
        raise ValueError("注册项的仿真器与任务请求不符")
    if not isinstance(config["steps"], list) or not 1 <= len(config["steps"]) <= 16:
        raise ValueError("至少声明一个命令步骤，最多 16 个")
    if config["parser"] not in ("markers", "uvm"):
        raise ValueError("需要显式标记或 UVM 汇总结果解析器")
    return config


def _inputs(worktree, read_scopes, aliases):
    if (not isinstance(aliases, dict) or not aliases
            or not isinstance(read_scopes, (list, tuple)) or not read_scopes):
        raise ValueError("注册项需要已授权的明确输入文件")
    prefixes = tuple(PurePosixPath(scope) for scope in read_scopes)
    files = {}
    for alias, name in aliases.items():
        if (not isinstance(alias, str) or not re.fullmatch(r"input_[a-zA-Z0-9_]+", alias)
                or not isinstance(name, str)):
            raise ValueError("注册输入别名需要 input_ 前缀和仓库相对路径")
        path = safe_path(worktree, name)
        relative = path.relative_to(worktree).as_posix()
        if not path.is_file() or not any(PurePosixPath(relative).is_relative_to(scope) for scope in prefixes):
            raise ValueError("注册输入不存在或超出授权读取范围")
        files[alias] = path
    return files


def _setup(cwd, setup_files):
    if not isinstance(setup_files, dict):
        raise ValueError("setup_files 必须是路径和纯文本映射")
    for name, content in setup_files.items():
        path = safe_path(cwd, name)
        if not isinstance(content, str) or "\x00" in content:
            raise ValueError("setup_files 内容需为纯文本")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text(path, content)


def _view(log, simulator, destination=None):
    # 原始日志用于审计，独立解析视图剥离 ModelSim/Questa 控制台前缀。
    found_license_error = False
    version_line = None
    extra_errors = []
    with log.open(encoding="utf-8", errors="replace") as source:
        for number, line in enumerate(source, 1):
            if re.search(_PRODUCTS[simulator], line, re.IGNORECASE) and version_line is None:
                version_line = line.strip()[:500]
            if _LICENSE_ERROR.search(line):
                found_license_error = True
            if (_TOOL_ERROR.search(line) or _SUMMARY_ERROR.search(line)) and len(extra_errors) < 20:
                extra_errors.append({"severity": "error", "line": number, "message": line.strip()[:800]})
            if destination:
                normalized = re.sub(r"^[ \t]*#[ \t]?", "", line) if simulator in {"modelsim", "questa"} else line
                destination.write(normalized)
    return version_line, found_license_error, extra_errors


def _check(result, license_error):
    if result["timed_out"]:
        raise _Blocked("timeout", f"仿真命令超时: {result['log']}")
    if license_error:
        raise _Blocked("infrastructure", f"仿真工具未取得许可: {result['log']}")
    if "launch_error" in result:
        raise _Blocked("infrastructure", result["launch_error"])


def _outputs(cwd, values):
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("output_files 需要相对文件路径数组")
    paths = [safe_path(cwd, relative) for relative in values]
    if len(set(paths)) != len(paths) or cwd in paths:
        raise ValueError("output_files 含重复或无效路径")
    return paths


def run_registered(workspace, worktree, evidence, registration_id, *, simulator, read_scopes,
                   target=None, seed=None, uvm_test=None, trusted_local=False):
    """运行操作者注册的固定命令。调用方负责锁和受管 Git 快照检查。"""
    evidence = Path(evidence)
    worktree = Path(worktree).resolve(strict=True)
    if evidence.resolve().is_relative_to(worktree):
        raise ValueError("仿真输出必须位于受管工作树外")
    evidence.mkdir(parents=True, exist_ok=False)
    cwd = evidence / "run"
    cwd.mkdir()
    output = evidence / "manifest.json"
    manifest = {
        "schema_version": 1, "source": "real", "tool": simulator, "experimental": simulator != "modelsim",
        "registration": registration_id, "started_at": _now(), "acceptance": "unknown",
        "seed": seed, "target": target, "uvm_test": uvm_test, "license": "unknown",
        "cwd": str(cwd), "stages": [], "version": None, "diagnostics": [], "files": {},
    }
    files = []
    declared = []
    try:
        if trusted_local is not True:
            raise _Blocked("policy_violation", "执行注册命令需要明确 trusted-local 授权")
        _identifier(registration_id, "注册标识")
        config = _registration(workspace, registration_id, simulator)
        manifest["registration_sha256"] = hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        aliases = _inputs(worktree, read_scopes, config["inputs"])
        before = {name: _digest(path) for name, path in aliases.items()}
        manifest["inputs"] = {
            name: {"path": path.relative_to(worktree).as_posix(), "sha256": before[name]}
            for name, path in aliases.items()
        }
        variables = {**aliases, "run_dir": cwd.resolve()}
        if target is not None:
            variables["target"] = _identifier(target, "测试目标")
        if uvm_test is not None:
            variables["uvm_test"] = _identifier(uvm_test, "UVM 测试类")
        if config["parser"] == "uvm" and uvm_test is None:
            raise ValueError("UVM 解析需要指定预期运行的测试类")
        if seed is not None:
            if type(seed) is not int or not 1 <= seed <= 2**31 - 1:
                raise ValueError("seed 超出范围")
            variables["seed"] = seed
        probe, limit = _command(config["probe"], {}, probe=True)
        commands = [_command(step, variables) for step in config["steps"]]
        executables = {Path(argv[0]) for argv in (probe, *(argv for argv, _ in commands))}
        manifest["executables"] = {str(path): _digest(path) for path in sorted(executables)}
        declared = _outputs(cwd, config.get("output_files", []))
        _setup(cwd, config.get("setup_files", {}))
        probe_log = evidence / "probe.log"
        files.append(probe_log)
        result = _execute(probe, limit, cwd, probe_log)
        manifest["probe"] = result
        version, license_error, _ = _view(probe_log, simulator)
        if license_error:
            manifest["license"] = "unavailable"
        _check(result, license_error)
        if result["exit_code"] != 0 or not version:
            raise _Blocked("infrastructure", "注册工具版本无法确认指定仿真器")
        manifest["version"] = version
        last_view = None
        for index, (argv, timeout) in enumerate(commands, 1):
            log = evidence / f"step-{index:02}.log"
            files.append(log)
            operation = _execute(argv, timeout, cwd, log)
            manifest["stages"].append(operation)
            if index == len(commands):
                last_view = evidence / "simulator.normalized.log"
                files.append(last_view)
                with last_view.open("x", encoding="utf-8") as handle:
                    _, license_error, diagnostics = _view(log, simulator, handle)
            else:
                _, license_error, diagnostics = _view(log, simulator)
            if license_error:
                manifest["license"] = "unavailable"
            _check(operation, license_error)
            manifest["diagnostics"].extend({**issue, "file": log.name} for issue in diagnostics)
            if operation["exit_code"] != 0 or diagnostics:
                manifest.update(verdict="fail", failure_class="insufficient_evidence", reason="simulator_step_failed")
                break
        else:
            parsed = analyze_log(last_view, config["parser"], uvm_test)
            manifest["diagnostics"].extend({**issue, "file": last_view.name} for issue in parsed["diagnostics"])
            if "uvm" in parsed:
                manifest["uvm"] = parsed["uvm"]
            manifest.update(verdict=parsed["status"], reason=parsed["reason"],
                            failure_class="none" if parsed["status"] == "pass" else "insufficient_evidence")
            if parsed["status"] == "pass":
                manifest["license"] = "observed_working"
        if any(not Path(path).is_file() for path in declared) and manifest["verdict"] == "pass":
            manifest.update(verdict="unknown", reason="declared_output_missing",
                            failure_class="insufficient_evidence")
        if (before != {name: _digest(path) for name, path in _inputs(worktree, read_scopes, config["inputs"]).items()}
                or manifest["executables"] != {str(path): _digest(path) for path in sorted(executables)}):
            raise ValueError("注册工具或声明的输入文件在执行时发生变化")
    except _Blocked as error:
        manifest.update(verdict="blocked", failure_class=error.failure_class, reason=str(error))
    except ValueError as error:
        manifest.update(verdict="blocked", failure_class="policy_violation", reason=str(error))
    except OSError as error:
        manifest.update(verdict="blocked", failure_class="infrastructure", reason=str(error))
    try:
        for path in [*files, *declared]:
            relative = path.relative_to(evidence).as_posix()
            checked = safe_path(evidence, relative)
            if checked.is_file():
                manifest["files"][relative] = _digest(checked)
    except (ValueError, OSError):
        manifest.update(verdict="blocked", failure_class="policy_violation", reason="注册运行证据路径无效")
    manifest["ended_at"] = _now()
    write_doc(output, manifest)
    return manifest
