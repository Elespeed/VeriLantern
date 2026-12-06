import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verilantern.core.storage import create_project, create_task, init_workspace, read_doc
from verilantern.domains.digital_ic.debug_loop import repair


VERILATOR = os.environ.get("VERILATOR") or "verilator"


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
@pytest.mark.parametrize("fixed", [True, False])
def test_debug_reproduce_repair_and_regression(tmp_path, fixed):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "examples/counter", repo / "counter")
    rtl = repo / "counter/rtl/counter.sv"
    known_good = rtl.read_text(encoding="utf-8")
    rtl.write_text(known_good.replace("count + 8'd1", "count + 8'd2"), encoding="utf-8")
    for args in (["init", "-q"], ["add", "counter"], ["-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "-qm", "Injected counter bug"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    project_scope = ["counter"]
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "counter", repo, "digital_ic", project_scope)
    task = create_task(workspace, "counter", "repair", "诊断计数器累加错误")

    def propose(role, context, archive, **kwargs):
        if role == "debug":
            assert "counter expected 3, got 6" in context["failure"]["diagnostics"][0]["message"]
            return {"hypothesis": "Count increments by two each cycle", "evidence": context["failure"]["run"]}
        return {"source": known_good if fixed else context["rtl_source"]}

    result = repair(workspace, task, project, config="counter/verilantern.toml", target="smoke",
                    rtl="counter/rtl/counter.sv", seed=42, regressions=[("lint", 42), ("smoke", 43)],
                    trusted_local=True, verilator=VERILATOR, max_attempts=1, proposer=propose)
    assert result["status"] == ("repaired" if fixed else "failed"), result
    assert result["agent_source"] == "fixture"
    first = read_doc(task / result["initial_failure"])
    reproduction = read_doc(task / result["reproduction"])
    assert first["verdict"] == reproduction["verdict"] == "fail"
    assert first["seed"] == reproduction["seed"] == 42
    assert first["snapshot"]["commit"] == reproduction["snapshot"]["commit"] == project["repository"]["base_commit"]
    if fixed:
        attempt = result["attempts"][0]
        assert all(row["verdict"] == "pass" for row in attempt["regression"])
        retest = read_doc(task / attempt["retest"])
        assert retest["verdict"] == "pass" and retest["seed"] == 42
        assert retest["snapshot"]["tree"] == result["tree"]
        assert first["snapshot"]["files"]["counter/tb/counter_tb.sv"] == retest["snapshot"]["files"]["counter/tb/counter_tb.sv"]
    else:
        assert result["attempts"][0]["status"] == "no_progress"
    assert "count + 8'd2" in rtl.read_text(encoding="utf-8")
