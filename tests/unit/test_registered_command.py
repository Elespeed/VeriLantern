import hashlib
import sys

import pytest

from verilantern.core.storage import init_workspace, write_doc
from verilantern.domains.digital_ic.registered_command import run_registered


def _step(code, *argv):
    return {"executable": sys.executable, "argv": ["-c", code, *argv], "timeout": 15}


@pytest.fixture
def command_fixture(tmp_path):
    workspace = init_workspace(tmp_path / "workspace")
    worktree = tmp_path / "worktree"
    rtl = worktree / "rtl"
    rtl.mkdir(parents=True)
    (rtl / "counter.sv").write_text("module counter; endmodule\n", encoding="utf-8")
    setup = {
        "simulator": "modelsim",
        "probe": _step("print('ModelSim Tool Simulation Test Fixture 2020.4')"),
        "steps": [
            _step("import sys,pathlib; assert pathlib.Path(sys.argv[1]).is_file()", "{input_rtl}"),
            _step("import sys; assert sys.argv[1:]==['smoke','42'];print('# PASS counter')",
                  "{target}", "{seed}"),
        ],
        "inputs": {"input_rtl": "rtl/counter.sv"},
        "parser": "markers",
    }

    def execute(*, simulator="modelsim", trusted=True, scope=("rtl",)):
        write_doc(workspace / "config/simulators.yaml", {"schema_version": 1, "registrations": {"ms": setup}})
        evidence = tmp_path / "evidence"
        result = run_registered(workspace, worktree, evidence, "ms", simulator=simulator,
                                read_scopes=scope, target="smoke", seed=42, trusted_local=trusted)
        return result, evidence

    return setup, execute


def test_registered_modelsim_markers_and_evidence_hashes(command_fixture):
    _, execute = command_fixture
    result, evidence = execute()
    assert result["verdict"] == "pass"
    assert result["acceptance"] == "unknown"
    assert result["license"] == "observed_working"
    assert result["inputs"]["input_rtl"]["path"] == "rtl/counter.sv"
    assert "Test Fixture" in result["version"]
    assert "PASS counter" in (evidence / "simulator.normalized.log").read_text()
    for filename, sha in result["files"].items():
        assert hashlib.sha256((evidence / filename).read_bytes()).hexdigest() == sha


@pytest.mark.parametrize(("change", "expected"), [
    ("no_auth", "policy_violation"), ("outside_scope", "policy_violation"),
    ("other_simulator", "policy_violation"), ("arbitrary_token", "policy_violation"),
    ("bad_output", "policy_violation"), ("missing_tool", "infrastructure"),
])
def test_rejects_invalid_registration_before_steps(command_fixture, change, expected):
    setup, execute = command_fixture
    args = {}
    if change == "no_auth":
        args["trusted"] = False
    elif change == "outside_scope":
        args["scope"] = ("tb",)
    elif change == "other_simulator":
        args["simulator"] = "questa"
    elif change == "arbitrary_token":
        setup["steps"][0]["argv"].append("{input_rtl.__class__}")
    elif change == "bad_output":
        setup["output_files"] = ["../../outside.txt"]
    else:
        setup["probe"]["executable"] = sys.executable + "-absent"
    result, _ = execute(**args)
    assert (result["verdict"], result["failure_class"]) == ("blocked", expected)
    assert "probe" not in result and result["stages"] == []


@pytest.mark.parametrize(("output", "verdict", "license_status"), [
    ("# Normal exit", "unknown", "unknown"),
    ("# ** Error: elaboration failed\n# PASS counter", "fail", "unknown"),
    ("# Failed to obtain license\n# PASS counter", "blocked", "unavailable"),
])
def test_does_not_accept_missing_checks_errors_or_license_failure(command_fixture, output,
                                                                verdict, license_status):
    setup, execute = command_fixture
    setup["steps"][-1] = _step(f"print({output!r})")
    result, _ = execute()
    assert result["verdict"] == verdict
    assert result["license"] == license_status


def test_timeout_retains_step_evidence(command_fixture):
    setup, execute = command_fixture
    setup["steps"][0] = _step("import time;time.sleep(60)")
    setup["steps"][0]["timeout"] = 1
    result, _ = execute()
    assert (result["verdict"], result["failure_class"]) == ("blocked", "timeout")
    assert result["stages"][0]["timed_out"]
    assert set(result["files"]) == {"probe.log", "step-01.log"}
