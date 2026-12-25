"""可选纯 CLI 兼容后端：以本机 Codex CLI 生成结构化候选输出（不参与宿主模型选型）。"""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from ..core.storage import read_doc, safe_path, write_doc, write_text
from .router import validate_profile


_REQUIRED_EXEC = {
    "--sandbox", "--json", "--output-schema", "--output-last-message",
    "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
}


class CodexBlockedError(ValueError):
    """当前环境无法完成可验收的 Codex 调用。"""


def _executable(executable) -> str:
    selected = shutil.which(str(executable))
    if not selected:
        raise CodexBlockedError("未找到 Codex CLI")
    path = Path(selected).resolve()
    if os.name == "nt" and path.suffix.lower() != ".exe":
        raise CodexBlockedError("Windows 需要直接可执行的 Codex CLI（.exe）")
    return str(path)


def _query(executable, *args):
    return subprocess.run(
        [executable, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=10, check=False,
    )


def _options(help_text):
    return set(re.findall(r"(?m)^\s*(?:-[a-zA-Z], )?(--[\w-]+)\b", help_text))


def probe(executable="codex") -> dict:
    """分别探测版本、非交互选项和本地认证状态。"""
    result = {
        "schema_version": 1, "version": None, "executable": None, "status": "blocked",
        "authenticated": None, "capabilities": {}, "reason": None,
    }
    try:
        command = _executable(executable)
        result["executable"] = command
        version = _query(command, "--version")
        top = _query(command, "--help")
        execute = _query(command, "exec", "--help")
        if version.returncode or top.returncode or execute.returncode:
            raise CodexBlockedError("Codex CLI 版本或帮助探测失败")
        result["version"] = version.stdout.strip() or None
        exec_options = _options(execute.stdout)
        top_options = _options(top.stdout)
        result["capabilities"] = {
            "exec_options": sorted(exec_options),
            "approval_policy": "--ask-for-approval" in top_options and "never" in top.stdout,
            "read_only": "--sandbox" in exec_options and "read-only" in execute.stdout,
            "reasoning_override": "--config" in exec_options and "model_reasoning_effort" in execute.stdout,
            # CLI 的只读模式约束写入，read scope 的强制隔离需另外验证。
            "strong_read_isolation": False,
        }
        if (not result["version"] or _REQUIRED_EXEC - exec_options
                or not result["capabilities"]["approval_policy"] or not result["capabilities"]["read_only"]):
            raise CodexBlockedError("当前 Codex CLI 缺少所需非交互、结构化输出或权限参数")
        auth = _query(command, "login", "status")
        result["authenticated"] = auth.returncode == 0
        if auth.returncode:
            raise CodexBlockedError("Codex CLI 登录状态检查未通过")
    except (OSError, subprocess.TimeoutExpired, CodexBlockedError) as error:
        result["reason"] = str(error)
        return result
    result["status"] = "available"
    return result


def _terminate(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"], timeout=5,
                check=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()


def _execute(argv, cwd, prompt, timeout):
    with (cwd / "events.jsonl").open("wb") as stdout, (cwd / "stderr.log").open("wb") as stderr:
        with subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
            start_new_session=os.name == "posix",
        ) as process:
            try:
                process.communicate(prompt.encode("utf-8"), timeout=timeout)
            except BaseException:
                _terminate(process)
                raise
    return process.returncode


def _redact(value):
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "AZURE_OPENAI_API_KEY", "OPENAI_ACCESS_TOKEN"):
        secret = os.environ.get(name)
        if secret:
            value = value.replace(secret, "[REDACTED]")
    return re.sub(r"\bsk-[\w-]{16,}", "[REDACTED]", value)


def _session_id(events):
    for line in events.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            session = event.get("thread_id")
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session):
                return session
    return None


