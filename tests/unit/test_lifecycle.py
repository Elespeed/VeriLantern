"""Task 04 lifecycle-automation 单元测试：状态流转、真实门禁验证、祖先刷新、证据报告与恢复。"""

from __future__ import annotations

import json
import subprocess

import pytest

from verilantern.cli import main
from verilantern.core import lifecycle, storage


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Repo\n", encoding="utf-8")
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
        ["add", "."],
        ["commit", "-qm", "init"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    return repo


def _head(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _branch(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "HEAD"], capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_lifecycle_transitions_enforce_verifiable_gates_and_refresh_ancestors(tmp_path):
    repo = _init_repo(tmp_path)
    root = storage.create_managed_project(repo, "root", title="根项目")
    sub = storage.create_managed_project(repo, "sub", title="子项目", parent_id="root")
    t1 = storage.create_managed_task(repo, "sub", "t1", title="任务一")
    storage.write_doc(t1 / "plan.yaml", {
        "schema_version": 1, "kind": "documentation-task-plan", "task_id": "t1",
        "nodes": [
            {"id": "impl", "depends_on": [], "objective": "实现"},
            {"id": "review", "depends_on": ["impl"], "gate": "独立审核"},
        ],
    })

    # draft -> completed 非法跳过
    with pytest.raises(ValueError, match="非法状态流转"):
        lifecycle.transition_task(repo, "sub", "t1", "completed")

    # 未授权进入 running 必须拒绝
    lifecycle.transition_task(repo, "sub", "t1", "planned")
    with pytest.raises(ValueError, match="显式执行授权"):
        lifecycle.transition_task(repo, "sub", "t1", "running")

    # 授权后进入 running
    r_run = lifecycle.transition_task(repo, "sub", "t1", "running", nodes_update={"impl": "completed"}, authorized=True)
    assert r_run["status"] == "running"
    assert storage.read_doc(root / "status.json")["status"] == "running"

    # 仅凭 report.md 无测试与独立审核回执，必须拒绝 completed
    (t1 / "report.md").write_text("# 人工审核摘要\n\n通过。\n", encoding="utf-8")
    with pytest.raises(ValueError, match="evidence/collected.json"):
        lifecycle.transition_task(
            repo, "sub", "t1", "completed",
            nodes_update={"review": "completed"},
            acceptance={"verdict": "pass", "gate_ids": ["review"]},
            remaining=[], evidence=["report.md"],
        )

    # 先收集结构化测试回执，再签署绑定了 evidence/collected.json 的独立审核回执
    junit = tmp_path / "pass.xml"
    junit.write_text('<testsuite tests="1"><testcase name="ok"/></testsuite>\n', encoding="utf-8")
    lifecycle.collect_evidence(repo, "sub", "t1", junit_xml=junit, extra_evidence=["report.md"])
    lifecycle.record_review_receipt(
        repo, "sub", "t1", reviewer="independent-reviewer", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    with pytest.raises(ValueError, match="authorized_integration"):
        lifecycle.transition_task(
            repo, "sub", "t1", "completed",
            nodes_update={"review": "completed"},
            acceptance={"verdict": "pass", "gate_ids": ["review"]},
            integration={"status": "merged", "target_ref": _branch(repo), "verified_commit": _head(repo)},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
            authorized_integration=False,
        )
    with pytest.raises(ValueError, match="Git 中不存在"):
        lifecycle.transition_task(
            repo, "sub", "t1", "completed",
            nodes_update={"review": "completed"},
            acceptance={"verdict": "pass", "gate_ids": ["review"]},
            integration={"status": "merged", "target_ref": _branch(repo), "verified_commit": "0" * 40},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
            authorized_integration=True,
        )

    # 满足真实测试+审核回执与真实 Git 提交绑定后合法 completed，且自动刷新祖先状态
    r_done = lifecycle.transition_task(
        repo, "sub", "t1", "completed",
        nodes_update={"review": "completed"},
        acceptance={"verdict": "pass", "gate_ids": ["review"]},
        integration={"status": "merged", "target_ref": _branch(repo), "verified_commit": _head(repo)},
        remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        authorized_integration=True,
    )
    assert r_done["status"] == "completed"
    assert storage.read_doc(sub / "status.json")["status"] == "completed"
    assert storage.read_doc(root / "status.json")["status"] == "completed"
    assert storage.read_doc(root / "status.json")["summary"]["acceptance_counts"] == {"pass": 1}

    oplog = lifecycle.inspect_oplog(repo, "sub", "t1")
    assert len(oplog["entries"]) == 6
    assert oplog["uncommitted"] == []


def test_evidence_collection_all_skipped_is_not_passed_and_report_preserves_narrative(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "rep", title="报告项目")
    t1 = storage.create_managed_task(repo, "rep", "t1", title="报告任务")

    # 全部跳过的 JUnit 绝不可判为 all_passed=True
    skipped_xml = tmp_path / "skipped.xml"
    skipped_xml.write_text(
        '<testsuite name="pytest" tests="2"><testcase name="a"><skipped/></testcase><testcase name="b"><skipped/></testcase></testsuite>\n',
        encoding="utf-8",
    )
    rec_skip = lifecycle.collect_evidence(repo, "rep", "t1", junit_xml=skipped_xml)
    assert rec_skip["tests"]["passed"] == 0
    assert rec_skip["tests"]["all_passed"] is False

    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuite name="pytest" tests="3"><testcase name="a"/><testcase name="b"/><testcase name="c"/></testsuite>\n',
        encoding="utf-8",
    )
    (t1 / "report.md").write_text("# 人工语义报告\n\n这是保留的人工结论。\n", encoding="utf-8")
    receipt = lifecycle.collect_evidence(
        repo, "rep", "t1", junit_xml=junit, test_command="pytest -q", extra_evidence=["report.md"],
    )
    assert receipt["tests"]["passed"] == 3
    assert receipt["tests"]["all_passed"] is True
    assert receipt["git"]["head_commit"] is not None

    report_path = lifecycle.generate_report(repo, "rep", "t1")
    text = report_path.read_text(encoding="utf-8")
    assert "这是保留的人工结论。" in text
    assert "自动化测试：total=3 passed=3" in text
    assert lifecycle.REPORT_AUTO_START in text
    assert lifecycle.REPORT_AUTO_END in text


def test_recover_interrupt_retry_limit_stale_rerun_and_oplog_reconciliation(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "rec", title="恢复测试")
    t1 = storage.create_managed_task(repo, "rec", "t1", title="恢复任务")
    storage.write_doc(t1 / "plan.yaml", {
        "schema_version": 1, "kind": "documentation-task-plan", "task_id": "t1",
        "nodes": [
            {"id": "n1", "depends_on": []},
            {"id": "n2", "depends_on": ["n1"]},
            {"id": "n3", "depends_on": ["n2"]},
            {"id": "side", "depends_on": []},
        ],
    })

    # 1. 中断恢复：running 节点重置为 pending，已完成节点保留
    lifecycle.transition_task(repo, "rec", "t1", "running", nodes_update={"n1": "completed", "n2": "running"}, authorized=True)
    lifecycle.transition_task(repo, "rec", "t1", "interrupted", reason="process killed")
    rec1 = lifecycle.recover_task(repo, "rec", "t1", authorized=True)
    assert rec1["recovered"] is True
    assert rec1["mode"] == "interrupt_resume"
    assert rec1["reset_nodes"] == ["n2"]
    st1 = storage.read_doc(t1 / "state.json")
    assert st1["nodes"]["n1"] == "completed"
    assert st1["nodes"]["n2"] == "pending"

    # 2. 失效节点局部重跑，同时清除陈旧的 acceptance/integration 字段
    lifecycle.transition_task(
        repo, "rec", "t1", "stale",
        nodes_update={"n1": "completed", "n2": "stale", "n3": "completed", "side": "completed"},
        acceptance={"verdict": "pass", "gate_ids": ["old"]},
    )
    rec2 = lifecycle.recover_task(repo, "rec", "t1", authorized=True)
    assert rec2["recovered"] is True
    assert rec2["mode"] == "stale_rerun"
    assert rec2["reset_nodes"] == ["n2", "n3"]
    st2 = storage.read_doc(t1 / "state.json")
    assert st2["nodes"]["n1"] == "completed"
    assert st2["nodes"]["side"] == "completed"
    assert "acceptance" not in st2

    # 3. 失败重试上限保护（max_retries=1）
    lifecycle.transition_task(repo, "rec", "t1", "failed", reason="test failure")
    assert lifecycle.recover_task(repo, "rec", "t1", max_retries=1, authorized=True)["recovered"] is True
    lifecycle.transition_task(repo, "rec", "t1", "failed", reason="test failure 2")
    stopped = lifecycle.recover_task(repo, "rec", "t1", max_retries=1, authorized=True)
    assert stopped["recovered"] is False
    assert stopped["mode"] == "retry_limit_reached"

    monkeypatch.setattr(
        "sys.argv",
        ["verilantern", "task", "recover", "rec", "t1", "--repo", str(repo), "--max-retries", "1", "--authorized"],
    )
    assert main() == 3
    assert json.loads(capsys.readouterr().out)["recovered"] is False
