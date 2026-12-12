"""Task 02 dependency-scheduler 单元测试：DAG 校验、前置级别、上游失效与并发防重领取。"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

from verilantern.cli import main
from verilantern.core import scheduler, storage


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    return repo


def test_task_and_node_dag_detects_cycles_missing_and_illegal_refs(tmp_path):
    # 1. 节点级环检测与缺失依赖
    cyclic_nodes = [
        {"id": "n1", "depends_on": ["n2"]},
        {"id": "n2", "depends_on": ["n1"]},
    ]
    res = scheduler.validate_node_dag(cyclic_nodes)
    assert res["valid"] is False
    assert any(err["code"] == "dependency_cycle" for err in res["errors"])

    bad_nodes = [
        {"id": "n1", "depends_on": ["ghost"]},
        {"id": "n2", "depends_on": ["../bad"]},
    ]
    res2 = scheduler.validate_node_dag(bad_nodes)
    assert res2["valid"] is False
    codes = {err["code"] for err in res2["errors"]}
    assert "missing_dependency" in codes
    assert "illegal_dependency_reference" in codes

    # 2. 任务级环检测
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "cyc", title="成环项目")
    t1 = storage.create_managed_task(repo, "cyc", "a", title="A", depends_on=["b"])
    storage.create_managed_task(repo, "cyc", "b", title="B", depends_on=["a"])
    sched = scheduler.schedule_project(repo, "cyc")
    assert sched["valid"] is False
    assert any(err["code"] == "dependency_cycle" for err in sched["errors"])
    assert "invalid_dependency_graph" in sched["gate_blocks"]

    # 3. 任务级缺失依赖
    tdoc = storage.read_doc(t1 / "task.yaml")
    tdoc["depends_on"] = ["nonexistent"]
    storage.write_doc(t1 / "task.yaml", tdoc)
    sched2 = scheduler.schedule_project(repo, "cyc")
    assert sched2["valid"] is False
    assert any(err["code"] == "missing_dependency" for err in sched2["errors"])


def test_requirement_levels_parallel_waves_and_gates(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "flow", title="流项目")
    t_base = storage.create_managed_task(repo, "flow", "base", title="基础")
    t_exec = storage.create_managed_task(repo, "flow", "need-exec", title="仅需执行完成", depends_on=["base"])
    t_acc = storage.create_managed_task(repo, "flow", "need-acc", title="需验收通过", depends_on=["base"])
    t_int = storage.create_managed_task(repo, "flow", "need-int", title="需集成完成", depends_on=["base"])

    for tdir, req in ((t_exec, "execution"), (t_acc, "acceptance"), (t_int, "integration")):
        tdoc = storage.read_doc(tdir / "task.yaml")
        tdoc["dependency_requirements"] = {"base": req}
        storage.write_doc(tdir / "task.yaml", tdoc)

    # base 执行完成但验收为 unknown -> 仅 need-exec 就绪
    storage.write_doc(t_base / "state.json", {
        "schema_version": 1, "task_id": "base", "status": "completed",
        "acceptance": {"verdict": "unknown", "gate_ids": []},
        "integration": {"status": "not_requested"},
        "remaining": [], "evidence": [],
    })
    s1 = scheduler.schedule_project(repo, "flow", authorized=False)
    assert s1["valid"] is True
    assert s1["ready"] == ["need-exec"]
    assert set(s1["blocked"]) == {"need-acc", "need-int"}
    assert s1["executable_now"] == []  # 未授权不得放行
    assert "execution_not_authorized" in s1["gate_blocks"]

    # base 验收通过但未集成 -> need-exec 与 need-acc 可并行就绪
    storage.write_doc(t_base / "state.json", {
        "schema_version": 1, "task_id": "base", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["pytest"]},
        "integration": {"status": "not_requested"},
        "remaining": [], "evidence": [],
    })
    s2 = scheduler.schedule_project(repo, "flow", authorized=True, max_parallel=2)
    assert s2["ready"] == ["need-acc", "need-exec"]
    assert s2["executable_now"] == ["need-acc", "need-exec"]
    assert "need-int" in s2["blocked"]

    # 预算耗尽时即使已授权也不得放行
    s_budget = scheduler.schedule_project(
        repo, "flow", authorized=True, budget_status={"exhausted": True, "reason": "task_budget_exceeded"},
    )
    assert s_budget["executable_now"] == []
    assert "task_budget_exceeded" in s_budget["gate_blocks"]

    # base 完成集成 -> 全部下游就绪
    storage.write_doc(t_base / "state.json", {
        "schema_version": 1, "task_id": "base", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["pytest"]},
        "integration": {"status": "merged", "target_ref": "refs/heads/main"},
        "remaining": [], "evidence": [],
    })
    s3 = scheduler.schedule_project(repo, "flow", authorized=True)
    assert s3["ready"] == ["need-acc", "need-exec", "need-int"]
    assert s3["waves"] == [["base"], ["need-acc", "need-exec", "need-int"]]


def test_upstream_change_invalidates_downstream_evidence_transitively(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "chain", title="上游失效测试")
    ta = storage.create_managed_task(repo, "chain", "a", title="A", prompt="需求 A v1")
    tb = storage.create_managed_task(repo, "chain", "b", title="B", depends_on=["a"])
    tc = storage.create_managed_task(repo, "chain", "c", title="C", depends_on=["b"])

    storage.write_doc(ta / "state.json", {
        "schema_version": 1, "task_id": "a", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["g"]}, "remaining": [], "evidence": [],
    })
    fp_b = scheduler.capture_upstream_fingerprints(repo, "chain", "b")
    storage.write_doc(tb / "state.json", {
        "schema_version": 1, "task_id": "b", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["g"]},
        "upstream_fingerprints": fp_b, "remaining": [], "evidence": [],
    })
    fp_c = scheduler.capture_upstream_fingerprints(repo, "chain", "c")
    storage.write_doc(tc / "state.json", {
        "schema_version": 1, "task_id": "c", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["g"]},
        "upstream_fingerprints": fp_c, "remaining": [], "evidence": [],
    })

    # 变更前全部有效
    before = scheduler.schedule_project(repo, "chain")
    assert before["stale_downstream"] == {}
    assert before["completed"] == ["a", "b", "c"]

    # 修改上游 A 的 prompt -> B 与 C 均应被标记为证据失效
    (ta / "prompt.md").write_text("需求 A v2（接口变更）\n", encoding="utf-8")
    after = scheduler.schedule_project(repo, "chain")
    assert set(after["stale_downstream"]) == {"b", "c"}
    assert "b" in after["blocked"] and "c" in after["blocked"]


def test_concurrent_claims_and_duplicate_start_idempotency(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "race", title="并发领取")
    storage.create_managed_task(repo, "race", "t1", title="唯一就绪任务")

    # 6 个不同 Agent 并发争抢同一任务，仅 1 个应成功（且默认未授权会被拒绝）
    unauth = scheduler.claim_task(repo, "race", "t1", owner_id="unauth-agent")
    assert unauth["claimed"] is False
    assert unauth["reason"] == "execution_not_authorized"

    def try_claim(idx):
        return scheduler.claim_task(repo, "race", "t1", owner_id=f"agent-{idx}", ttl_seconds=600, authorized=True)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(try_claim, range(6)))

    winners = [r for r in results if r["claimed"]]
    losers = [r for r in results if not r["claimed"]]
    assert len(winners) == 1
    assert len(losers) == 5
    assert all(r["reason"] == "already_claimed_by_other_agent" for r in losers)

    winner_owner = winners[0]["claim"]["owner_id"]
    # 同一 Agent 重复启动在已授权时幂等返回，但撤销授权或预算耗尽时必须拦截
    dup = scheduler.claim_task(repo, "race", "t1", owner_id=winner_owner, ttl_seconds=600, authorized=True)
    assert dup["claimed"] is True
    assert dup["duplicate_start"] is True
    dup_unauth = scheduler.claim_task(repo, "race", "t1", owner_id=winner_owner, authorized=False)
    assert dup_unauth["claimed"] is False
    dup_budget = scheduler.claim_task(
        repo, "race", "t1", owner_id=winner_owner, authorized=True,
        budget_status={"exhausted": True, "reason": "budget_exhausted"},
    )
    assert dup_budget["claimed"] is False

    # 同一托管任务无论是否传入 workspace 均共享同一租约命名空间
    ws = storage.init_workspace(tmp_path / "ws")
    other_with_ws = scheduler.claim_task(repo, "race", "t1", owner_id="ws-agent", workspace=ws, authorized=True)
    assert other_with_ws["claimed"] is False
    assert other_with_ws["reason"] == "already_claimed_by_other_agent"

    # 已被领取的任务应进入 running 集合，不再出现在 ready
    sched = scheduler.schedule_project(repo, "race")
    assert "t1" in sched["running"]
    assert "t1" not in sched["ready"]

    # 其他 Agent 不可越权释放
    denied = scheduler.release_claim(repo, "race", "t1", owner_id="intruder")
    assert denied["released"] is False

    # 持有者释放后重新变为 ready
    released = scheduler.release_claim(repo, "race", "t1", owner_id=winner_owner)
    assert released["released"] is True
    assert "t1" in scheduler.schedule_project(repo, "race")["ready"]


def test_cli_project_schedule_on_real_managed_project(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "demo", title="CLI 调度")
    storage.create_managed_task(repo, "demo", "t1", title="T1")
    storage.create_managed_task(repo, "demo", "t2", title="T2", depends_on=["t1"])
    monkeypatch.setattr("sys.argv", ["verilantern", "project", "schedule", "demo", "--repo", str(repo), "--authorized"])
    assert main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["valid"] is True
    assert out["ready"] == ["t1"]
    assert out["executable_now"] == ["t1"]
    assert "t2" in out["blocked"]


def test_node_level_acceptance_integration_requirements_and_real_budget_gate(tmp_path):
    from verilantern.agents import budget

    plan = {
        "nodes": [
            {"id": "n1", "depends_on": []},
            {"id": "n2", "depends_on": [{"id": "n1", "require": "integration"}]},
        ]
    }
    # 仅标记 completed 不满足 require=integration
    res1 = scheduler.schedule_task_nodes(plan, {"nodes": {"n1": "completed", "n2": "pending"}})
    assert "n2" in res1["blocked"]
    assert res1["ready"] == []
    # 显式标记集成完成后放行
    res2 = scheduler.schedule_task_nodes(
        plan, {"nodes": {"n1": {"status": "completed", "integration": {"status": "merged"}}, "n2": "pending"}},
    )
    assert res2["ready"] == ["n2"]

    # 真实预算账本耗尽时，schedule_project 自动从账本拦截 executable_now
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "bg", title="预算调度联动")
    storage.create_managed_task(repo, "bg", "t1", title="T1")
    budget.set_budget_limits(repo, "bg", task_id="t1", task_limits={"max_agent_calls": 1})
    budget.record_usage(repo, "bg", "t1", role="design", backend="generic_cli", elapsed_seconds=0.2)
    sched = scheduler.schedule_project(repo, "bg", authorized=True)
    assert sched["executable_now"] == []
    assert "t1" in sched["blocked"]

