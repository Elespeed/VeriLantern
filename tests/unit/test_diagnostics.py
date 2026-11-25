import pytest

from verilantern.diagnostics import analyze_log


@pytest.mark.parametrize(
    ("log", "expected", "status", "reason"),
    [
        ("PASS counter\n", None, "pass", "pass_marker"),
        ("", None, "unknown", "pass_marker_missing"),
        ("PASS counter\n[20] %Error: Assertion failed\n", None, "fail", "simulation_error"),
        ("UVM_ERROR @ 0: top [SCOREBOARD] mismatch\n", "test_a", "fail", "uvm_error"),
        ("UVM_INFO @ 0: reporter [RNTST] Running test test_a...\n", "test_a",
         "unknown", "uvm_summary_missing"),
        ("--- UVM Report Summary ---\nUVM_ERROR : 0\nUVM_FATAL : 0\n", "test_a",
         "unknown", "uvm_test_unconfirmed"),
        ("UVM_INFO @ 0: reporter [RNTST] Running test test_a...\n"
         "--- UVM Report Summary ---\nUVM_ERROR : 0\nUVM_FATAL : 0\n",
         "test_a", "pass", "uvm_summary"),
    ],
)
def test_verdict(tmp_path, log, expected, status, reason):
    path = tmp_path / "sim.log"
    path.write_text(log, encoding="utf-8")
    result = analyze_log(path, reporter="uvm" if expected else "markers", expected_test=expected)
    assert (result["status"], result["reason"]) == (status, reason)


def test_first_error_retained_after_warning_budget(tmp_path):
    path = tmp_path / "build.log"
    path.write_text("%Warning: Repeated\n" * 25 + "%Error: Missing module\n", encoding="utf-8")
    result = analyze_log(path)
    assert result["diagnostics"][-1]["line"] == 26
    assert result["diagnostics"][-1]["severity"] == "error"
