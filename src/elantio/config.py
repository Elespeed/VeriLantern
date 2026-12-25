import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


EXECUTION_TARGETS = ("native", "windows", "wsl", "linux")


@dataclass(frozen=True)
class Target:
    name: str
    root: Path
    mode: str
    top: str | None
    filelists: tuple[Path, ...]
    sources: tuple[Path, ...]
    include_dirs: tuple[Path, ...]
    library_dirs: tuple[Path, ...]
    build_args: tuple[str, ...]
    run_args: tuple[str, ...]
    runtime_files: tuple[Path, ...]
    trace_file: Path | None
    reporter: str
    uvm_test: str | None
    seed: int | None
    build_timeout: int
    run_timeout: int
    jobs: int
    execution_target: str = "native"
    wsl_distro: str | None = None


def load_target(config_file: Path, name: str) -> Target:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) is None:
        raise ValueError(f"Invalid target name: {name!r}")

    config_file = config_file.resolve()
    root = config_file.parent
    with config_file.open("rb") as source:
        config = tomllib.load(source)
    if config.get("version") != 1:
        raise ValueError("Expected version = 1 in the project configuration")
    targets = config.get("targets")
    if not isinstance(targets, dict) or not isinstance(targets.get(name), dict):
        raise ValueError(f"Target {name!r} is missing from {config_file}")
    target = targets[name]

    def optional_text(key: str) -> str | None:
        value = target.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name}.{key} must be a nonempty string")
        return value

    def string_list(key: str) -> tuple[str, ...]:
        values = target.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise ValueError(f"{name}.{key} must be an array of nonempty strings")
        return tuple(values)

    def input_paths(key: str) -> tuple[Path, ...]:
        paths = []
        for value in string_list(key):
            expanded = os.path.expandvars(value)
            if re.search(r"\$\{[^}]+\}|\$[A-Za-z_]\w*", expanded):
                raise ValueError(f"{name}.{key} references an unset variable: {value}")
            paths.append((root / expanded).resolve())
        return tuple(paths)

    def run_path(value: str) -> Path:
        path = Path(value)
        if path.is_absolute() or path.anchor or ".." in path.parts or not path.parts:
            raise ValueError(f"Expected a run-relative file path, got {value!r}")
        return path

    def positive_int(key: str, default: int) -> int:
        value = target.get(key, default)
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name}.{key} must be a positive integer")
        return value

    execution_target = optional_text("execution_target") or "native"
    if execution_target not in EXECUTION_TARGETS:
        raise ValueError(f"{name}.execution_target must be one of {', '.join(EXECUTION_TARGETS)}")

    mode = optional_text("mode") or "simulation"
    if mode not in {"simulation", "lint"}:
        raise ValueError(f"Unsupported mode: {mode!r}")
    top = optional_text("top")
    if mode == "simulation" and top is None:
        raise ValueError(f"{name}.top is required for simulation")

    uvm_test = optional_text("uvm_test")
    reporter = optional_text("reporter") or ("uvm" if uvm_test else "markers")
    if reporter not in {"markers", "exit_code", "uvm"}:
        raise ValueError(f"Unsupported reporter: {reporter!r}")
    if uvm_test and (mode != "simulation" or reporter != "uvm"):
        raise ValueError("uvm_test requires simulation mode and the uvm reporter")

    seed = positive_int("seed", 1) if "seed" in target else None
    if seed is not None and seed > 2**31 - 1:
        raise ValueError(f"{name}.seed must be at most 2147483647")
    filelists = input_paths("filelists")
    sources = input_paths("sources")
    if not filelists and not sources:
        raise ValueError(f"{name} requires filelists or sources")

    trace = optional_text("trace_file")
    trace_file = run_path(trace) if trace else None
    if trace_file and (mode != "simulation" or trace_file.suffix.lower() != ".vcd"):
        raise ValueError("trace_file requires simulation mode and a .vcd file")
    runtime_files = tuple(run_path(value) for value in string_list("runtime_files"))

    reserved_files = {"build", "build.log", "sim.log", "resolved.f", "result.json"}
    for path in (*runtime_files, *((trace_file,) if trace_file else ())):
        if path.parts[0] in reserved_files:
            raise ValueError(f"Path reserved by Elantio: {path}")
    if trace_file in runtime_files:
        raise ValueError("trace_file overlaps a staged runtime file")

    return Target(
        name=name,
        root=root,
        mode=mode,
        top=top,
        filelists=filelists,
        sources=sources,
        include_dirs=input_paths("include_dirs"),
        library_dirs=input_paths("library_dirs"),
        build_args=string_list("build_args"),
        run_args=string_list("run_args"),
        runtime_files=runtime_files,
        trace_file=trace_file,
        reporter=reporter,
        uvm_test=uvm_test,
        seed=seed,
        build_timeout=positive_int("build_timeout", 300),
        run_timeout=positive_int("run_timeout", 30),
        jobs=positive_int("jobs", 2),
        execution_target=execution_target,
        wsl_distro=optional_text("wsl_distro"),
    )
