"""Task 02 dependency-scheduler 单元测试：DAG 校验、前置级别、上游失效与并发防重领取。"""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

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

    # 持有者释放必须提供匹配的 lease_token，释放后重新变为 ready
    assert scheduler.release_claim(repo, "race", "t1", owner_id=winner_owner)["reason"] == "lease_token_mismatch"
    released = scheduler.release_claim(
        repo, "race", "t1", owner_id=winner_owner, lease_token=winners[0]["claim"]["lease_token"],
    )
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


def _completed_state(task, **fields):
    storage.write_doc(task / "state.json", {
        "schema_version": 1, "task_id": task.name, "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["g"]},
        "remaining": [], "evidence": [], **fields,
    })


@pytest.mark.parametrize("change", [
    "design", "interface", "collected", "review", "declared_evidence", "project_spec",
    "project_constraints", "unrelated",
])
def test_upstream_scoped_fingerprint_tracks_inputs(tmp_path, change):
    repo = _init_repo(tmp_path)
    project = storage.create_managed_project(repo, "flow", title="Flow")
    upstream = storage.create_managed_task(repo, "flow", "a", title="A")
    downstream = storage.create_managed_task(repo, "flow", "b", title="B", depends_on=["a"])
    definition = storage.read_doc(upstream / "task.yaml")
    definition.update(design_files=["design.txt"], interface_files="interfaces")
    storage.write_doc(upstream / "task.yaml", definition)
    paths = {
        "design": repo / "design.txt",
        "interface": repo / "interfaces" / "api.txt",
        "collected": upstream / "evidence" / "collected.json",
        "review": upstream / "evidence" / "review.json",
        "declared_evidence": upstream / "evidence" / "output.txt",
        "project_spec": project / "spec" / "protocol.txt",
        "unrelated": repo / "unrelated.txt",
    }
    for path in paths.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{}\n")
    _completed_state(upstream, evidence=["evidence/output.txt"])
    _completed_state(downstream, upstream_fingerprints=scheduler.capture_upstream_fingerprints(repo, "flow", "b"))
    before = scheduler.schedule_project(repo, "flow")
    state_bytes = (upstream / "state.json").read_bytes()
    assert before["stale_downstream"] == {}

    if change == "declared_evidence":
        paths[change].unlink()
    elif change == "project_constraints":
        manifest = project / "project.yaml"
        storage.write_doc(manifest, {**storage.read_doc(manifest), "constraints": ["protocol v2"]})
    else:
        paths[change].write_bytes(b'{"version": 2}\n')
        if change == "unrelated":
            cache = repo / "interfaces" / "__pycache__"
            cache.mkdir()
            (cache / "generated.pyc").write_bytes(b"cache")
    after = scheduler.schedule_project(repo, "flow")
    assert (upstream / "state.json").read_bytes() == state_bytes
    if change == "unrelated":
        assert after["fingerprints"] == before["fingerprints"]
        assert after["stale_downstream"] == {}
    else:
        assert after["fingerprints"]["a"] != before["fingerprints"]["a"]
        assert set(after["stale_downstream"]) == {"b"}
        assert "b" in after["blocked"]


def test_completed_source_drift_blocks_task_and_all_dependents(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "flow", title="Flow")
    a = storage.create_managed_task(repo, "flow", "a", title="A")
    storage.create_managed_task(repo, "flow", "b", title="B", depends_on=["a"])
    storage.create_managed_task(repo, "flow", "c", title="C", depends_on=["b"])
    definition = storage.read_doc(a / "task.yaml")
    storage.write_doc(a / "task.yaml", {**definition, "source_files": ["scoped"]})
    source = repo / "scoped"
    source.mkdir()
    (source / "modified").write_bytes(b"old")
    (source / "deleted").write_bytes(b"old")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()

    git("add", "--", "scoped")
    base = git("commit-tree", git("write-tree"), "-m", "accepted source")
    _completed_state(a)
    receipt = a / "evidence" / "collected.json"
    receipt.parent.mkdir(exist_ok=True)
    storage.write_doc(receipt, {"git": {"candidate_commit": base, "source_clean": True}})
    assert scheduler.schedule_project(repo, "flow")["source_drifted"] == {}

    (source / "modified").write_bytes(b"new")
    (source / "deleted").unlink()
    (source / "added").write_bytes(b"new")
    result = scheduler.schedule_project(repo, "flow", authorized=True)
    assert set(result["source_drifted"]) == {"a"}
    reasons = result["source_drifted"]["a"]
    assert any("内容已变更" in reason and "scoped/modified" in reason for reason in reasons)
    assert any("已删除" in reason and "scoped/deleted" in reason for reason in reasons)
    assert any("已新增" in reason and "scoped/added" in reason for reason in reasons)
    assert set(result["stale_downstream"]) == {"a", "b", "c"}
    assert set(result["blocked"]) == {"a", "b", "c"}
    assert result["executable_now"] == []

    storage.write_doc(receipt, {"scoped_source_sha256": {"scoped/modified": scheduler._sha_file(source / "modified")}})
    assert scheduler.schedule_project(repo, "flow")["source_drifted"] == {}
    (source / "modified").write_bytes(b"another version")
    assert set(scheduler.schedule_project(repo, "flow")["source_drifted"]) == {"a"}


