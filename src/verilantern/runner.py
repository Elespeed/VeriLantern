import json
import os
import shutil
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .config import Target
from .diagnostics import analyze_log


def _stop(process) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def _execute(argv: list[str], cwd: Path, log: Path, timeout: float, cancelled=None, *,
             env: dict[str, str] | None = None) -> dict:
    started = monotonic()
    status = {"argv": argv, "cwd": str(cwd), "exit_code": None, "timed_out": False}
    if timeout <= 0:
        log.write_text("Execution deadline expired before launch.\n", encoding="utf-8")
        return {**status, "timed_out": True, "elapsed_seconds": 0.0}
    with log.open("wb") as output:
        try:
            with subprocess.Popen(
                argv,
                cwd=cwd,
                stdout=output,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                start_new_session=os.name == "posix",
            ) as process:
                try:
                    if cancelled is None:
                        process.wait(timeout=timeout)
                    else:
                        deadline = monotonic() + timeout
                        while process.poll() is None:
                            if cancelled():
                                status["cancelled"] = True
                                _stop(process)
                                break
                            remaining = deadline - monotonic()
                            if remaining <= 0:
                                raise subprocess.TimeoutExpired(argv, timeout)
                            try:
                                process.wait(timeout=min(0.2, remaining))
                            except subprocess.TimeoutExpired:
                                continue
                except subprocess.TimeoutExpired:
                    status["timed_out"] = True
                    _stop(process)
                except KeyboardInterrupt:
                    _stop(process)
                    raise
                status["exit_code"] = process.returncode
        except OSError as error:
            status["launch_error"] = str(error)
            output.write(f"{error}\n".encode("utf-8", errors="replace"))
    status["elapsed_seconds"] = round(monotonic() - started, 3)
    return status


def _version(executable: str, cwd: Path, timeout: float = 5, *, env: dict[str, str] | None = None) -> str | None:
    if timeout <= 0:
        return None
    try:
        completed = subprocess.run(
            [executable, "--version"], cwd=cwd, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def _failure_reason(stage: dict) -> str | None:
    if stage.get("cancelled"):
        return "cancelled"
    if "launch_error" in stage:
        return "launch_error"
    if stage["timed_out"]:
        return "timeout"
    if stage["exit_code"] != 0:
        return "nonzero_exit"
    return None


def _write_sources(target: Target, path: Path) -> None:
    # 使用原生 -F 展开已有清单，保留其相对路径和文件顺序。
    arguments = [f"-I{item.as_posix()}" for item in target.include_dirs]
    for directory in target.library_dirs:
        arguments.extend(["-y", directory.as_posix()])
    for filelist in target.filelists:
        arguments.extend(["-F", filelist.as_posix()])
    arguments.extend(source.as_posix() for source in target.sources)
    path.write_text(
        "\n".join(json.dumps(argument, ensure_ascii=False) for argument in arguments) + "\n",
        encoding="utf-8",
    )


def _remaining(limit: float, deadline: float | None) -> float:
    return min(limit, deadline - monotonic()) if deadline is not None else limit


def _run(target: Target, run_dir: Path, executable: str, result: dict, deadline=None, cancelled=None) -> None:
    artifact = result["artifacts"]
    source_list = run_dir / "resolved.f"
    _write_sources(target, source_list)
    artifact["filelist"] = source_list.name
    for relative in target.runtime_files:
        destination = run_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target.root / relative, destination)
    if target.trace_file:
        (run_dir / target.trace_file).parent.mkdir(parents=True, exist_ok=True)

    result["phase"] = "build" if target.mode == "simulation" else "lint"
    build_dir = run_dir / "build"
    command = [executable]
    if target.mode == "simulation":
        command.extend(["--binary", "-j", str(target.jobs), "-o", "sim"])
    else:
        command.append("--lint-only")
    command.extend(["--timing", "--assert", "--Mdir", str(build_dir)])
    if target.top:
        command.extend(["--top-module", target.top])
    if target.trace_file:
        command.append("--trace-vcd")
    command.extend(target.build_args)
    command.extend(["-f", str(source_list)])

    build_log = run_dir / "build.log"
    artifact["build_log"] = build_log.name
    build = _execute(command, target.root, build_log, _remaining(target.build_timeout, deadline), cancelled)
    result["stages"][result["phase"]] = build
    result["diagnostics"] = [
        {**entry, "file": build_log.name} for entry in analyze_log(build_log)["diagnostics"]
    ]
    if reason := _failure_reason(build):
        result.update(status="fail", reason=reason)
        return
    if target.mode == "lint":
        result.update(status="pass", reason="lint_complete")
        return

    result["phase"] = "simulation"
    binary = build_dir / ("sim.exe" if os.name == "nt" else "sim")
    run_command = [str(binary), *target.run_args]
    if target.seed is not None:
        run_command.append(f"+verilator+seed+{target.seed}")
    if target.uvm_test:
        run_command.append(f"+UVM_TESTNAME={target.uvm_test}")
    sim_log = run_dir / "sim.log"
    artifact["sim_log"] = sim_log.name
    simulation = _execute(run_command, run_dir, sim_log, _remaining(target.run_timeout, deadline), cancelled)
    result["stages"]["simulation"] = simulation
    report = analyze_log(sim_log, target.reporter, target.uvm_test)
    result["diagnostics"].extend(
        {**entry, "file": sim_log.name} for entry in report.pop("diagnostics")
    )
    result.update(report)
    if reason := _failure_reason(simulation):
        result.update(status="fail", reason=reason)
    if target.trace_file and (run_dir / target.trace_file).is_file():
        artifact["trace"] = target.trace_file.as_posix()


def run_target(target: Target, output_root: Path, executable: str, *,
               total_timeout: float | None = None, cancelled=None) -> tuple[Path, dict]:
    deadline = monotonic() + total_timeout if total_timeout is not None else None
    now = datetime.now(timezone.utc)
    run_id = f"{now:%Y%m%dT%H%M%S}-{uuid4().hex[:10]}"
    run_dir = output_root.resolve() / target.name / run_id
    run_dir.mkdir(parents=True)
    if os.sep in executable or (os.altsep and os.altsep in executable):
        executable = str(Path(executable).resolve())
    else:
        executable = shutil.which(executable) or executable

    result = {
        "schema_version": 1,
        "target": target.name,
        "run_id": run_id,
        "started_at": now.isoformat(),
        "mode": target.mode,
        "top": target.top,
        "reporter": target.reporter,
        "seed": target.seed,
        "requested_uvm_test": target.uvm_test,
        "verilator_version": _version(executable, target.root, _remaining(5, deadline)),
        "phase": "setup",
        "artifacts": {},
        "stages": {},
        "diagnostics": [],
    }
    try:
        _run(target, run_dir, executable, result, deadline, cancelled)
    except OSError as error:
        result.update(status="fail", reason="filesystem_error", error=str(error))
    result_file = run_dir / "result.json"
    temporary = run_dir / "result.json.tmp"
    temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(result_file)
    return result_file, result
