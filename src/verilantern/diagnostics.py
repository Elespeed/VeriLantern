import re
from pathlib import Path


VERILATOR_DIAGNOSTIC = re.compile(r"^%(Error|Warning)(?:-[\w]+)?(?::|\b)")
UVM_MESSAGE = re.compile(r"^UVM_(ERROR|FATAL)\s+(?!\s*:)\S")
UVM_COUNT = re.compile(r"^UVM_(INFO|WARNING|ERROR|FATAL)\s*:\s*(\d+)\s*$")
UVM_TEST = re.compile(r"\[RNTST\]\s+Running test (\S+?)\.*\s*$")
PASS_MARKER = re.compile(r"^\s*PASS\b")
FAIL_MARKER = re.compile(r"^\s*FAIL\b")
RUNTIME_ASSERTION = re.compile(r"Assertion failed|^%Error(?::|-|\b)")


def analyze_log(
    path: Path, reporter: str = "markers", expected_test: str | None = None
) -> dict:
    diagnostics = []
    pass_seen = False
    fail_seen = False
    uvm_counts = None
    actual_test = None
    with path.open(encoding="utf-8", errors="replace") as log:
        for number, raw_line in enumerate(log, 1):
            line = raw_line.rstrip()
            severity = None
            if diagnostic := VERILATOR_DIAGNOSTIC.match(line):
                severity = diagnostic[1].lower()
            elif reporter == "uvm" and UVM_MESSAGE.match(line):
                severity = "error"
            elif FAIL_MARKER.match(line) or RUNTIME_ASSERTION.search(line):
                severity = "error"

            if severity == "error":
                fail_seen = True
            if severity and len(diagnostics) < 20:
                diagnostics.append(
                    {"severity": severity, "line": number, "message": line[:800]}
                )
            elif severity == "error" and not any(
                item["severity"] == "error" for item in diagnostics
            ):
                # 即使前面有大量警告，也要保留第一条错误。
                diagnostics[-1] = {
                    "severity": severity, "line": number, "message": line[:800]
                }
            if PASS_MARKER.match(line):
                pass_seen = True

            if reporter == "uvm":
                if match := UVM_TEST.search(line):
                    actual_test = match[1]
                if line.strip() == "--- UVM Report Summary ---":
                    uvm_counts = {}
                if uvm_counts is not None and (count := UVM_COUNT.match(line.lstrip())):
                    uvm_counts[count[1].lower()] = int(count[2])

    details = {"diagnostics": diagnostics}
    if reporter == "uvm":
        details["uvm"] = {"test": actual_test, "counts": uvm_counts}
        summary_present = uvm_counts is not None and {"error", "fatal"} <= uvm_counts.keys()
        if fail_seen or (summary_present and (uvm_counts["error"] or uvm_counts["fatal"])):
            status, reason = "fail", "uvm_error"
        elif expected_test is not None and actual_test != expected_test:
            status, reason = "unknown", "uvm_test_unconfirmed"
        elif not summary_present:
            status, reason = "unknown", "uvm_summary_missing"
        else:
            status, reason = "pass", "uvm_summary"
    elif fail_seen:
        status, reason = "fail", "simulation_error"
    elif reporter == "exit_code" or pass_seen:
        status = "pass"
        reason = "exit_code" if reporter == "exit_code" else "pass_marker"
    else:
        status, reason = "unknown", "pass_marker_missing"
    return {**details, "status": status, "reason": reason}
