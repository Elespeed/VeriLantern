
"""Adapt explicit execution targets to the current host."""

import os
import platform
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryFile
from time import monotonic

TARGETS = frozenset({"native", "windows", "linux", "wsl"})

# ????????????? shell ????????
_FIND_EXECUTABLE = 'exe=$(command -v -- "${2:-$1}") && test -f "$exe" && test -x "$exe"'



@dataclass(frozen=True)
class WslAvailability:
    available: bool
    default_distro: str | None = None
    reason: str | None = None


@dataclass
class HostCommandResult:
    target_requested: str
    target_resolved: str | None
    host_os: str
    command: list[str]
    translated_cwd: str | None = None
    returncode: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0
    status: str = "blocked"
    block_reason: str | None = None
    wsl_distro: str | None = None


def host_os():
    return platform.system().lower()


def resolve_target(target, system=None):
    system = host_os() if system is None else system
    if not isinstance(target, str) or target not in TARGETS:
        raise ValueError(f"Unknown execution target: {target}")
    resolved = system if target == "native" else target
    if resolved == system and system in {"windows", "linux"}:
        return resolved
    if resolved == "wsl" and system == "windows":
        return resolved
    if resolved == "linux" and system == "windows":
        raise ValueError("Linux requires the explicit 'wsl' target on Windows.")
    raise ValueError(f"Execution target {target!r} is unavailable on {system}.")


def windows_to_wsl(path):
    path = PureWindowsPath(path)
    if not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive) or ".." in path.parts:
        raise ValueError(f"WSL requires an absolute Windows drive path: {path}")
    return "/".join(("/mnt", path.drive[0].lower(), *path.parts[1:]))


def wsl_to_windows(path):
    match = re.fullmatch(r"/mnt/([a-z])(?:/(.*))?", str(path))
    if not match:
        raise ValueError(f"Not a WSL drive mount path: {path}")
    drive, tail = match.groups()
    parts = tail.rstrip("/").split("/") if tail else []
    if any(part in {"", ".", ".."} or re.search(r'[\\:*?"<>|\x00-\x1f]', part) for part in parts):
        raise ValueError(f"Invalid Windows path components: {path}")
    return str(PureWindowsPath(drive.upper() + ":/", *parts))


def _wsl_prefix(distro):
    if host_os() != "windows":
        raise ValueError("WSL is available only on Windows.")
    launcher = shutil.which("wsl.exe")
    if not launcher:
        raise ValueError("wsl.exe is unavailable.")
    if distro is None:
        return [launcher]
    if (not isinstance(distro, str) or not distro.strip() or distro.startswith("-")
            or any(ord(char) < 32 for char in distro)):
        raise ValueError("Invalid WSL distribution name.")
    return [launcher, "--distribution", distro]


def _wsl_env(env=None):
    # 仅允许显式声明的变量从 Windows 传入 WSL。
    env = dict(env or {})
    if len({name.upper() for name in env}) != len(env):
        raise ValueError("Duplicate case-insensitive WSL environment variable names.")
    for name, value in env.items():
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or name.upper() in {"WSLENV", "WSL_DISTRO_NAME", "WSL_INTEROP", "SYSTEMROOT"}
                or "\0" in value):
            raise ValueError(f"Invalid WSL environment variable: {name}")
    result = {"WSLENV": ":".join(f"{name}/u" for name in env)}
    system_root = os.environ.get("SystemRoot")
    if system_root:
        result["SystemRoot"] = system_root
    return {**result, **env}


def detect_wsl_availability(distro=None, *, _timeout=10):
    try:
        reply = subprocess.run(
            [*_wsl_prefix(distro), "--cd", "/", "--exec", "/usr/bin/printenv", "WSL_DISTRO_NAME"],
            env=_wsl_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=_timeout,
        )
        name = reply.stdout.decode("utf-8", errors="replace").strip()
        if reply.returncode == 0 and name:
            return WslAvailability(True, name if distro is None else None)
        reason = f"WSL distribution {distro or '(default)'} failed to start or identify itself (exit {reply.returncode})."
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        reason = str(error)
    return WslAvailability(False, reason=reason)


def validate_workspace(cwd, repo_root=None):
    cwd = Path(cwd).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"Working directory is not a directory: {cwd}")
    root = Path(repo_root).resolve(strict=True) if repo_root is not None else None
    if root is not None and not cwd.is_relative_to(root):
        raise ValueError(f"Working directory is outside repository root: {cwd}")
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        if marker.is_file():
            line = marker.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir: "):
                raise ValueError(f"Invalid Git worktree pointer: {marker}")
            pointer = line.removeprefix("gitdir: ")
            git_dir = directory / pointer
            backlink = git_dir / "gitdir"
            if backlink.is_file():
                returned_marker = git_dir / backlink.read_text(encoding="utf-8").strip()
                if returned_marker.resolve() != marker.resolve():
                    raise ValueError(f"Git worktree backlink points to another checkout: {backlink}")
            if not git_dir.is_dir():
                raise ValueError(f"Git worktree pointer is inaccessible on the execution host: {marker} -> {pointer}")
        if marker.exists() or directory == root:
            break
    return cwd


