"""Task 06 automation-acceptance 系统级验收测试：覆盖全部 14 项系统场景与双领域兼容。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from verilantern.agents import budget, router
from verilantern.cli import main
from verilantern.core import context_builder as cb
from verilantern.core import doc_bridge, lifecycle, scheduler, state_aggregator as agg, storage, verification


REPO_ROOT = Path(__file__).resolve().parents[2]


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "VeriLantern Acceptance"],
        ["config", "user.email", "acceptance@verilantern.invalid"],
    ):
        subprocess.run(["git", "-C", str(path), *argv], check=True)
    return path


def _commit_all(repo: Path, msg: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True)


def _pass_evidence(repo: Path, project_id: str, task_id: str, tmp_path: Path, reviewer: str = "rev") -> list[str]:
    del tmp_path
    pdir = storage.managed_project_dir(repo, project_id)
    tdir = pdir / "tasks" / task_id
    (tdir / "report.md").write_text(f"# {task_id}\n", encoding="utf-8")
    test_rel = f"tests/unit/test_acc_{project_id}_{task_id}.py"
    tfile = repo / test_rel
    if not tfile.is_file():
        tfile.parent.mkdir(parents=True, exist_ok=True)
        tfile.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        _commit_all(repo, f"add-{tfile.name}")
    exec_res = verification.execute_pytest_run(
        repo, project_id, task_id,
        targets=[test_rel],
        tier="L2_targeted",
        require_clean_source=True,
    )
    lifecycle.collect_evidence(
        repo, project_id, task_id,
        execution_receipt=exec_res["receipt_path"],
        extra_evidence=["report.md"],
        require_clean_source=True,
    )
    lifecycle.record_review_receipt(
        repo, project_id, task_id, reviewer=reviewer, verdict="approve",
        evidence_refs=["report.md", "evidence/collected.json"],
    )
    return ["report.md", "evidence/collected.json", "evidence/review.json"]


def test_acceptance_01_02_03_multilevel_idempotent_git_diff_and_rebuild(tmp_path):
    """场景 1-3：多层祖先自动更新、重复运行零 Git Diff、删除所有派生文件后可完全重建。"""
    repo = _init_git_repo(tmp_path / "repo")
    root = storage.create_managed_project(repo, "corp", title="总工程")
    mid = storage.create_managed_project(repo, "subsys", title="子系统", parent_id="corp")
    leaf = storage.create_managed_project(repo, "module", title="子模块", parent_id="subsys")
    t1 = storage.create_managed_task(repo, "module", "t1", title="实现与验收")
    (leaf / "README.md").write_text(
        f"# Module\n\n人工说明。\n\n{agg.AUTO_START}\n{agg.AUTO_END}\n\n尾注。\n",
        encoding="utf-8",
    )
    _commit_all(repo, "freeze-module-inputs")
    ev = _pass_evidence(repo, "module", "t1", tmp_path, reviewer="reviewer-1")
    lifecycle.transition_task(repo, "module", "t1", "running", authorized=True)
    lifecycle.transition_task(
        repo, "module", "t1", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
        remaining=[], evidence=ev,
    )
    assert storage.read_doc(root / "status.json")["status"] == "completed"
    assert storage.read_doc(mid / "status.json")["status"] == "completed"
    assert storage.read_doc(leaf / "status.json")["status"] == "completed"

    _commit_all(repo, "baseline-derived")
    # 重复执行全仓聚合刷新不得产生任何 Git Diff
    res = agg.aggregate_repository(repo, write=True, update_readme=True)
    assert res["written"] == []
    diff = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True)
    assert diff.stdout.strip() == ""

    # 删除全部派生 status.json 后重建，Git Diff 仍为空（字节级一致）
    for p in (root, mid, leaf):
        (p / "status.json").unlink()
    rebuilt = agg.aggregate_repository(repo, write=True, rebuild=True, update_readme=True)
    assert rebuilt["healthy"] is True
    diff2 = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True)
    assert diff2.stdout.strip() == ""


def test_acceptance_04_historical_pending_acceptance_never_upgraded(tmp_path):
    """场景 4：在真实仓库托管记录副本上全量重建，历史 6 项 pending_acceptance 状态零改动且不升级。"""
    repo = _init_git_repo(tmp_path / "repo-copy")
    shutil.copytree(REPO_ROOT / ".verilantern", repo / ".verilantern")
    historical_pending = [
        "projects/verilantern/projects/v1/tasks/p4/state.json",
        "projects/verilantern/projects/v1/tasks/p5/state.json",
        "projects/verilantern/projects/v1/tasks/p6/state.json",
        "projects/verilantern/projects/v1/tasks/p7/state.json",
        "projects/verilantern/projects/v1/tasks/self-hosting-refactor/state.json",
        "projects/verilantern/projects/self-hosting/tasks/incremental-sync/state.json",
    ]
    managed = repo / ".verilantern" / "managed"
    before_hashes = {rel: hashlib.sha256((managed / rel).read_bytes()).hexdigest() for rel in historical_pending}

    rebuilt = agg.aggregate_repository(repo, write=True, rebuild=True, update_readme=True)
    assert rebuilt["healthy"] is True

    for rel, digest in before_hashes.items():
        path = managed / rel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert storage.read_doc(path)["status"] == "pending_acceptance"

    v1_status = storage.read_doc(managed / "projects/verilantern/projects/v1/status.json")
    assert v1_status["status"] == "pending_acceptance"
    assert v1_status["summary"]["execution_counts"]["pending_acceptance"] == 5
    assert v1_status["summary"]["acceptance_counts"]["pending"] == 5
    assert "milestone_states" in v1_status and len(v1_status["milestone_states"]) == 8
    assert v1_status["maintenance_states"] == ["tasks/self-hosting-refactor/state.json"]


def test_acceptance_05_06_07_08_corruption_concurrency_cycles_and_upstream_invalidation(tmp_path, monkeypatch, capsys):
    """场景 5-8：损坏状态显式提示、多 Agent 并发安全、环/非法引用识别、上游变更导致下游失效。"""
    repo = _init_git_repo(tmp_path / "repo")
    root = storage.create_managed_project(repo, "sys", title="系统测试")
    p_conc = storage.create_managed_project(repo, "conc", title="并发", parent_id="sys")
    p_dag = storage.create_managed_project(repo, "dag", title="依赖", parent_id="sys")

    # 并发更新 8 个任务并刷新祖先（先在冻结提交内准备好共享受控测试文件，避免并发写源树）
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    (repo / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "unit" / "test_conc_shared.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    for i in range(8):
        tdir = storage.create_managed_task(repo, "conc", f"w{i}", title=f"W{i}")
        (tdir / "report.md").write_text(f"# W{i}\n", encoding="utf-8")

    tu = storage.create_managed_task(repo, "dag", "up", title="上游", prompt="v1")
    td = storage.create_managed_task(repo, "dag", "down", title="下游", depends_on=["up"])
    _commit_all(repo, "freeze-conc-and-dag-inputs")

    shared_conc_exec = verification.execute_pytest_run(
        repo, "conc", "w0", targets=["tests/unit/test_conc_shared.py"], tier="L2_targeted", require_clean_source=True,
    )

    def finish_worker(idx):
        tid = f"w{idx}"
        lifecycle.collect_evidence(
            repo, "conc", tid, execution_receipt=shared_conc_exec["receipt_path"], extra_evidence=["report.md"],
            require_clean_source=True,
        )
        lifecycle.record_review_receipt(
            repo, "conc", tid, reviewer="reviewer-conc", verdict="approve",
            evidence_refs=["report.md", "evidence/collected.json"],
        )
        ev = ["report.md", "evidence/collected.json", "evidence/review.json"]
        lifecycle.transition_task(repo, "conc", tid, "running", authorized=True, refresh_derived=False)
        lifecycle.transition_task(
            repo, "conc", tid, "completed",
            acceptance={"verdict": "pass", "gate_ids": ["auto"]},
            remaining=[], evidence=ev,
            refresh_derived=True, update_readme=False,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(finish_worker, range(8)))

    assert storage.read_doc(p_conc / "status.json")["summary"]["execution_counts"] == {"completed": 8}
    assert storage.read_doc(root / "status.json")["summary"]["children"]["conc"]["status"] == "completed"

    # 上游变更 -> 下游证据失效
    ev_up = _pass_evidence(repo, "dag", "up", tmp_path)
    lifecycle.transition_task(repo, "dag", "up", "running", authorized=True, refresh_derived=False)
    lifecycle.transition_task(
        repo, "dag", "up", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["g"]}, remaining=[], evidence=ev_up,
    )
    ev_down = _pass_evidence(repo, "dag", "down", tmp_path)
    lifecycle.transition_task(repo, "dag", "down", "running", authorized=True, refresh_derived=False)
    lifecycle.transition_task(
        repo, "dag", "down", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["g"]}, remaining=[], evidence=ev_down,
    )
    assert scheduler.schedule_project(repo, "dag")["stale_downstream"] == {}
    (tu / "prompt.md").write_text("v2 changed interface\n", encoding="utf-8")
    assert "down" in scheduler.schedule_project(repo, "dag")["stale_downstream"]

    # 环检测与损坏状态显式报错
    storage.create_managed_task(repo, "dag", "cyc1", title="C1", depends_on=["cyc2"])
    storage.create_managed_task(repo, "dag", "cyc2", title="C2", depends_on=["cyc1"])
    cyc_sched = scheduler.schedule_project(repo, "dag")
    assert cyc_sched["valid"] is False
    assert any(e["code"] == "dependency_cycle" for e in cyc_sched["errors"])

    (td / "state.json").write_text("CORRUPTED{", encoding="utf-8")
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setattr("sys.argv", ["verilantern", "doctor", str(repo)])
    assert main() == 3
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is False
    assert any(i["code"] == "corrupted_task_state" for i in doc_out["integrity_issues"])


def test_acceptance_09_10_11_context_recovery_invalidation_and_budget_stop_resume(tmp_path):
    """场景 9-11：上下文包恢复工作、上下文过期重建、预算耗尽安全停止与恢复。"""
    repo = _init_git_repo(tmp_path / "repo")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    _commit_all(repo, "init")

    storage.create_managed_project(repo, "ops", title="运维恢复")
    tu = storage.create_managed_task(repo, "ops", "up", title="上游", prompt="API v1")
    td = storage.create_managed_task(repo, "ops", "down", title="下游", prompt="实现调用", depends_on=["up"])
    _commit_all(repo, "freeze-ops-inputs")
    ev_ops = _pass_evidence(repo, "ops", "up", tmp_path)
    lifecycle.transition_task(repo, "ops", "up", "running", authorized=True, refresh_derived=False)
    lifecycle.transition_task(
        repo, "ops", "up", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["g"]}, remaining=[], evidence=ev_ops,
    )
    lifecycle.transition_task(repo, "ops", "down", "running", nodes_update={"impl": "running"}, authorized=True)
    lifecycle.transition_task(repo, "ops", "down", "interrupted", reason="network drop", remaining=["继续完成 impl"])

    # 场景 9：新 Agent 仅通过上下文包即可获取恢复所需的全部结构化事实
    cb.save_semantic_summary(repo, "ops", "down", summary_id="s1", source="up/prompt.md", summary="v1 摘要")
    ctx1 = cb.build_context(repo, "ops", "down")
    compact = cb.render_compact_text(ctx1)
    assert "network drop" in compact
    assert "继续完成 impl" in compact
    assert len(ctx1["semantic_summaries"]) == 1

    # 场景 10：上游变更 -> 上下文缓存过期并自动重建，旧语义摘要被淘汰
    (tu / "prompt.md").write_text("API v2 breaking change\n", encoding="utf-8")
    ctx2 = cb.build_context(repo, "ops", "down")
    assert ctx2["cache_hit"] is False
    assert ctx2["cache_key"] != ctx1["cache_key"]
    assert ctx2["semantic_summaries"] == []
    assert ctx2["invalidated_summaries"]

    # 场景 11：预算耗尽后安全停止与恢复
    budget.set_budget_limits(repo, "ops", task_id="down", task_limits={"max_agent_calls": 1})
    rec = budget.record_usage(repo, "ops", "down", role="design", backend="generic_cli", model="m1", elapsed_seconds=0.5)
    assert rec["budget_exhausted"] is True
    bstat = budget.check_budget(repo, "ops", "down")
    assert bstat["allowed"] is False

    # 预算耗尽期间，recover_task 与调度器均受预算门禁拦截
    rec_blocked = lifecycle.recover_task(repo, "ops", "down", authorized=True)
    assert rec_blocked["recovered"] is False
    assert rec_blocked["mode"] == "budget_blocked"
    sched_blocked = scheduler.schedule_project(repo, "ops", authorized=True, budget_status=bstat)
    assert sched_blocked["executable_now"] == []

    # 扩容预算后解除安全停止，恢复任务成功
    resumed = budget.resume_after_budget_increase(repo, "ops", "down", new_task_limits={"max_agent_calls": 5})
    assert resumed["resumed"] is True
    assert budget.check_budget(repo, "ops", "down")["allowed"] is True
    assert lifecycle.recover_task(repo, "ops", "down", authorized=True)["recovered"] is True


def test_acceptance_12_14_python_and_digital_ic_domain_compatibility(tmp_path):
    """场景 12 & 14：数字 IC 与 Python 双领域兼容性及既有运行时/绑定机制无回归。"""
    repo = _init_git_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text("from src.calc import add\ndef test_add(): assert add(1, 2) == 3\n", encoding="utf-8")
    (repo / "rtl").mkdir()
    (repo / "rtl" / "cnt.sv").write_text("module cnt(input logic clk); endmodule\n", encoding="utf-8")
    _commit_all(repo, "init dual domain")

    ws = storage.init_workspace(tmp_path / "ws")
    storage.create_project(ws, "py-proj", repo, "python", ["src/calc.py", "tests/test_calc.py"])
    storage.create_task(ws, "py-proj", "py-task")
    (ws / "config/python/py-proj").mkdir(parents=True)
    storage.write_doc(ws / "config/python/py-proj/py-task.json", {
        "schema_version": 1, "tests": ["tests/test_calc.py"], "implementation": "src/calc.py", "timeout": 30,
    })

    storage.create_project(ws, "ic-proj", repo, "digital_ic", ["rtl/cnt.sv"])
    storage.create_task(ws, "ic-proj", "ic-task")

    storage.create_managed_project(repo, "dual", title="双领域兼容")
    storage.create_managed_task(repo, "dual", "py-m", title="Python 任务", prompt="检查 add")
    storage.create_managed_task(repo, "dual", "ic-m", title="IC 任务", prompt="检查 cnt.sv")
    doc_bridge.bind_task(repo, "dual", "py-m", ws, "py-proj", "py-task")
    doc_bridge.bind_task(repo, "dual", "ic-m", ws, "ic-proj", "ic-task")

    # Python 上下文自动识别设计文件与受保护测试
    py_ctx = cb.build_context(repo, "dual", "py-m", workspace=ws)
    assert "src/calc.py" in py_ctx["files"]["design_files"]
    assert "tests/test_calc.py" in py_ctx["files"]["protected_files"]

    # Digital IC 上下文与聚合、调度均正常运行
    ic_ctx = cb.build_context(repo, "dual", "ic-m", workspace=ws)
    assert ic_ctx["task"]["id"] == "ic-m"
    agg_res = agg.aggregate_project(repo, "dual", workspace=ws, write=True)
    assert agg_res["healthy"] is True
    assert agg_res["summary"]["total_tasks"] == 2
    sched_res = scheduler.schedule_project(repo, "dual", workspace=ws, authorized=True)
    assert sched_res["ready"] == ["ic-m", "py-m"]
    assert router.resolve_profile(None, "verification")["reasoning"] == "high"


def test_acceptance_f002_real_workflow_automation_scope_invalidation_isolated(tmp_path):
    """F002 验收：在真实项目隔离副本上验证 6 个 Task 源码作用域映射精准触发失效与下游阻断，无关修改不误伤。"""
    repo = _init_git_repo(tmp_path / "real-copy")
    for rel_dir in (".verilantern/managed", "src/verilantern", "tests", "skills", "docs"):
        src_d = REPO_ROOT / rel_dir
        if src_d.is_dir():
            shutil.copytree(
                src_d,
                repo / rel_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".vl-*.lock"),
            )
    shutil.copyfile(REPO_ROOT / ".verilantern/managed.yaml", repo / ".verilantern/managed.yaml")
    shutil.copyfile(REPO_ROOT / "README.md", repo / "README.md")
    _commit_all(repo, "freeze-real-copy")

    expected_tasks = (
        "state-aggregation",
        "dependency-scheduler",
        "context-builder",
        "lifecycle-automation",
        "agent-budget",
        "automation-acceptance",
    )
    # 1. 所有 6 个任务均具备非空且无缺失路径的作用域映射与预留给阶段 B capability-registry 的 capability_id
    for tid in expected_tasks:
        scope = scheduler.resolve_task_scope(repo, "workflow-automation", tid, strict=True)
        assert scope["all_paths"], f"{tid} 源码作用域为空"
        assert scope["missing_paths"] == []
        assert scope["invalid_paths"] == []
        assert scope["categories"]["test_files"], f"{tid} 缺少 test_files"
        assert scope["capability_id"] == f"workflow-automation/{tid}"

    # 2. 沿拓扑波次用真实受控 pytest（按各任务实际 test_files 精选快速用例）在隔离副本上完成 6 项验收
    real_smoke_targets = [
        "tests/unit/test_state_aggregator.py::test_recursive_aggregation_idempotent_and_rebuildable",
        "tests/unit/test_managed_storage.py::test_managed_task_creation_is_separate_from_runtime",
        "tests/unit/test_activation_cli.py::test_unified_lifecycle_commands_parse",
        "tests/unit/test_scheduler.py::test_task_and_node_dag_detects_cycles_missing_and_illegal_refs",
        "tests/unit/test_context_builder.py::test_context_builder_on_demand_redaction_and_formats",
        "tests/unit/test_lifecycle.py::test_recover_interrupt_retry_limit_stale_rerun_and_oplog_reconciliation",
        "tests/unit/test_agent_budget.py::test_budget_no_hardcoded_models_or_prices_and_unknown_usage_semantics",
        "tests/integration/test_workflow_automation_acceptance.py::test_acceptance_f004_tiered_verification_profiles_and_self_hosting_audit",
        "tests/unit/test_handoff.py::test_handoff_fetch_fail_closed_and_refuses_cross_origin_redirect",
    ]
    exec_all = verification.execute_pytest_run(
        repo, "workflow-automation", "automation-acceptance",
        targets=real_smoke_targets,
        tier="L2_targeted",
        require_clean_source=True,
    )
    assert exec_all["receipt"]["all_passed"] is True
    assert exec_all["receipt"]["isolated_snapshot"] is True
    for tid in expected_tasks:
        pdir = storage.managed_project_dir(repo, "workflow-automation")
        tdir = pdir / "tasks" / tid
        plan_doc = storage.read_doc(tdir / "plan.yaml")
        all_nodes = {n["id"]: "completed" for n in plan_doc.get("nodes", [])}
        gate_ids = [n["id"] for n in plan_doc.get("nodes", []) if n.get("gate")]
        lifecycle.transition_task(repo, "workflow-automation", tid, "stale", refresh_derived=False)
        lifecycle.recover_task(repo, "workflow-automation", tid, authorized=True, refresh_derived=False)
        col = lifecycle.collect_evidence(
            repo, "workflow-automation", tid,
            execution_receipt=exec_all["receipt_path"],
            extra_evidence=["report.md"],
            require_clean_source=True,
        )
        assert col["scoped_source_sha256"], f"{tid} collected.json scoped_source_sha256 为空"
        assert col["tests"]["coverage"]["all_covered"] is True
        lifecycle.record_review_receipt(
            repo, "workflow-automation", tid,
            reviewer="isolated-reviewer", verdict="approve",
            evidence_refs=["evidence/collected.json"],
        )
        lifecycle.transition_task(
            repo, "workflow-automation", tid, "completed",
            nodes_update=all_nodes,
            acceptance={"verdict": "pass", "gate_ids": gate_ids},
            remaining=[],
            evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
            refresh_derived=False,
        )

    baseline_sched = scheduler.schedule_project(repo, "workflow-automation")
    assert set(baseline_sched["completed"]) == set(expected_tasks)
    assert baseline_sched["stale_downstream"] == {}
    assert baseline_sched["source_drifted"] == {}

    # 3. 修改无关文件（README.md 与 src/verilantern/wave.py）-> 零漂移、零失效
    readme = repo / "README.md"
    orig_readme = readme.read_text(encoding="utf-8")
    readme.write_text(orig_readme + "\n<!-- unrelated -->\n", encoding="utf-8")
    wave_py = repo / "src/verilantern/wave.py"
    orig_wave = wave_py.read_text(encoding="utf-8")
    wave_py.write_text(orig_wave + "\n# unrelated edit\n", encoding="utf-8")
    sched_unrelated = scheduler.schedule_project(repo, "workflow-automation")
    assert sched_unrelated["source_drifted"] == {}
    assert sched_unrelated["stale_downstream"] == {}
    assert set(sched_unrelated["completed"]) == set(expected_tasks)
    readme.write_text(orig_readme, encoding="utf-8")
    wave_py.write_text(orig_wave, encoding="utf-8")

    # 4. 修改 agent-budget 实现源码 -> 仅 agent-budget 与下游 automation-acceptance 失效，其余 4 项保持有效
    budget_py = repo / "src/verilantern/agents/budget.py"
    orig_budget = budget_py.read_text(encoding="utf-8")
    budget_py.write_text(orig_budget + "\n# simulated change\n", encoding="utf-8")
    sched_budget = scheduler.schedule_project(repo, "workflow-automation")
    assert "agent-budget" in sched_budget["source_drifted"]
    assert "agent-budget" in sched_budget["stale_downstream"]
    assert "automation-acceptance" in sched_budget["stale_downstream"]
    for unaffected in ("state-aggregation", "dependency-scheduler", "context-builder", "lifecycle-automation"):
        assert unaffected in sched_budget["completed"]
    budget_py.write_text(orig_budget, encoding="utf-8")

    # 5. 修改 dependency-scheduler 实现源码 -> dependency-scheduler 及其全部下游阻断，state-aggregation 仍有效
    sched_py = repo / "src/verilantern/core/scheduler.py"
    orig_sched = sched_py.read_text(encoding="utf-8")
    sched_py.write_text(orig_sched + "\n# simulated scheduler change\n", encoding="utf-8")
    sched_dep = scheduler.schedule_project(repo, "workflow-automation")
    assert "dependency-scheduler" in sched_dep["source_drifted"]
    for affected in ("dependency-scheduler", "context-builder", "lifecycle-automation", "agent-budget", "automation-acceptance"):
        assert affected in sched_dep["stale_downstream"]
        assert affected in sched_dep["blocked"]
    assert "state-aggregation" in sched_dep["completed"]
    sched_py.write_text(orig_sched, encoding="utf-8")


def test_acceptance_f004_tiered_verification_profiles_and_self_hosting_audit():
    """F004 验收：分层回归目标解析覆盖核心既有功能且复用现有 pytest 套件。"""
    tier_l1, l1_targets = verification.resolve_tier_targets(REPO_ROOT, "workflow-automation", tier="l1")
    assert tier_l1 == "L1_smoke"
    assert any("test_git_manager.py" in t for t in l1_targets)
    assert any("test_resources.py" in t for t in l1_targets)
    assert any("test_managed_storage.py" in t for t in l1_targets)
    assert any("test_state_aggregator.py" in t for t in l1_targets)
    assert any("test_scheduler.py" in t for t in l1_targets)
    assert any("test_context_builder.py" in t for t in l1_targets)
    assert any("test_lifecycle.py" in t for t in l1_targets)
    assert any("test_agent_budget.py" in t for t in l1_targets)
    assert any("test_run.py" in t for t in l1_targets)
    assert any("test_debug_loop.py" in t for t in l1_targets)

    tier_l2, l2_targets = verification.resolve_tier_targets(
        REPO_ROOT, "workflow-automation", tier="l2", task_id="dependency-scheduler",
    )
    assert tier_l2 == "L2_targeted"
    assert l2_targets == ["tests/unit/test_scheduler.py"]

    tier_l3, l3_targets = verification.resolve_tier_targets(REPO_ROOT, "workflow-automation", tier="l3")
    assert tier_l3 == "L3_full"
    assert l3_targets == ["tests"]


def test_acceptance_f004_cli_verify_executes_real_l2_and_audit_enforces_dual_env(tmp_path, monkeypatch, capsys):
    """F004/R3-10/R3-11：验证 project verify --tier l2 真实执行 pytest 并产出受控回执，且自举审计核验双环境 L3 与基线分支。"""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    for argv in (
        ["init", "-q", "-b", "feat/no-main"],
        ["config", "user.name", "VeriLantern Acceptance"],
        ["config", "user.email", "acceptance@verilantern.invalid"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "m.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "test_m.py").write_text("def test_x():\n    assert 2 * 2 == 4\n", encoding="utf-8")
    storage.create_managed_project(repo, "tierp", title="分层验证项目")
    t1 = storage.create_managed_task(repo, "tierp", "t1", title="任务")
    tdoc = storage.read_doc(t1 / "task.yaml")
    tdoc["implementation_files"] = ["src/m.py"]
    tdoc["test_files"] = ["tests/unit/test_m.py"]
    storage.write_doc(t1 / "task.yaml", tdoc)
    _commit_all(repo, "freeze-tierp")

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nonexistent_filter_must_be_ignored")
    monkeypatch.setattr(
        "sys.argv",
        ["verilantern", "project", "verify", "tierp", "--repo", str(repo), "--tier", "l2", "--task", "t1", "--require-clean-source"],
    )
    assert main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["receipt"]["runner_kind"] == "pytest"
    assert out["receipt"]["evidence_origin"] == verification.EVIDENCE_ORIGIN_ENGINE
    assert out["receipt"]["isolated_snapshot"] is True
    assert out["receipt"]["all_passed"] is True
    assert out["receipt"]["tests"]["passed"] == 1

    # 单环境 L2 完成任务后，project audit（默认要求双环境 L3）必须显式指出缺少双环境 L3 回执
    (t1 / "report.md").write_text("# R\n", encoding="utf-8")
    lifecycle.transition_task(repo, "tierp", "t1", "running", authorized=True, refresh_derived=False)
    lifecycle.collect_evidence(
        repo, "tierp", "t1", execution_receipt=out["receipt_path"], extra_evidence=["report.md"], require_clean_source=True,
    )
    lifecycle.record_review_receipt(
        repo, "tierp", "t1", reviewer="rev", verdict="approve", evidence_refs=["evidence/collected.json"],
    )
    lifecycle.transition_task(
        repo, "tierp", "t1", "completed",
        acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
        remaining=[], evidence=["report.md", "evidence/collected.json", "evidence/review.json"],
        refresh_derived=True,
    )
    audit_dual = verification.audit_project_self_hosting(repo, "tierp", require_dual_env_l3=True, require_historical_baseline=True)
    assert audit_dual["passed"] is False
    assert any("missing_dual_env_l3_receipts" in b for b in audit_dual["blocking_issues"])
    assert any("historical_baseline_probe_failed:main_branch_missing" in b for b in audit_dual["blocking_issues"])
    audit_single = verification.audit_project_self_hosting(repo, "tierp", require_dual_env_l3=False, require_historical_baseline=False)
    assert audit_single["passed"] is True


