import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verilantern.core.storage import create_project, create_task, init_workspace, read_doc
from verilantern.domains.digital_ic.matrix import run_matrix


VERILATOR = os.environ.get("VERILATOR") or "verilator"


@pytest.mark.skipif(not shutil.which(VERILATOR) or not os.environ.get("UVM_HOME"),
                    reason="Verilator and UVM_HOME are required")
def test_sv_then_uvm_uses_the_same_tree(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    shutil.copytree(Path(__file__).resolve().parents[2] / "examples", repo / "examples")
    for args in (["init", "-q"], ["add", "examples"], ["-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "counter", repo, "digital_ic", ["examples"])
    task = create_task(workspace, "counter", "mixed", "先运行普通 TB，再运行 UVM")
    stages = []
    for phase, case, target, depends, seed in [
        ("smoke", "counter", "smoke", [], 42),
        ("uvm", "uvm_counter", "uvm_smoke", ["smoke"], 43),
    ]:
        stages.append({
            "id": phase, "simulator": "verilator", "required": True, "depends_on": depends,
            "cases": [{"id": case, "target": target, "config": f"examples/{case}/verilantern.toml",
                       "seeds": [seed]}],
        })
    outcome = run_matrix(workspace, task, project, {"schema_version": 1, "stages": stages},
                         executable=VERILATOR, external_read=[Path(os.environ["UVM_HOME"])],
                         trusted_local=True)
    assert outcome["status"] == "pass", outcome
    assert outcome["acceptance"] == "unknown"
    for key, expected_seed in (("smoke", 42), ("uvm", 43)):
        manifest = read_doc(task / outcome["stages"][key]["runs"][0]["manifest"])
        assert manifest["snapshot"]["tree"] == outcome["snapshot"]["tree"]
        assert manifest["seed"] == expected_seed
        if key == "uvm":
            assert manifest["uvm"]["test"] == "counter_smoke"