def test_bound_python_paths_require_matching_workspace(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "flow", title="Flow")
    a = storage.create_managed_task(repo, "flow", "a", title="A")
    storage.create_managed_task(repo, "flow", "b", title="B", depends_on=["a"])
    ws = storage.init_workspace(tmp_path / "workspace")
    storage.write_text(ws / ".vl-workspace-id", "workspace-id\n")
    storage.write_doc(a / "binding.json", {
        "workspace_identity": "workspace-id",
        "runtime": {"project_id": "runtime", "task_id": "task"},
    })
    config = ws / "config" / "python" / "runtime" / "task.json"
    config.parent.mkdir(parents=True)
    storage.write_doc(config, {"implementation": "impl.py", "tests": ["test_impl.py"]})

    def capture(workspace=None):
        return scheduler.capture_upstream_fingerprints(repo, "flow", "b", workspace=workspace)

    unbound, bound = capture(), capture(ws)
    (repo / "impl.py").write_bytes(b"print(1)")
    assert capture(ws) != bound
    bound = capture(ws)
    (repo / "test_impl.py").write_bytes(b"assert True")
    assert capture(ws) != bound
    assert capture() == unbound
    storage.write_text(ws / ".vl-workspace-id", "different-id\n")
    assert capture(ws) == unbound


@pytest.fixture
def lease_repo(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "lease", title="Lease")
    storage.create_managed_task(repo, "lease", "task", title="Task")
    return repo


def test_lease_renewal_and_fencing(lease_repo):
    repo = lease_repo
    args = (repo, "lease", "task")
    cfile = scheduler._claim_file(*args, create=False)
    assert scheduler.verify_claim_fence(*args, actor="agent")["allowed"]
    assert not cfile.parent.parent.exists()
    first = scheduler.claim_task(*args, owner_id="agent", authorized=True, ttl_seconds=10, now=100)["claim"]
    token = first["lease_token"]
    renewal = scheduler.renew_claim(*args, owner_id="agent", lease_token=token, ttl_seconds=20, now=105)
    assert renewal["renewed"]
    assert renewal["claim"]["expires_at_epoch"] == 125
    assert renewal["claim"]["renew_count"] == 1
    assert renewal["claim"]["lease_epoch"] == first["lease_epoch"]
    assert not scheduler.is_claim_expired(cfile, now=124)
    assert scheduler.is_claim_expired(cfile, now=125)
    assert scheduler.renew_claim(*args, owner_id="agent", lease_token=token, now=125)["reason"] == "lease_expired"
    assert scheduler.renew_claim(*args, owner_id="agent", now=125)["reason"] == "lease_token_mismatch"
    assert scheduler.verify_claim_fence(*args, actor="agent", now=125)["code"] == "lease_expired"
    assert scheduler.verify_claim_fence(*args, actor="agent", lease_token=token, now=125)["code"] == "lease_expired"

    second = scheduler.claim_task(*args, owner_id="agent", authorized=True, now=125)["claim"]
    assert second["lease_epoch"] == first["lease_epoch"] + 1
    assert second["lease_token"] != token
    # 无令牌或旧令牌均不得续租、释放或通过 fencing 写入
    assert scheduler.renew_claim(*args, owner_id="agent", now=126)["reason"] == "lease_token_mismatch"
    assert scheduler.release_claim(*args, owner_id="agent", now=126)["reason"] == "lease_token_mismatch"
    assert scheduler.verify_claim_fence(*args, actor="agent", now=126)["code"] == "lease_token_required"
    assert scheduler.renew_claim(*args, owner_id="agent", lease_token=token, now=126)["reason"] == "lease_token_mismatch"
    assert scheduler.release_claim(*args, owner_id="agent", lease_token=token, now=126)["reason"] == "lease_token_mismatch"
    assert scheduler.verify_claim_fence(*args, actor="agent", lease_token=token, now=126)["code"] == "lease_superseded"
    assert scheduler.verify_claim_fence(*args, actor="agent", lease_epoch=first["lease_epoch"], now=126)["code"] == "lease_superseded"
    assert scheduler.verify_claim_fence(*args, actor="other", now=126)["code"] == "owned_by_other_agent"

    token = second["lease_token"]
    assert scheduler.release_claim(*args, owner_id="agent", lease_token=token, now=127)["released"]
    assert scheduler.verify_claim_fence(*args, actor="agent", lease_token=token, now=128)["code"] == "lease_released"
    assert not scheduler.is_claim_expired(cfile, now=128)
    third = scheduler.claim_task(*args, owner_id="other", authorized=True, now=128)["claim"]
    assert third["lease_epoch"] == second["lease_epoch"] + 1


