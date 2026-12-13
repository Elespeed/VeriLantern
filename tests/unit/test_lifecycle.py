"""Task 04 lifecycle-automation 单元测试：状态流转、真实门禁验证、祖先刷新、证据报告与恢复。"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from verilantern.cli import main
from verilantern.core import lifecycle, review_protocol, scheduler, storage, verification


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Repo\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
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


def _commit_all(repo, msg="freeze"):
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True)


def _engine_pass_receipt(repo, project_id, task_id, *, test_rel="tests/unit/test_dummy.py", require_clean_source=True):
    """通过真实受控 pytest 引擎（execute_pytest_run + 冻结隔离 worktree）生成 engine_executed 运行回执。"""
    tfile = repo / test_rel
    if not tfile.is_file():
        tfile.parent.mkdir(parents=True, exist_ok=True)
        tfile.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        _commit_all(repo, f"add-{tfile.name}")
    return verification.execute_pytest_run(
        repo,
        project_id,
        task_id,
        targets=[test_rel],
        tier="L2_targeted",
        require_clean_source=require_clean_source,
    )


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
    _commit_all(repo, "freeze candidate inputs")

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

    # 先通过引擎受控执行生成运行回执，再采集测试证据并签署绑定了不可变候选源码快照的独立审核回执
    exec_res = _engine_pass_receipt(repo, "sub", "t1")
    lifecycle.collect_evidence(
        repo, "sub", "t1",
        execution_receipt=exec_res["receipt_path"],
        extra_evidence=["report.md"],
    )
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

    # 满足真实测试+审核回执与不可变 Git 提交绑定后合法 completed，且自动刷新祖先状态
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
    # 每次流转包含 started / committed / derived_refreshed 三阶段日志
    assert len(oplog["entries"]) == 9
    assert oplog["uncommitted"] == []
    assert oplog["pending_derived_refresh"] == []
    assert oplog["consistent"] is True


def test_stage_b_review_requires_history_at_candidate_binding_and_completion(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "stage-b")
    task_dir = storage.create_managed_task(repo, "stage-b", "t1", title="阶段 B 审核")
    storage.write_doc(task_dir / "plan.yaml", {
        "schema_version": 1, "kind": "documentation-task-plan", "task_id": "t1",
        "nodes": [{"id": "review", "depends_on": [], "gate": "独立审核"}],
    })
    _commit_all(repo)
    lifecycle.transition_task(repo, "stage-b", "t1", "running", authorized=True)
    result = _engine_pass_receipt(repo, "stage-b", "t1")
    lifecycle.collect_evidence(repo, "stage-b", "t1", execution_receipt=result["receipt_path"])
    review_protocol.append_review_event(
        repo, "stage-b", "t1", reviewer="审核人", verdict="pass", evidence_refs=["evidence/collected.json"],
    )
    assert lifecycle.verify_candidate_binding(repo, "stage-b", "t1")["valid"]
    history = task_dir / "evidence" / "review-history.jsonl"
    original_history = history.read_bytes()
    history.unlink()

    with pytest.raises(ValueError, match="缺少权威审核日志"):
        lifecycle.verify_candidate_binding(repo, "stage-b", "t1")
    completion = {
        "nodes_update": {"review": "completed"}, "acceptance": {"verdict": "pass", "gate_ids": ["review"]},
        "remaining": [], "evidence": ["evidence/collected.json", "evidence/review.json"],
    }
    with pytest.raises(ValueError, match="缺少权威审核日志"):
        lifecycle.transition_task(repo, "stage-b", "t1", "completed", **completion)
    history.write_bytes(original_history)
    assert lifecycle.transition_task(repo, "stage-b", "t1", "completed", **completion)["status"] == "completed"


def test_runtime_completion_validates_local_review_history(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    project = storage.create_managed_project(repo, "stage-b")
    task_dir = storage.create_managed_task(repo, "stage-b", "t1", title="运行时验收")
    _commit_all(repo)
    review_protocol.append_review_event(repo, "stage-b", "t1", reviewer="审核人", verdict="pass")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = workspace / "prompt.md"
    prompt.write_bytes(lifecycle.doc_bridge._prompt_path(task_dir).read_bytes())
    linked = {"path": "result.json"}
    storage.write_doc(task_dir / "binding.json", {
        "runtime": {"project_id": "stage-b", "task_id": "t1"}, "runtime_result": linked,
    })
    monkeypatch.setattr(storage, "resolve_workspace", lambda path: path)
    monkeypatch.setattr(storage, "task_path", lambda *args: workspace)
    monkeypatch.setattr(lifecycle.doc_bridge, "_verified_result", lambda *args: (linked, {"managed_inputs": {}}))
    monkeypatch.setattr(lifecycle.doc_bridge, "_effective_inputs", lambda *args: {})
    state = {"acceptance": {"verdict": "pass", "gate_ids": ["review"]}, "evidence": ["evidence/review.json"]}

    def verify():
        lifecycle._verify_completion_gates(repo, project, "stage-b", "tasks/t1", state, None, workspace)

    verify()
    review_path = task_dir / "evidence" / "review.json"
    review = storage.read_doc(review_path)
    storage.write_doc(review_path, dict(review, reviewer="被替换的审核人"))
    with pytest.raises(ValueError, match="与权威日志.*不一致"):
        verify()
    storage.write_doc(review_path, review)
    (task_dir / "evidence" / "review-history.jsonl").unlink()
    with pytest.raises(ValueError, match="缺少权威审核日志"):
        verify()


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


def test_a1_evidence_binding_rejects_dirty_worktree_source_drift_forged_and_ancestor_only(tmp_path):
    """A1 回归：脏工作树、源码漂移、伪造版本绑定、仅凭旧祖先集成均须拒绝，仅允许冻结后补充交付记录。"""
    repo = _init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    storage.create_managed_project(repo, "bind", title="版本绑定测试")
    t1 = storage.create_managed_task(repo, "bind", "t1", title="任务一")
    _commit_all(repo, "freeze-c1")
    c1 = _head(repo)

    lifecycle.transition_task(repo, "bind", "t1", "running", authorized=True)
    (t1 / "report.md").write_text("# Report\n", encoding="utf-8")
    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuite tests="1"><testcase name="ok"/></testsuite>\n', encoding="utf-8")

    # 1. 脏源码工作树：collect_evidence 诚实标记 source_clean=False，record_review_receipt 拒绝 approve
    (repo / "src" / "app.py").write_text("VALUE = 2 # dirty\n", encoding="utf-8")
    dirty_col = lifecycle.collect_evidence(repo, "bind", "t1", junit_xml=junit, extra_evidence=["report.md"])
    assert dirty_col["git"]["source_clean"] is False
    assert "src/app.py" in dirty_col["git"]["dirty_source_paths"]
    with pytest.raises(ValueError, match="未提交的非交付源码变更"):
        lifecycle.record_review_receipt(
            repo, "bind", "t1", reviewer="rev", verdict="approve",
            evidence_refs=["report.md", "evidence/collected.json"],
        )
    # 即使强行写入 require_clean_source=False 的审核回执，完成门禁与 verify_candidate_binding 仍必须拒绝
    lifecycle.record_review_receipt(
        repo, "bind", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
        require_clean_source=False,
    )
    with pytest.raises(ValueError, match="脏源码工作树|非受控引擎执行证据"):
        lifecycle.transition_task(
            repo, "bind", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )
    with pytest.raises(ValueError, match="脏源码工作树"):
        lifecycle.verify_candidate_binding(repo, "bind", "t1", allow_legacy=False)

    # 2. 冻结候选源码提交 C2 后，通过引擎受控运行产出针对 C2 的回执，仅补充交付记录（report/evidence/state/status）允许完成验收
    (repo / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "unit" / "test_c2.py").write_text("def test_c2():\n    assert True\n", encoding="utf-8")
    _commit_all(repo, "freeze-c2")
    c2 = _head(repo)
    assert c2 != c1
    exec_c2 = _engine_pass_receipt(repo, "bind", "t1", test_rel="tests/unit/test_c2.py")
    junit_c2 = repo / exec_c2["receipt"]["artifacts"]["junit"]["path"]
    clean_col = lifecycle.collect_evidence(
        repo, "bind", "t1",
        execution_receipt=exec_c2["receipt_path"],
        extra_evidence=["report.md"],
    )
    assert clean_col["git"]["source_clean"] is True
    assert clean_col["git"]["candidate_commit"] == c2
    assert clean_col["tests"]["all_passed"] is True
    assert clean_col["tests"]["evidence_origin"] == verification.EVIDENCE_ORIGIN_ENGINE
    lifecycle.record_review_receipt(
        repo, "bind", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )

    # 3. 审核后工作树源码漂移（修改 src/app.py）-> 拒绝 completed
    (repo / "src" / "app.py").write_text("VALUE = 3 # drifted\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未提交的非交付源码变更"):
        lifecycle.transition_task(
            repo, "bind", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )

    # 4. 审核后新提交 C3 修改 src/app.py -> 不能沿用 C2 审核完成或仅凭 C2 是 C3 祖先认定 C3 已集成
    _commit_all(repo, "unverified-c3")
    c3 = _head(repo)
    with pytest.raises(ValueError, match="非交付记录源码变更"):
        lifecycle.transition_task(
            repo, "bind", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )
    with pytest.raises(ValueError, match="非交付记录源码变更"):
        lifecycle.verify_candidate_binding(repo, "bind", "t1", target_commit=c3)

    # 5. 若跨源码快照原封不动复用 C2 的旧 JUnit 文件（即便刷新 mtime 且连续重试第二次）-> 必须由 snapshot_history 始终判为 stale 并拒绝 approve 与 completed
    import os, time as _time
    future_ts = _time.time() + 60.0
    os.utime(junit_c2, (future_ts, future_ts))
    reused_col = lifecycle.collect_evidence(repo, "bind", "t1", junit_xml=junit_c2, extra_evidence=["report.md"])
    assert reused_col["tests"]["stale_for_candidate_commit"] is True
    assert reused_col["tests"]["all_passed"] is False
    reused_col_retry = lifecycle.collect_evidence(repo, "bind", "t1", junit_xml=junit_c2, extra_evidence=["report.md"])
    assert reused_col_retry["tests"]["stale_for_candidate_commit"] is True
    assert reused_col_retry["tests"]["all_passed"] is False
    with pytest.raises(ValueError, match="早于当前候选提交"):
        lifecycle.record_review_receipt(
            repo, "bind", "t1", reviewer="rev", verdict="approve",
            evidence_refs=["report.md", "evidence/collected.json"],
        )
    with pytest.raises(ValueError, match="all_passed"):
        lifecycle.transition_task(
            repo, "bind", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )

    # 重新对 C3 运行并产出新的受控执行回执后再采集测试与审核，仅提交交付记录产生 C4 -> C4 与 C3 源码快照一致，允许验收与集成
    exec_c3 = _engine_pass_receipt(repo, "bind", "t1", test_rel="tests/unit/test_c2.py")
    lifecycle.collect_evidence(
        repo, "bind", "t1",
        execution_receipt=exec_c3["receipt_path"],
        extra_evidence=["report.md"],
    )
    lifecycle.record_review_receipt(
        repo, "bind", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    _commit_all(repo, "delivery-records-c4")
    c4 = _head(repo)
    bound = lifecycle.verify_candidate_binding(repo, "bind", "t1", target_commit=c4)
    assert bound["valid"] is True
    assert bound["candidate_commit"] == c3
    assert bound["verified_target_commit"] == c4
    assert all(lifecycle.is_allowed_delivery_record_path(p) for p in bound["post_freeze_delivery_paths"])

    # 6. 伪造版本绑定（篡改 collected/review 中的 source_snapshot_sha256 并同步重算哈希）-> 必须被 Git 重算识破
    col_path = t1 / "evidence/collected.json"
    rev_path = t1 / "evidence/review.json"
    orig_col = col_path.read_bytes()
    orig_rev = rev_path.read_bytes()
    forged_col = storage.read_doc(col_path)
    forged_col["git"]["source_snapshot_sha256"] = "a" * 64
    storage.write_doc(col_path, forged_col)
    forged_rev = storage.read_doc(rev_path)
    forged_rev["git"]["source_snapshot_sha256"] = "a" * 64
    forged_rev["evidence_sha256"]["evidence/collected.json"] = lifecycle._sha_file(col_path)
    storage.write_doc(rev_path, forged_rev)
    with pytest.raises(ValueError, match="拒绝伪造或篡改绑定"):
        lifecycle.verify_candidate_binding(repo, "bind", "t1", target_commit=c4)
    col_path.write_bytes(orig_col)
    rev_path.write_bytes(orig_rev)

    # 7. 历史回执兼容性：缺少 candidate_commit/source_snapshot_sha256 的旧回执 allow_legacy=True 只读返回 legacy，allow_legacy=False 拒绝新验收
    legacy_col = storage.read_doc(col_path)
    legacy_col["git"] = {"head_commit": c3, "branch": "master", "clean": False}
    storage.write_doc(col_path, legacy_col)
    legacy_rev = storage.read_doc(rev_path)
    legacy_rev["git"] = {"head_commit": c3, "branch": "master", "clean": False}
    storage.write_doc(rev_path, legacy_rev)
    leg = lifecycle.verify_candidate_binding(repo, "bind", "t1", allow_legacy=True)
    assert leg["legacy"] is True
    assert leg["valid"] is False
    with pytest.raises(ValueError, match="拒绝旧格式回执"):
        lifecycle.verify_candidate_binding(repo, "bind", "t1", allow_legacy=False)

    # 恢复真实回执，使用 C4 完成任务与 merged 集成登记
    col_path.write_bytes(orig_col)
    rev_path.write_bytes(orig_rev)
    done = lifecycle.transition_task(
        repo, "bind", "t1", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
        integration={"status": "merged", "target_ref": _branch(repo), "verified_commit": c4},
        remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        authorized_integration=True,
    )
    assert done["status"] == "completed"


def test_a2_engine_independently_enforces_protected_files(tmp_path):
    """A2 回归：即使不依赖 Agent 上下文，执行引擎完成门禁仍独立阻断对 protected_files 的修改。"""
    repo = _init_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_locked.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    storage.create_managed_project(repo, "prot", title="受保护文件门禁")
    t1 = storage.create_managed_task(repo, "prot", "t1", title="受保护测试")
    tdoc = storage.read_doc(t1 / "task.yaml")
    tdoc["protected_files"] = ["tests/test_locked.py"]
    storage.write_doc(t1 / "task.yaml", tdoc)
    _commit_all(repo, "base")
    base = _head(repo)

    sdoc = storage.read_doc(t1 / "state.json")
    sdoc["base_commit"] = base
    storage.write_doc(t1 / "state.json", sdoc)
    lifecycle.transition_task(repo, "prot", "t1", "running", authorized=True)

    # 修改受保护文件并提交 -> 完成门禁必须独立拦截
    (repo / "tests" / "test_locked.py").write_text("def test_ok(): assert 1 == 1 # tampered\n", encoding="utf-8")
    _commit_all(repo, "tamper protected")
    (t1 / "report.md").write_text("# Report\n", encoding="utf-8")
    exec_prot = _engine_pass_receipt(repo, "prot", "t1", test_rel="tests/test_locked.py")
    lifecycle.collect_evidence(repo, "prot", "t1", execution_receipt=exec_prot["receipt_path"], extra_evidence=["report.md"])
    lifecycle.record_review_receipt(
        repo, "prot", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    with pytest.raises(ValueError, match="受保护文件.*违反执行引擎强制约束"):
        lifecycle.transition_task(
            repo, "prot", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )


def test_a4_lease_fencing_derived_interrupt_oplog_reconciliation_and_crash_recovery(tmp_path, monkeypatch, capsys):
    """A4 回归：租约过期旧 Agent 写入阻断、祖先刷新中断对账、异常退出恢复与幂等防重复重试。"""
    from verilantern.core import scheduler, state_aggregator as agg

    repo = _init_repo(tmp_path)
    root = storage.create_managed_project(repo, "root", title="根项目")
    sub = storage.create_managed_project(repo, "sub", title="子项目", parent_id="root")
    t1 = storage.create_managed_task(repo, "sub", "t1", title="并发恢复任务")
    _commit_all(repo, "init-a4")

    # 1. Agent A 领取短租约并进入 running
    t0 = 1_700_000_000.0
    c_a = scheduler.claim_task(repo, "sub", "t1", owner_id="agent-a", ttl_seconds=10, authorized=True, now=t0)
    assert c_a["claimed"] is True
    token_a = c_a["claim"]["lease_token"]
    epoch_a = c_a["claim"]["lease_epoch"]
    # 模拟真实时间：使用真实时间戳重测，使 transition_task 内默认 now() 校验生效
    scheduler.release_claim(repo, "sub", "t1", owner_id="agent-a", lease_token=token_a)
    c_a_live = scheduler.claim_task(repo, "sub", "t1", owner_id="agent-a", ttl_seconds=60, authorized=True)
    token_a = c_a_live["claim"]["lease_token"]
    epoch_a = c_a_live["claim"]["lease_epoch"]
    assert epoch_a == 2
    lifecycle.transition_task(
        repo, "sub", "t1", "running",
        nodes_update={"step1": "running"},
        actor="agent-a", lease_token=token_a, authorized=True,
    )

    # 2. 模拟租约过期后旧 Agent A 试图继续写入 -> 必须被 fencing 拒绝
    cfile = scheduler._claim_file(repo, "sub", "t1", create=False)
    expired_doc = storage.read_doc(cfile)
    expired_doc["expires_at_epoch"] = 1.0
    storage.write_doc(cfile, expired_doc)
    with pytest.raises(ValueError, match="租约"):
        lifecycle.transition_task(
            repo, "sub", "t1", "blocked",
            reason="stale write", actor="agent-a", lease_token=token_a,
        )
    # 不传 lease_token 的旧 Agent A 同样被过期租约阻断
    with pytest.raises(ValueError, match="租约"):
        lifecycle.transition_task(
            repo, "sub", "t1", "blocked",
            reason="stale write no token", actor="agent-a",
        )

    # 3. 进程异常退出（status=running + 租约已过期 + 无未提交 oplog）-> Agent B 无需 force 即可恢复并获颁递增代次新租约
    rec = lifecycle.recover_task(repo, "sub", "t1", authorized=True, actor="agent-b")
    assert rec["recovered"] is True
    assert rec["mode"] == "interrupt_resume"
    assert rec["reset_nodes"] == ["step1"]
    assert rec["claim"]["owner_id"] == "agent-b"
    assert rec["claim"]["lease_epoch"] == epoch_a + 1
    token_b = rec["claim"]["lease_token"]
    assert storage.read_doc(t1 / "state.json")["nodes"]["step1"] == "pending"

    # 无令牌写入仍被拒绝，必须使用恢复颁发的 token_b
    with pytest.raises(ValueError, match="lease_token"):
        lifecycle.transition_task(repo, "sub", "t1", "failed", reason="no token", actor="agent-b")

    # 4. Task 状态已提交但祖先刷新中断 -> state.json 保留、oplog 标出 pending_derived_refresh、doctor 检出、reconcile_task 补齐
    def fail_refresh(*args, **kwargs):
        raise OSError("simulated crash during ancestor refresh")

    monkeypatch.setattr(agg, "refresh_ancestors", fail_refresh)
    with pytest.raises(OSError, match="simulated crash"):
        lifecycle.transition_task(
            repo, "sub", "t1", "failed",
            reason="boom", actor="agent-b", lease_token=token_b, idempotency_key="fail-once",
        )
    # state.json 已原子提交为 failed，但 root/status.json 仍停留在旧状态 running
    assert storage.read_doc(t1 / "state.json")["status"] == "failed"
    assert storage.read_doc(root / "status.json")["status"] == "running"
    olog = lifecycle.inspect_oplog(repo, "sub", "t1")
    assert olog["consistent"] is False
    assert len(olog["pending_derived_refresh"]) == 1
    assert any(i["code"] == "derived_refresh_incomplete" for i in olog["inconsistencies"])

    # doctor 必须检出 stale_derived_projects 与 oplog_inconsistencies
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setattr("sys.argv", ["verilantern", "doctor", str(repo)])
    assert main() == 3
    doc_out = json.loads(capsys.readouterr().out)
    assert "root" in doc_out["stale_derived_projects"]
    assert doc_out["oplog_inconsistencies"]

    # 恢复 refresh_ancestors 并执行幂等对账（reconcile_only），祖先状态补齐且不重复流转 state.json
    monkeypatch.undo()
    rev_before = storage.read_doc(t1 / "state.json")["revision"]
    rec_only = lifecycle.recover_task(repo, "sub", "t1", reconcile_only=True, actor="ops")
    assert rec_only["recovered"] is True
    assert rec_only["consistent"] is True
    assert storage.read_doc(t1 / "state.json")["revision"] == rev_before
    assert storage.read_doc(root / "status.json")["status"] == "blocked"
    assert storage.read_doc(root / "status.json")["summary"]["execution_counts"] == {"failed": 1}

    # 5. 幂等恢复键：重复调用 recover_task(idempotency_key=...) 不会重复累加 retry_count
    r1 = lifecycle.recover_task(repo, "sub", "t1", authorized=True, actor="agent-b", idempotency_key="retry-k1")
    assert r1["recovered"] is True and r1["retry_count"] == 1
    r2 = lifecycle.recover_task(repo, "sub", "t1", authorized=True, actor="agent-b", idempotency_key="retry-k1")
    assert r2["recovered"] is True
    assert r2.get("idempotent_replay") is True
    assert storage.read_doc(t1 / "state.json")["retry_count"] == 1


def test_a1_a2_a4_hardening_spec_paths_fail_closed_delivery_chain_dir_protected_and_last_op_id(tmp_path, monkeypatch):
    """复核整改回归：spec/README 不被误当交付记录、git 失败 fail-closed、纯交付中间提交一致兼容、目录级 protected_files 自动钉住 base_commit、last_op_id 精确对账。"""
    repo = _init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_guard.py").write_text("def test_g(): assert True\n", encoding="utf-8")
    storage.create_managed_project(repo, "hard", title="加固回归")
    t1 = storage.create_managed_task(repo, "hard", "t1", title="任务")
    tdoc = storage.read_doc(t1 / "task.yaml")
    tdoc["protected_files"] = ["tests"]
    storage.write_doc(t1 / "task.yaml", tdoc)
    _commit_all(repo, "freeze-h1")

    # 1. A1-02：spec/README.md、spec/status.json、spec/evidence/x.yaml 与 src/.vl-fake.lock 均不可被归为允许交付或豁免路径
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/hard/status.json") is True
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/hard/tasks/t1/evidence/review.json") is True
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/hard/tasks/t1/spec/README.md") is False
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/hard/tasks/t1/spec/status.json") is False
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/hard/tasks/t1/spec/evidence/proto.yaml") is False
    assert lifecycle._is_ephemeral_engine_path("src/.vl-fake.lock") is False
    assert lifecycle._is_ephemeral_engine_path(".verilantern/managed/projects/hard/tasks/t1/.vl-task.lock") is True

    # 2. A1-03：git status 失败时必须 fail-closed（source_clean=False）
    orig_git_raw = lifecycle._git_run_raw
    monkeypatch.setattr(
        lifecycle, "_git_run_raw",
        lambda r, *a: (1, "") if a and a[0] == "status" else orig_git_raw(r, *a),
    )
    info_fail = lifecycle._git_info(repo)
    assert info_fail["status_ok"] is False
    assert info_fail["source_clean"] is False
    monkeypatch.undo()

    # 3. A2-03：进入 running 自动钉住 base_commit，修改受保护目录 tests 下的文件并提交后完成门禁必须阻断
    lifecycle.transition_task(repo, "hard", "t1", "running", authorized=True)
    assert storage.read_doc(t1 / "state.json").get("base_commit") == _head(repo)
    (repo / "tests" / "test_guard.py").write_text("def test_g(): assert 1 == 1 # edited\n", encoding="utf-8")
    _commit_all(repo, "edit-protected-dir")
    (t1 / "report.md").write_text("# R\n", encoding="utf-8")
    exec_h1 = _engine_pass_receipt(repo, "hard", "t1", test_rel="tests/test_guard.py")
    lifecycle.collect_evidence(repo, "hard", "t1", execution_receipt=exec_h1["receipt_path"], extra_evidence=["report.md"])
    lifecycle.record_review_receipt(
        repo, "hard", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    with pytest.raises(ValueError, match="受保护文件.*违反执行引擎强制约束"):
        lifecycle.transition_task(
            repo, "hard", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )

    # 恢复受保护文件后，先验证将受保护文件移出目录（rename）仍被 --no-renames 拦截，再验证 A1-06 纯交付提交一致通过
    (repo / "tests" / "test_guard.py").rename(repo / "moved_guard.py")
    _commit_all(repo, "rename-protected-out")
    exec_ren = _engine_pass_receipt(repo, "hard", "t1", test_rel="moved_guard.py")
    lifecycle.collect_evidence(repo, "hard", "t1", execution_receipt=exec_ren["receipt_path"], extra_evidence=["report.md"])
    lifecycle.record_review_receipt(
        repo, "hard", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    with pytest.raises(ValueError, match="受保护文件.*违反执行引擎强制约束"):
        lifecycle.transition_task(
            repo, "hard", "t1", "completed",
            acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
            remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        )

    (repo / "moved_guard.py").unlink()
    (repo / "tests" / "test_guard.py").write_text("def test_g(): assert True\n", encoding="utf-8")
    _commit_all(repo, "restore-protected")
    exec_clean = _engine_pass_receipt(repo, "hard", "t1", test_rel="tests/test_guard.py")
    lifecycle.collect_evidence(repo, "hard", "t1", execution_receipt=exec_clean["receipt_path"], extra_evidence=["report.md"])
    _commit_all(repo, "delivery-only-after-collect")
    lifecycle.record_review_receipt(
        repo, "hard", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    bound = lifecycle.verify_candidate_binding(repo, "hard", "t1")
    assert bound["valid"] is True

    # 4. A4-05：崩溃未提交操作 A 不得被误归功于随后同修订提交的操作 B
    log_path = lifecycle._oplog_path(repo, "hard", "t1", create=True)
    cur_rev = storage.read_doc(t1 / "state.json")["revision"]
    lifecycle._append_oplog(log_path, {
        "op_id": "crashed-op-a",
        "timestamp": lifecycle._now_iso(),
        "phase": "started",
        "action": "transition_task",
        "actor": "ghost",
        "after_revision": cur_rev,
        "after_status": "running",
    })
    olog = lifecycle.inspect_oplog(repo, "hard", "t1")
    assert any(op["op_id"] == "crashed-op-a" for op in olog["uncommitted"])
    assert not any(op["op_id"] == "crashed-op-a" for op in olog["reconciled"])


def test_f003_distinguishes_engine_executed_from_imported_and_blocks_drift_fail_all_skip(tmp_path):
    """F003 回归：外部导入与通用命令不可冒充引擎执行；隔离快照、覆盖汇总、执行期间漂移、失败、全跳过与篡改产物均被阻断。"""
    repo = _init_repo(tmp_path)
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "test_mod.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_mod_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_other.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_fail.py").write_text("def test_boom():\n    assert False\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_skip.py").write_text(
        "import pytest\n@pytest.mark.skip(reason='missing env')\ndef test_s():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "unit" / "test_mutate.py").write_text(
        "from pathlib import Path\ndef test_m():\n    Path('src/mod.py').write_text('VAL = 999\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    storage.create_managed_project(repo, "ver", title="执行证据链测试")
    t1 = storage.create_managed_task(repo, "ver", "t1", title="任务一")
    tdoc = storage.read_doc(t1 / "task.yaml")
    tdoc["implementation_files"] = ["src/mod.py"]
    tdoc["test_files"] = ["tests/unit/test_mod.py", "tests/unit/test_mod_b.py"]
    storage.write_doc(t1 / "task.yaml", tdoc)
    _commit_all(repo, "freeze-f003")

    lifecycle.transition_task(repo, "ver", "t1", "running", authorized=True)
    (t1 / "report.md").write_text("# Report\n", encoding="utf-8")

    # 1. 首次导入旧/外部 JUnit（即使 mtime 更新且哈希首次出现）：保留报告但标记为 imported_unverified，拒绝 approve 与 completed
    ext_junit = tmp_path / "external_old.xml"
    ext_junit.write_text(
        '<testsuite tests="2"><testcase classname="tests.unit.test_mod" name="a"/><testcase classname="tests.unit.test_mod_b" name="b"/></testsuite>\n',
        encoding="utf-8",
    )
    imported = lifecycle.collect_evidence(repo, "ver", "t1", junit_xml=ext_junit, extra_evidence=["report.md"])
    assert imported["tests"]["evidence_origin"] == verification.EVIDENCE_ORIGIN_IMPORTED
    assert imported["tests"]["verified_execution"] is False
    assert imported["tests"]["trust_boundary"] == verification.TRUST_BOUNDARY_EXTERNAL_IMPORT
    assert imported["scoped_source_sha256"]["src/mod.py"]

    with pytest.raises(ValueError, match="未提供有效受控执行回执"):
        lifecycle.collect_evidence(
            repo, "ver", "t1", junit_xml=ext_junit, evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
        )
    with pytest.raises(ValueError, match="外部导入或未受控命令报告不可冒充"):
        lifecycle.record_review_receipt(
            repo, "ver", "t1", reviewer="rev", verdict="approve",
            evidence_refs=["report.md", "evidence/collected.json"],
        )

    # 2. 通用命令 execute_test_run 标记为 custom_command_unverified，不得冒充 engine_executed
    custom_run = verification.execute_test_run(
        repo, "ver", "t1",
        argv=[sys.executable, "-c", "print('fake pass')"],
        tier="custom",
    )
    assert custom_run["receipt"]["evidence_origin"] == verification.EVIDENCE_ORIGIN_CUSTOM
    with pytest.raises(ValueError, match="拒绝作为引擎受控执行证据"):
        verification.verify_execution_receipt(repo, custom_run["receipt_path"])

    # 3. 隔离快照执行期间修改源码 -> isolated_worktree_mutated 检出漂移并判失败
    drift_run = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_mutate.py"], tier="L2_targeted", require_clean_source=True,
    )
    assert drift_run["receipt"]["isolated_snapshot"] is True
    assert drift_run["receipt"]["source_drifted_during_run"] is True
    assert drift_run["receipt"]["all_passed"] is False
    with pytest.raises(ValueError, match="执行期间发生源码漂移"):
        verification.verify_execution_receipt(repo, drift_run["receipt_path"])

    # 4. 真实失败（exit_code != 0）与全部跳过（passed == 0, skipped > 0）均不可通过
    fail_run = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_fail.py"], tier="L2_targeted", require_clean_source=True,
    )
    assert fail_run["receipt"]["exit_code"] != 0
    assert fail_run["receipt"]["all_passed"] is False
    with pytest.raises(ValueError, match="未通过验收条件"):
        verification.verify_execution_receipt(repo, fail_run["receipt_path"])

    skip_run = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_skip.py"], tier="L2_targeted", require_clean_source=True,
    )
    assert skip_run["receipt"]["tests"]["passed"] == 0
    assert skip_run["receipt"]["tests"]["skipped"] == 1
    assert skip_run["receipt"]["all_passed"] is False
    with pytest.raises(ValueError, match="未通过验收条件"):
        verification.verify_execution_receipt(repo, skip_run["receipt_path"])

    # 5. 无关测试文件的成功回执不能通过任务覆盖门禁（即使不显式传 coverage_from_task_scope）
    other_run = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_other.py"], tier="L2_targeted", require_clean_source=True,
    )
    assert other_run["receipt"]["all_passed"] is True
    with pytest.raises(ValueError, match="未满足任务测试覆盖映射"):
        lifecycle.collect_evidence(
            repo, "ver", "t1",
            execution_receipt=other_run["receipt_path"],
            extra_evidence=["report.md"],
            require_clean_source=True,
        )

    # 6. 复用已存在的输出文件路径被拒绝，防止误采旧报告
    with pytest.raises(ValueError, match="禁止复用旧文件路径"):
        verification.execute_pytest_run(
            repo, "ver", "t1",
            targets=["tests/unit/test_mod.py"],
            junit_xml=other_run["receipt"]["artifacts"]["junit"]["path"],
            require_clean_source=True,
        )

    # 7. 多份真实受控回执汇总覆盖 task.yaml 声明的 2 个 test_files -> 审批、绑定与完成均通过；篡改产物立即识破
    run_a = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_mod.py"], tier="L2_targeted", require_clean_source=True,
    )
    run_b = verification.execute_pytest_run(
        repo, "ver", "t1", targets=["tests/unit/test_mod_b.py"], tier="L2_targeted", require_clean_source=True,
    )
    col_ok = lifecycle.collect_evidence(
        repo, "ver", "t1",
        execution_receipt=[run_a["receipt_path"], run_b["receipt_path"]],
        extra_evidence=["report.md"],
        require_clean_source=True,
    )
    assert col_ok["tests"]["evidence_origin"] == verification.EVIDENCE_ORIGIN_ENGINE
    assert col_ok["tests"]["coverage"]["all_covered"] is True

    # 篡改原始 log 产物 -> record_review_receipt 同样在审批前统一拦下（R3-05）
    log_abs = repo / run_a["receipt"]["artifacts"]["log"]["path"]
    orig_log = log_abs.read_bytes()
    log_abs.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="原始产物哈希被篡改或变化"):
        lifecycle.record_review_receipt(
            repo, "ver", "t1", reviewer="rev", verdict="approve",
            evidence_refs=["report.md", "evidence/collected.json"],
        )
    log_abs.write_bytes(orig_log)

    lifecycle.record_review_receipt(
        repo, "ver", "t1", reviewer="rev", verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    done = lifecycle.transition_task(
        repo, "ver", "t1", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
        remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
    )
    assert done["status"] == "completed"

    # 8. R3-04 / F5：已跟踪的 .vl-atomic-* 文件（含 evidence 目录下）绝不豁免脏树检查
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/ver/tasks/t1/evidence/.vl-atomic-12345678") is False
    assert lifecycle.is_allowed_delivery_record_path(".verilantern/managed/projects/ver/tasks/t1/evidence/.vl-task.lock") is False
    tracked_tmp = repo / ".verilantern/managed/projects/ver/.vl-atomic-12345678"
    tracked_tmp.write_text("v1\n", encoding="utf-8")
    _commit_all(repo, "track-atomic-name")
    tracked_tmp.write_text("v2-dirty\n", encoding="utf-8")
    info_dirty = lifecycle._git_info(repo)
    assert info_dirty["source_clean"] is False
    assert ".verilantern/managed/projects/ver/.vl-atomic-12345678" in info_dirty["dirty_source_paths"]
    tracked_tmp.write_text("v1\n", encoding="utf-8")

    # 9. F1 / F3 / F4 / F10 加固验证：缺失本地账本、关闭快照隔离、伪标 L3_full、缺失/非字符串 test_files 均阻断
    ledger_a = repo / ".verilantern/local/verification-runs" / f"{run_a['receipt']['run_id']}.json"
    orig_ledger = ledger_a.read_bytes()
    ledger_a.unlink()
    with pytest.raises(ValueError, match="缺少本地引擎运行账本记录"):
        verification.verify_execution_receipt(repo, run_a["receipt_path"])
    ledger_a.write_bytes(orig_ledger)

    with pytest.raises(ValueError, match="禁止关闭冻结快照隔离执行"):
        verification.execute_pytest_run(
            repo, "ver", "t1", targets=["tests/unit/test_mod.py"], require_clean_source=True, isolate_snapshot=False,
        )
    with pytest.raises(ValueError, match="L3_full 全量回归必须以完整"):
        verification.execute_pytest_run(
            repo, "ver", "t1", targets=["tests/unit/test_mod.py"], tier="L3_full", require_clean_source=True,
        )
    bad_tdoc = storage.read_doc(t1 / "task.yaml")
    bad_tdoc["test_files"] = ["tests/unit/test_nonexistent.py", 123]
    storage.write_doc(t1 / "task.yaml", bad_tdoc)
    with pytest.raises(ValueError, match="源码作用域包含不存在或非法路径"):
        scheduler.resolve_task_scope(repo, "ver", "t1", strict=True)




