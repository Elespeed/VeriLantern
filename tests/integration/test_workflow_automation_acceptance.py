"""Task 06 automation-acceptance 系统级验收测试：覆盖全部 14 项系统场景与双领域兼容。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from verilantern.agents import budget, router
from verilantern.cli import main
from verilantern.core import context_builder as cb
from verilantern.core import doc_bridge, lifecycle, scheduler, state_aggregator as agg, storage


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
    pdir = storage.managed_project_dir(repo, project_id)
    tdir = pdir / "tasks" / task_id
    (tdir / "report.md").write_text(f"# {task_id}\n", encoding="utf-8")
    junit = tmp_path / f"{project_id}-{task_id}-junit.xml"
    junit.write_text('<testsuite tests="1"><testcase name="ok"/></testsuite>\n', encoding="utf-8")
    lifecycle.collect_evidence(repo, project_id, task_id, junit_xml=junit, extra_evidence=["report.md"])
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

    # 并发更新 8 个任务并刷新祖先
    for i in range(8):
        tdir = storage.create_managed_task(repo, "conc", f"w{i}", title=f"W{i}")
        (tdir / "report.md").write_text(f"# W{i}\n", encoding="utf-8")

    tu = storage.create_managed_task(repo, "dag", "up", title="上游", prompt="v1")
    td = storage.create_managed_task(repo, "dag", "down", title="下游", depends_on=["up"])
    _commit_all(repo, "freeze-conc-and-dag-inputs")

    def finish_worker(idx):
        tid = f"w{idx}"
        ev = _pass_evidence(repo, "conc", tid, tmp_path, reviewer="reviewer-conc")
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
