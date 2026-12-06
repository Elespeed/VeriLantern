import argparse
import json
import os
import sys
from pathlib import Path

from .config import load_target
from .runner import run_target
from .wave import list_signals, query_wave


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verilantern", description="Run Verilator and collect RTL debugging evidence."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Build and run a configured target")
    run.add_argument("target")
    run.add_argument("--config", type=Path, default=Path("verilantern.toml"))
    run.add_argument("--output-root", type=Path, help="Override .verilantern/runs")
    run.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")

    inspect = commands.add_parser("inspect", help="Read the structured result of a run")
    inspect.add_argument("result", type=Path, help="Path to result.json or its directory")

    signals = commands.add_parser("signals", help="List VCD signals without reading changes")
    signals.add_argument("trace", type=Path)
    signals.add_argument("--match", default="")
    signals.add_argument("--limit", type=int, default=30)

    wave = commands.add_parser("wave", help="Query one signal over a bounded VCD tick range")
    wave.add_argument("trace", type=Path)
    wave.add_argument("signal")
    wave.add_argument("--start", type=int, default=0)
    wave.add_argument("--end", type=int, required=True)
    wave.add_argument("--limit", type=int, default=30)

    from .task_cli import add_commands
    add_commands(commands)

    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command in {"workspace", "project", "task"}:
            from .task_cli import dispatch
            try:
                return dispatch(args)
            except BlockingIOError as error:
                print(f"verilantern: {error}", file=sys.stderr)
                return 3
        if args.command == "run":
            target = load_target(args.config, args.target)
            root = args.output_root or (target.root / ".verilantern" / "runs")
            result_file, result = run_target(target, root, args.verilator)
            print(json.dumps({
                "result": str(result_file),
                "status": result["status"],
                "phase": result["phase"],
                "reason": result["reason"],
            }))
            return {"pass": 0, "fail": 1, "unknown": 3}[result["status"]]
        if args.command == "inspect":
            path = args.result / "result.json" if args.result.is_dir() else args.result
            with path.open(encoding="utf-8") as source:
                data = json.load(source)
        elif args.command == "signals":
            data = list_signals(args.trace, args.match, args.limit)
        else:
            data = query_wave(args.trace, args.signal, args.start, args.end, args.limit)
        print(json.dumps(data, indent=2, ensure_ascii=False))
    except (OSError, ValueError) as error:
        print(f"verilantern: {error}", file=sys.stderr)
        return 2
    return 0
