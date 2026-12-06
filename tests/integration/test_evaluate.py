import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verilantern.core.storage import create_project, create_task, init_workspace
from verilantern.domains.digital_ic.verilator import classify, evaluate


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def managed_counter(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    shutil.copytree(Path(__file__).resolve().parents[2] / "examples/counter", repo / "counter")
    tb = repo / "counter/tb/counter_tb.sv"
    (tb.parent / "silent_tb.sv").write_text(
        'module silent_tb; initial $finish; endmodule\n', encoding="utf-8",
    )
    with (repo / "counter/verilantern.toml").open("a", encoding="utf-8") as config:
        config.write('\n[targets.silent]\ntop="silent_tb"\nsources=["tb/silent_tb.sv"]\n')
    _git(repo, "init")
    _git(repo, "add", "--all")
    _git(repo, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-m", "base")
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "counter", repo, "digital_ic", ["counter"])
    task = create_task(workspace, "counter", "check", "验证计数器")
    # 任务需要从注册提交读取源码，保留用户 checkout 的改动。
    tb.write_text("broken user checkout\n", encoding="utf-8")
    return workspace, task, project, tb


def test_block_on_missing_tool_or_disallowed_path(managed_counter):
    workspace, task, project, _ = managed_counter
    evidence = evaluate(workspace, task, project, "counter/verilantern.toml", "smoke",
                        "verilantern-nonexistent-tool")
    assert (evidence["verdict"], evidence["failure_class"]) == ("blocked", "infrastructure")
    outside = evaluate(workspace, task, project, "../user.toml", "smoke",
                       "verilantern-nonexistent-tool")
    assert (outside["verdict"], outside["failure_class"]) == ("blocked", "policy_violation")


VERILATOR = os.environ.get("VERILATOR") or "verilator"


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
@pytest.mark.parametrize(("target", "verdict"), [
    ("smoke", "pass"), ("bad_expectation", "fail"), ("silent", "unknown"),
])
def test_real_counter_uses_registered_snapshot(managed_counter, target, verdict):
    workspace, task, project, user_tb = managed_counter
    evidence = evaluate(workspace, task, project, "counter/verilantern.toml", target, VERILATOR)
    assert evidence["verdict"] == verdict, evidence
    assert evidence["acceptance"] == "unknown"
    assert evidence["snapshot"]["commit"] == project["repository"]["base_commit"]
    assert user_tb.read_text() == "broken user checkout\n"
    assert json.loads((task / evidence["simulator_result"]).read_text())["status"] == verdict
    assert all((task / name).is_file() for name in evidence["files"])


def test_timeout_classification():
    assert classify({"status": "fail", "reason": "timeout"}) == ("blocked", "timeout")