def test_claim_captures_transitive_upstreams(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "flow", title="Flow")
    a = storage.create_managed_task(repo, "flow", "a", title="A")
    b = storage.create_managed_task(repo, "flow", "b", title="B", depends_on=["a"])
    storage.create_managed_task(repo, "flow", "c", title="C", depends_on=["b"])
    _completed_state(a)
    _completed_state(b)
    claim = scheduler.claim_task(repo, "flow", "c", owner_id="agent", authorized=True)["claim"]
    assert set(claim["upstream_fingerprints"]) == {"a", "b"}
    assert claim["upstream_fingerprints"] == scheduler.capture_upstream_fingerprints(repo, "flow", "c")


def test_lease_renewal_respects_live_budget_and_authorization(lease_repo):
    from verilantern.agents import budget

    args = (lease_repo, "lease", "task")
    first = scheduler.claim_task(*args, owner_id="agent", authorized=True, now=100)["claim"]
    assert scheduler.renew_claim(*args, owner_id="agent", authorized=False, now=101)["reason"] == "execution_not_authorized"
    budget.set_budget_limits(lease_repo, "lease", task_id="task", task_limits={"max_agent_calls": 1})
    # 在途预留配额不应阻断当前执行任务的保活续租
    res = budget.reserve_call(*args, role="design", backend="codex")
    assert res["allowed"]
    assert scheduler.renew_claim(*args, owner_id="agent", lease_token=first["lease_token"], now=101)["renewed"]
    budget.record_usage(*args, role="design", backend="generic_cli", elapsed_seconds=0.2, reservation_id=res["reservation_id"])
    result = scheduler.renew_claim(*args, owner_id="agent", lease_token=first["lease_token"], now=102)
    assert not result["renewed"]
    assert result["reason"] == budget.check_budget(*args)["reason"]


def test_lease_heartbeat_renews_then_stops(lease_repo):
    args = (lease_repo, "lease", "task")
    first = scheduler.claim_task(*args, owner_id="agent", authorized=True, ttl_seconds=1)["claim"]
    token = first["lease_token"]
    with scheduler.LeaseHeartbeat(*args, owner_id="agent", lease_token=token, ttl_seconds=1) as heartbeat:
        deadline = time.monotonic() + 4
        while time.time() <= first["expires_at_epoch"] + 0.05 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert heartbeat.renewals >= 2
        assert not heartbeat.lost_lease
        assert scheduler.verify_claim_fence(*args, actor="agent", lease_token=token)["allowed"]
    assert not heartbeat._thread.is_alive()
    claim = scheduler._read_claim(scheduler._claim_file(*args, create=False))
    assert claim["renew_count"] == heartbeat.renewals

    with scheduler.LeaseHeartbeat(*args, owner_id="agent", lease_token=token, interval_seconds=0.05) as heartbeat:
        assert scheduler.release_claim(*args, owner_id="agent", lease_token=token)["released"]
        deadline = time.monotonic() + 2
        while not heartbeat.lost_lease and time.monotonic() < deadline:
            time.sleep(0.02)
        assert heartbeat.last_error == "not_claimed"
    assert not heartbeat._thread.is_alive()