def _arguments(backend, profile):
    capabilities = backend["capabilities"]
    argv = [
        backend["executable"], "--ask-for-approval", "never", "exec",
        "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-user-config",
        "--ignore-rules", "--ephemeral", "--json", "--output-schema", "schema.json",
        "--output-last-message", "response.json",
    ]
    if profile["model"] != "inherit":
        if "--model" not in capabilities["exec_options"]:
            raise CodexBlockedError("当前 Codex CLI 无法覆盖模型")
        argv.extend(["--model", profile["model"]])
    if profile["reasoning"] != "inherit":
        if not capabilities["reasoning_override"]:
            raise CodexBlockedError("当前 Codex CLI 无法覆盖推理档位")
        argv.extend(["--config", f'model_reasoning_effort="{profile["reasoning"]}"'])
    return [*argv, "-"]


def run_prompt(prompt, schema, output_dir, *, profile=None, executable="codex",
               trusted_local=False, timeout=120) -> dict:
    """在独立临时目录执行一次规划会话，结构化候选仍须由调用方业务校验。"""
    if trusted_local is not True:
        raise CodexBlockedError("当前 CLI 后端尚无可验证的读取隔离，需显式授权 trusted-local")
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(schema, dict):
        raise ValueError("Codex 调用需要非空 Prompt 和 JSON Schema")
    if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
        raise ValueError("Codex 调用超时须在 0 至 3600 秒之间")
    profile = validate_profile({"model": "inherit", "reasoning": "inherit"} if profile is None else profile)
    backend = probe(executable)
    if backend["status"] != "available":
        raise CodexBlockedError(backend["reason"])
    argv = _arguments(backend, profile)

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    names = ("codex.events.jsonl", "codex.stderr.log", "codex.execution.json", "codex.response.json")
    events, stderr, execution, structured = (safe_path(output_dir, name) for name in names)
    if any(path.exists() for path in (events, stderr, execution, structured)):
        raise ValueError("Codex 尝试证据目录存在运行记录")
    started = monotonic()
    metadata = {
        "schema_version": 1, "source": "real", "backend": "codex", "version": backend["version"],
        "mode": "trusted-local", "sandbox": "read-only", "profile": profile,
        "actual_model": None, "actual_reasoning": None, "session_id": None,
        "exit_code": None, "argv": argv, "timeout_seconds": timeout,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    }
    with tempfile.TemporaryDirectory(prefix="vl-codex-") as temp:
        cwd = Path(temp)
        schema_path = cwd / "schema.json"
        write_doc(schema_path, schema)
        metadata["output_schema_sha256"] = hashlib.sha256(schema_path.read_bytes()).hexdigest()
        try:
            metadata["exit_code"] = _execute(argv, cwd, prompt, timeout)
            if metadata["exit_code"]:
                raise CodexBlockedError(f"Codex CLI 退出码 {metadata['exit_code']}")
            try:
                result = read_doc(safe_path(cwd, "response.json"))
            except ValueError as error:
                raise CodexBlockedError("Codex 未生成有效的 JSON 对象") from error
            payload = json.dumps(result, ensure_ascii=False)
            if _redact(payload) != payload:
                raise CodexBlockedError("Codex 结构化输出疑含凭据，已阻止留存")
            write_doc(structured, result)
            metadata["status"] = "submitted"
            return result
        except subprocess.TimeoutExpired as error:
            metadata["status"] = "blocked"
            metadata["reason"] = "timeout"
            raise CodexBlockedError(f"Codex 调用超时（{timeout} 秒）") from error
        except (OSError, CodexBlockedError) as error:
            metadata["status"] = "blocked"
            metadata["reason"] = _redact(str(error))
            raise CodexBlockedError(metadata["reason"]) from error
        except KeyboardInterrupt:
            metadata["status"] = "interrupted"
            raise
        finally:
            for name, dest in (("events.jsonl", events), ("stderr.log", stderr)):
                path = cwd / name
                if path.exists():
                    log = _redact(path.read_text(encoding="utf-8", errors="replace"))
                    write_text(dest, log)
                    if dest == events:
                        metadata["session_id"] = _session_id(log)
            metadata["elapsed_seconds"] = round(monotonic() - started, 3)
            metadata["ended_at"] = datetime.now(timezone.utc).isoformat()
            write_doc(execution, metadata)
