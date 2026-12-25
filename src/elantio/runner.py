import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .config import Target
from .core.host_exec import host_os, resolve_target, run_host_command, windows_to_wsl
from .diagnostics import analyze_log


def _execute(argv: list[str], cwd: Path, log: Path, timeout: float, cancelled=None, *,
             env: dict[str, str] | None = None, execution_target="native", wsl_distro=None,
             repo_root=None, exclusive=False) -> dict:
    with log.open("xb" if exclusive else "wb") as output:
        result = run_host_command(
            argv, cwd=cwd, target=execution_target, wsl_distro=wsl_distro,
            env=env, timeout_s=timeout, repo_root=repo_root, _output=output, _cancelled=cancelled,
        )
        if result.block_reason or (result.timed_out and result.returncode is None):
            detail = result.block_reason or "Execution deadline expired before launch."
            output.write((detail + "\n").encode("utf-8", errors="replace"))
    status = {
        "argv": argv, "cwd": str(cwd), "exit_code": result.returncode,
        "timed_out": result.timed_out, "elapsed_seconds": round(result.duration_s, 3),
        "execution_target": execution_target, "host_os": result.host_os, "wsl_distro": result.wsl_distro,
        "target_resolved": result.target_resolved, "translated_cwd": result.translated_cwd,
    }
    if result.cancelled:
        status["cancelled"] = True
    if result.block_reason:
        status["launch_error"] = result.block_reason
    return status


def _version(executable: str, cwd: Path, timeout: float = 5, *, env=None,
             execution_target="native", wsl_distro=None) -> str | None:
    result = run_host_command(
        [executable, "--version"], cwd=cwd, timeout_s=timeout, env=env,
        target=execution_target, wsl_distro=wsl_distro, repo_root=cwd,
    )
    return result.stdout.strip() if result.status == "ok" else None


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


def _write_sources(target: Target, path: Path, path_argument=lambda path: path.as_posix()) -> None:
    # 使用原生 -F 展开已有清单，保留其相对路径和文件顺序。
    arguments = [f"-I{path_argument(item)}" for item in target.include_dirs]
    for directory in target.library_dirs:
        arguments.extend(["-y", path_argument(directory)])
    for filelist in target.filelists:
        arguments.extend(["-F", path_argument(filelist)])
    arguments.extend(path_argument(source) for source in target.sources)
    path.write_text(
        "\n".join(json.dumps(argument, ensure_ascii=False) for argument in arguments) + "\n",
        encoding="utf-8",
    )


def _remaining(limit: float, deadline: float | None) -> float:
    return min(limit, deadline - monotonic()) if deadline is not None else limit


def _run(target: Target, run_dir: Path, executable: str, result: dict, deadline=None, cancelled=None, *,
         execution_target="native", wsl_distro=None) -> None:
    resolved = resolve_target(execution_target)
    options = {"execution_target": execution_target, "wsl_distro": wsl_distro}
    path_argument = windows_to_wsl if resolved == "wsl" else str
    artifact = result["artifacts"]
    source_list = run_dir / "resolved.f"
    if resolved == "wsl":
        _write_sources(target, source_list, windows_to_wsl)
    else:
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
    command.extend(["--timing", "--assert", "--Mdir", path_argument(build_dir)])
    if target.top:
        command.extend(["--top-module", target.top])
    if target.trace_file:
        command.append("--trace-vcd")
    command.extend(target.build_args)
    command.extend(["-f", path_argument(source_list)])

    build_log = run_dir / "build.log"
    artifact["build_log"] = build_log.name
    build = _execute(command, target.root, build_log, _remaining(target.build_timeout, deadline), cancelled,
                     repo_root=target.root, **options)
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
    binary = build_dir / ("sim.exe" if resolved == "windows" else "sim")
    run_command = [path_argument(binary), *target.run_args]
    if target.seed is not None:
        run_command.append(f"+verilator+seed+{target.seed}")
    if target.uvm_test:
        run_command.append(f"+UVM_TESTNAME={target.uvm_test}")
    sim_log = run_dir / "sim.log"
    artifact["sim_log"] = sim_log.name
    simulation = _execute(run_command, run_dir, sim_log, _remaining(target.run_timeout, deadline), cancelled,
                          **options)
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
               total_timeout: float | None = None, cancelled=None,
               execution_target="native", wsl_distro=None) -> tuple[Path, dict]:
    deadline = monotonic() + total_timeout if total_timeout is not None else None
    now = datetime.now(timezone.utc)
    run_id = f"{now:%Y%m%dT%H%M%S}-{uuid4().hex[:10]}"
    run_dir = output_root.resolve() / target.name / run_id
    run_dir.mkdir(parents=True)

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
        "execution_target": execution_target,
        "host_os": host_os(),
        "wsl_distro": wsl_distro,
        "verilator_version": None,
        "phase": "setup",
        "artifacts": {},
        "stages": {},
        "diagnostics": [],
    }
    try:
        if execution_target != "wsl":
            if os.sep in executable or (os.altsep and os.altsep in executable):
                executable = str(Path(executable).resolve())
            else:
                executable = shutil.which(executable) or executable
        elif Path(executable).drive:
            executable = windows_to_wsl(executable)
        result["verilator_version"] = _version(
            executable, target.root, _remaining(5, deadline),
            execution_target=execution_target, wsl_distro=wsl_distro,
        )
        _run(target, run_dir, executable, result, deadline, cancelled,
             execution_target=execution_target, wsl_distro=wsl_distro)
    except ValueError as error:
        result.update(status="fail", reason="launch_error", error=str(error))
    except OSError as error:
        result.update(status="fail", reason="filesystem_error", error=str(error))
    result_file = run_dir / "result.json"
    temporary = run_dir / "result.json.tmp"
    temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(result_file)
    return result_file, result