def _stop(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        taskkill = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def run_host_command(command, *, cwd, target="native", wsl_distro=None, env=None,
                     timeout_s=None, repo_root=None, _output=None, _cancelled=None):
    started = monotonic()
    system = host_os()
    result = HostCommandResult(target, None, system, [], wsl_distro=wsl_distro)
    try:
        result.target_resolved = resolve_target(target, system)
        if isinstance(command, (str, bytes)):
            raise ValueError("Expected an argv sequence.")
        result.command = list(command)
        if (not result.command or not result.command[0]
                or any(not isinstance(arg, str) or "\0" in arg for arg in result.command)):
            raise ValueError("Expected an executable and valid argv strings.")
        if wsl_distro is not None and target != "wsl":
            raise ValueError("A WSL distribution requires target='wsl'.")
        cwd = validate_workspace(cwd, repo_root)
        result.translated_cwd = str(cwd)
        argv = result.command
        if target == "wsl":
            result.translated_cwd = windows_to_wsl(cwd)
        if timeout_s is not None and timeout_s <= 0:
            result.status = "timeout"
            result.timed_out = True
            return result
        if target == "wsl":
            remaining = None if timeout_s is None else max(0, timeout_s - (monotonic() - started))
            budget = 10 if remaining is None else min(10, remaining)
            availability = detect_wsl_availability(wsl_distro, _timeout=budget)
            if timeout_s is not None and monotonic() - started >= timeout_s:
                result.status = "timeout"
                result.timed_out = True
                return result
            if not availability.available:
                raise ValueError(availability.reason)
            result.wsl_distro = wsl_distro or availability.default_distro
            prefix = [*_wsl_prefix(result.wsl_distro),
                      "--cd", result.translated_cwd, "--exec"]
            env = _wsl_env(env)
            remaining = None if timeout_s is None else timeout_s - (monotonic() - started)
            try:
                probe = subprocess.run(
                    [*prefix, "/bin/sh", "-c",
                     'test "$1" -ef . || exit 2; ' + _FIND_EXECUTABLE + " || exit 1",
                     "sh", result.translated_cwd, argv[0]],
                    env=env, stdin=subprocess.DEVNULL, capture_output=True,
                    timeout=10 if remaining is None else min(10, max(0, remaining)),
                )
            except subprocess.TimeoutExpired:
                if timeout_s is not None and monotonic() - started >= timeout_s:
                    result.status = "timeout"
                    result.timed_out = True
                    return result
                raise ValueError("WSL working directory and executable probe timed out.") from None
            if probe.returncode:
                if probe.returncode == 1:
                    raise ValueError(f"Executable unavailable in WSL: {argv[0]}")
                encoding = "utf-16-le" if b"\0" in probe.stderr else "utf-8"
                detail = probe.stderr.decode(encoding, errors="replace").strip()
                raise ValueError(f"WSL cannot access working directory {result.translated_cwd}: {detail}")
            argv = [*prefix, *argv]
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            with subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=stdout if _output is None else _output,
                stderr=stderr if _output is None else subprocess.STDOUT,
                start_new_session=os.name == "posix",
            ) as process:
                try:
                    while process.poll() is None:
                        if _cancelled is not None and _cancelled():
                            result.cancelled = True
                            _stop(process)
                            break
                        remaining = None if timeout_s is None else timeout_s - (monotonic() - started)
                        if remaining is not None and remaining <= 0:
                            result.timed_out = True
                            _stop(process)
                            break
                        interval = remaining
                        if _cancelled is not None:
                            interval = 0.2 if remaining is None else min(0.2, remaining)
                        try:
                            process.wait(timeout=interval)
                        except subprocess.TimeoutExpired:
                            continue
                except BaseException:
                    _stop(process)
                    raise
                result.returncode = process.returncode
            stdout.seek(0)
            stderr.seek(0)
            result.stdout = stdout.read().decode("utf-8", errors="replace")
            result.stderr = stderr.read().decode("utf-8", errors="replace")
        if result.timed_out:
            result.status = "timeout"
        elif result.cancelled or result.returncode != 0:
            result.status = "failed"
        else:
            result.status = "ok"
    except (ValueError, OSError) as error:
        result.block_reason = str(error)
    finally:
        result.duration_s = monotonic() - started
    return result


def probe_host_tool(tool_name, *, target="native", wsl_distro=None):
    try:
        resolved = resolve_target(target)
        if not tool_name or "\0" in tool_name or tool_name.startswith("-"):
            return False
        if resolved != "wsl":
            return wsl_distro is None and shutil.which(tool_name) is not None
        availability = detect_wsl_availability(wsl_distro)
        if not availability.available:
            return False
        return subprocess.run(
            [*_wsl_prefix(wsl_distro or availability.default_distro), "--cd", "/", "--exec",
             "/bin/sh", "-c", _FIND_EXECUTABLE, "sh", tool_name],
            env=_wsl_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        ).returncode == 0
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return False
