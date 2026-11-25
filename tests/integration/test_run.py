import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
COUNTER = ROOT / "examples" / "counter" / "verilantern.toml"
UVM = ROOT / "examples" / "uvm_counter" / "verilantern.toml"
MISSING_SOURCE = ROOT / "tests" / "cases" / "missing_source"
VERILATOR = os.environ.get("VERILATOR") or "verilator"
pytestmark = pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")


def command(*args):
    return subprocess.run(
        [sys.executable, "-m", "verilantern", *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=1200,
    )


def run_case(name, config, output):
    process = command("run", name, "--config", config, "--output-root", output)
    assert process.stdout, process.stderr
    summary = json.loads(process.stdout)
    path = Path(summary["result"])
    assert path.parent.parent.name == name
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["schema_version"] == 1
    assert summary["status"] == result["status"]
    return process.returncode, path, result


def test_smoke_and_trace(tmp_path):
    code, path, result = run_case("smoke", COUNTER, tmp_path)
    assert (code, result["reason"]) == (0, "pass_marker"), result
    trace = path.parent / result["artifacts"]["trace"]
    names = command("signals", trace, "--match", "count")
    assert names.returncode == 0, names.stderr
    signal = next(name for name in json.loads(names.stdout)["signals"] if name.endswith(".count"))
    wave = command("wave", trace, signal, "--end", 40_000)
    assert wave.returncode == 0, wave.stderr
    assert any(int(change["value"], 2) == 3 for change in json.loads(wave.stdout)["changes"])


def test_lint_without_testbench(tmp_path):
    code, _, result = run_case("lint", COUNTER, tmp_path)
    assert (code, result["phase"], result["status"]) == (0, "lint", "pass"), result
    assert "simulation" not in result["stages"]


def test_assertion_failure(tmp_path):
    code, _, result = run_case("bad_expectation", COUNTER, tmp_path)
    assert (code, result["phase"], result["status"]) == (1, "simulation", "fail"), result
    assert any("counter expected" in entry["message"] for entry in result["diagnostics"])


def test_compile_failure(tmp_path):
    code, _, result = run_case("missing_source", MISSING_SOURCE / "case.toml", tmp_path)
    expected = json.loads((MISSING_SOURCE / "expected" / "result.json").read_text(encoding="utf-8"))
    assert code == 1
    assert result["phase"] == expected["phase"]
    assert result["status"] == expected["status"]
    assert any(
        expected["diagnostic_contains"] in entry["message"] for entry in result["diagnostics"]
    ), result


@pytest.mark.skipif(not os.environ.get("UVM_HOME"), reason="Set UVM_HOME to run UVM integration")
@pytest.mark.parametrize(
    ("name", "test_class", "expected_status", "expected_errors"),
    [
        ("uvm_smoke", "counter_smoke", 0, 0),
        ("uvm_scoreboard_error", "counter_bad_expectation", 1, 1),
    ],
)
def test_uvm_case(tmp_path, name, test_class, expected_status, expected_errors):
    code, _, result = run_case(name, UVM, tmp_path)
    assert code == expected_status, result
    assert result["uvm"]["test"] == test_class
    assert result["uvm"]["counts"]["error"] == expected_errors
    if expected_errors:
        assert any("COUNT_MISMATCH" in entry["message"] for entry in result["diagnostics"])
