import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verilantern.core.git_manager import create_integration, create_role_worktree, revision
from verilantern.core.storage import create_project, create_task, init_workspace, repo_lock, task_lock
from verilantern.domains.digital_ic.verilator import _checks, classify, evaluate, evaluate_locked


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def managed_counter(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    examples = Path(__file__).resolve().parents[2] / "examples"
    for name in ("counter", "uvm_counter"):
        shutil.copytree(examples / name, repo / name)
    tb = repo / "counter/tb/counter_tb.sv"
    (tb.parent / "silent_tb.sv").write_text(
        'module silent_tb; initial $finish; endmodule\n', encoding="utf-8",
    )
    with (repo / "counter/verilantern.toml").open("a", encoding="utf-8") as config:
        config.write('\n[targets.silent]\ntop="silent_tb"\nsources=["tb/silent_tb.sv"]\n')
        config.write('\n[targets.conflicting_seed]\ntop="counter_tb"\n'
                     'filelists=["filelists/counter.f"]\nrun_args=["+verilator+seed+7"]\n')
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


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
def test_matrix_resume_rechecks_hashes_and_runs_from_stage(managed_counter):
    from verilantern.core.storage import read_doc
    from verilantern.domains.digital_ic.matrix import run_matrix

    workspace, task, project, _ = managed_counter
    stages = [
        {"id": key, "simulator": "verilator", "required": True, "depends_on": dependencies,
         "cases": [{"id": "lint", "seeds": [seed],
                    "config": "counter/verilantern.toml", "target": "lint"}]}
        for key, dependencies, seed in (("input", [], 42), ("evaluation", ["input"], 43))
    ]
    matrix = {"schema_version": 1, "stages": stages}

    def run(**options):
        return run_matrix(workspace, task, project, matrix, executable=VERILATOR,
                          trusted_local=True, **options)

    first = run()
    assert first["status"] == "pass"
    resumed = run(resume=True)
    assert all(row["reused"] for row in resumed["stages"].values())
    forced = run(from_stage="evaluation")
    assert forced["stages"]["input"]["reused"]
    assert "reused" not in forced["stages"]["evaluation"]
    original = resumed["stages"]["input"]["runs"][0]["manifest"]
    evidence = read_doc(task / original)
    stale_path = next(iter(evidence["files"]))
    (task / stale_path).write_text("changed evidence", encoding="utf-8")
    checked = run(resume=True)
    assert checked["status"] == "pass"
    assert all("reused" not in row for row in checked["stages"].values())
    assert checked["stages"]["input"]["runs"][0]["manifest"] != original


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
def test_matrix_incremental_reruns_only_changed_stage_and_dependents(managed_counter):
    from verilantern.domains.digital_ic.matrix import run_matrix
    from verilantern.domains.digital_ic.verilator import _sha

    workspace, task, project, _ = managed_counter
    stages = [
        {"id": key, "simulator": "verilator", "required": True, "depends_on": dependencies,
         "cases": [{"id": "lint", "seeds": [seed], "config": "counter/verilantern.toml", "target": "lint"}]}
        for key, dependencies, seed in (("left", [], 42), ("right", [], 43), ("join", ["right"], 44))
    ]

    def run():
        return run_matrix(
            workspace, task, project, {"schema_version": 1, "stages": stages},
            executable=VERILATOR, trusted_local=True, resume=True, incremental=True,
            expected_prompt_sha=_sha(task / "prompt.md"), expected_base=project["repository"]["base_commit"],
        )

    first = run()
    assert first["status"] == "pass"
    assert run() == first
    prompt = task / "prompt.md"
    prompt.write_bytes(b"\xef\xbb\xbf" + prompt.read_bytes().replace(b"\n", b"\r\n"))
    format_only = run()
    assert format_only["result"] != first["result"]
    assert all(row["reused"] for row in format_only["stages"].values())
    stages[1]["cases"][0]["seeds"] = [45]
    (task / "prompt.md").write_text("Update the right lint seed.", encoding="utf-8")
    changed = run()
    assert changed["status"] == "pass" and changed["result"] != first["result"]
    assert changed["stages"]["left"]["reused"] is True
    assert not changed["stages"]["right"].get("reused")
    assert not changed["stages"]["join"].get("reused")


def test_invalid_or_conflicting_seed_blocks_before_tool(managed_counter):
    workspace, task, project, _ = managed_counter
    for seed in (False, 0, 2**31, "42"):
        blocked = evaluate(workspace, task, project, "counter/verilantern.toml", "smoke",
                           "verilantern-nonexistent-tool", seed=seed)
        assert blocked["failure_class"] == "policy_violation"
        assert "显式 seed" in blocked["reason"]
    conflict = evaluate(workspace, task, project, "counter/verilantern.toml", "conflicting_seed",
                        "verilantern-nonexistent-tool", seed=5)
    assert conflict["failure_class"] == "policy_violation"
    assert "+verilator+seed+" in conflict["reason"]


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
def test_recorded_seed_matches_real_argv_and_requires_check_marker(managed_counter):
    workspace, task, project, _ = managed_counter
    evidence = evaluate(workspace, task, project, "counter/verilantern.toml", "smoke",
                        VERILATOR, seed=603, require_checks=True)
    assert evidence["simulator_executed"]
    assert evidence["seed"] == 603
    assert "+verilator+seed+603" in evidence["stages"]["simulation"]["argv"]
    assert evidence["checks"] is None
    assert evidence["verdict"] == "unknown"


def test_candidate_resolution_matches_task_and_managed_role(managed_counter):
    workspace, task, project, _ = managed_counter
    with task_lock(task), repo_lock(project):
        integration = create_integration(workspace, project, task.name)
        head = revision(integration)["commit"]
        role = create_role_worktree(workspace, project, task.name, "debug", "a001", base_commit=head)
        allowed = evaluate_locked(workspace, task, project, "counter/verilantern.toml", "smoke",
                                  "verilantern-nonexistent-tool", candidate_worktree=role)
        denied = evaluate_locked(workspace, task, project, "counter/verilantern.toml", "smoke",
                                 "verilantern-nonexistent-tool", candidate_worktree=Path(project["repository"]["path"]))
    assert allowed["snapshot"]["commit"] == head
    assert allowed["failure_class"] == "infrastructure"
    assert denied["failure_class"] == "policy_violation"


@pytest.mark.parametrize(("lines", "count"), [
    ("PASS\nVL_CHECKS=23\n", 23), ("VL_CHECKS=0\n", 0), ("PASS\n", None),
    ("VL_CHECKS=1\nVL_CHECKS=2\n", None), ("VL_CHECKS=one\n", None),
])
def test_check_count_is_required_to_be_unique(tmp_path, lines, count):
    log = tmp_path / "sim.log"
    log.write_text(lines, encoding="utf-8")
    assert _checks(log) == count


@pytest.fixture
def managed_uvm_counter(managed_counter):
    workspace, _, project, _ = managed_counter
    project = create_project(workspace, "uvm", Path(project["repository"]["path"]), "digital_ic",
                             ["counter", "uvm_counter"])
    return workspace, create_task(workspace, "uvm", "check", "验证 UVM 计数器"), project


def test_uvm_root_requires_explicit_authorization(managed_uvm_counter, tmp_path, monkeypatch):
    workspace, task, project = managed_uvm_counter
    external = tmp_path / "external"
    (external / "src/dpi").mkdir(parents=True)
    for name in ("src/uvm_pkg.sv", "src/uvm_macros.svh", "src/dpi/uvm_dpi.cc"):
        (external / name).touch()
    monkeypatch.setenv("UVM_HOME", str(external))
    def evidence(roots):
        return evaluate(workspace, task, project, "uvm_counter/verilantern.toml", "uvm_smoke",
                        "verilantern-nonexistent-tool", external_read=roots)

    for roots in ((), (external.parent,), (Path("external"),)):
        assert evidence(roots)["failure_class"] == "policy_violation"
    missing = evidence((external.resolve(),))
    assert missing["failure_class"] == "infrastructure"
    assert "src/dpi/uvm_dpi.cc" in missing["external_library"]["files"]


UVM_HOME = os.environ.get("UVM_HOME")


@pytest.mark.skipif(not (shutil.which(VERILATOR) and UVM_HOME), reason="Verilator or UVM is unavailable")
@pytest.mark.parametrize(("target", "test", "verdict", "errors"), [
    ("uvm_smoke", "counter_smoke", "pass", 0),
    ("uvm_scoreboard_error", "counter_bad_expectation", "fail", 1),
])
def test_real_uvm_counter(managed_uvm_counter, target, test, verdict, errors):
    workspace, task, project = managed_uvm_counter
    library = Path(UVM_HOME).resolve(strict=True)
    evidence = evaluate(workspace, task, project, "uvm_counter/verilantern.toml", target,
                        VERILATOR, external_read=(library,))
    assert evidence["verdict"] == verdict, evidence["reason"]
    uvm = evidence["uvm"]
    assert uvm["requested_test"] == uvm["test"] == test
    assert uvm["counts"]["error"] == errors
    assert uvm["counts"]["fatal"] == 0
    dependency = evidence["external_library"]
    assert dependency["root"] == str(library)
    assert len(dependency["files"]) > 3
