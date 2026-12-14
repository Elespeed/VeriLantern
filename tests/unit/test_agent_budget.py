"""Task 05 agent-budget 单元测试：供应商解耦、unknown 语义、角色映射与预算安全停止恢复。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from verilantern.agents import budget, router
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


def test_budget_no_hardcoded_models_or_prices_and_unknown_usage_semantics(tmp_path):
    # 验证源码不硬编码主流具体模型名称
    budget_src = Path(budget.__file__).read_text(encoding="utf-8").lower()
    for forbidden in ("gpt-4", "gpt-5", "gpt-6", "claude-3", "claude-4", "gemini-2", "gemini-3", "price_per_1k"):
        assert forbidden not in budget_src

    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "bud", title="用量测试")
    storage.create_managed_task(repo, "bud", "t1", title="任务一")

    # 后端不提供 token 与费用时必须记为 unknown，绝不伪造为 0
    rec = budget.record_usage(
        repo, "bud", "t1",
        role="planning", backend="generic_cli", model="configured-tier-a",
        raw_usage=None, elapsed_seconds=1.25,
    )
    assert rec["entry"]["prompt_tokens"] == budget.UNKNOWN
    assert rec["entry"]["completion_tokens"] == budget.UNKNOWN
    assert rec["entry"]["total_tokens"] == budget.UNKNOWN
    assert rec["entry"]["cost_usd"] == budget.UNKNOWN
    assert rec["task_usage"]["total_tokens"] == budget.UNKNOWN
    assert rec["task_usage"]["token_completeness"] == "unknown"
    assert rec["task_usage"]["cost_usd"] == budget.UNKNOWN
    assert rec["task_usage"]["unknown_token_calls"] == 1

    # 供应商仅返回 total_tokens 时，prompt/completion 必须保持 unknown 而绝不填 0
    rec_only_total = budget.record_usage(
        repo, "bud", "t1",
        role="verifier", backend="provider_api", model="configured-tier-c",
        raw_usage={"total_tokens": 123},
        elapsed_seconds=0.3,
    )
    assert rec_only_total["entry"]["prompt_tokens"] == budget.UNKNOWN
    assert rec_only_total["entry"]["completion_tokens"] == budget.UNKNOWN
    assert rec_only_total["entry"]["total_tokens"] == 123
    assert rec_only_total["task_usage"]["prompt_tokens"] == budget.UNKNOWN
    assert rec_only_total["task_usage"]["completion_tokens"] == budget.UNKNOWN

    # 供应商返回真实用量与费用时准确记录，混合未知调用时 completeness 标为 partial
    rec2 = budget.record_usage(
        repo, "bud", "t1",
        role="subtask", backend="provider_api", model="configured-tier-b",
        raw_usage={"prompt_tokens": 500, "completion_tokens": 250, "cost_usd": 0.0125},
        elapsed_seconds=0.8,
    )
    assert rec2["entry"]["total_tokens"] == 750
    assert rec2["entry"]["cost_usd"] == 0.0125
    assert rec2["task_usage"]["known_total_tokens"] == 873
    assert rec2["task_usage"]["token_completeness"] == "partial"
    assert rec2["task_usage"]["total_tokens"] == budget.UNKNOWN  # 存在未知调用，不伪造总精确值
    assert rec2["task_usage"]["by_role"]["planning"]["calls"] == 1
    assert rec2["task_usage"]["by_role"]["subtask"]["known_total_tokens"] == 750


def test_task_and_project_budget_exhaustion_safe_stop_and_resume(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "lim", title="预算门禁")
    storage.create_managed_task(repo, "lim", "t1", title="任务一")
    storage.create_managed_task(repo, "lim", "t2", title="任务二")

    budget.set_budget_limits(
        repo, "lim",
        project_limits={"max_total_tokens": 5000, "max_agent_calls": 10},
        task_id="t1",
        task_limits={"max_total_tokens": 1000, "max_retries": 2},
    )

    r1 = budget.record_usage(
        repo, "lim", "t1", role="design", backend="provider_api", model="custom-model-x",
        raw_usage={"prompt_tokens": 600, "completion_tokens": 500, "cost_usd": 0.02},
        elapsed_seconds=2.0,
    )
    assert r1["budget_exhausted"] is True
    assert r1["safe_stop"] is not None

    status = budget.check_budget(repo, "lim", "t1")
    assert status["allowed"] is False
    assert status["exhausted"] is True

    # 与调度器联动：预算耗尽后禁止发放候选与领取
    sched = scheduler.schedule_project(repo, "lim", authorized=True, budget_status=status)
    assert sched["executable_now"] == []
    claim = scheduler.claim_task(repo, "lim", "t1", owner_id="agent-1", authorized=True, budget_status=status)
    assert claim["claimed"] is False

    # CLI project budget 在超限时返回退出码 3
    monkeypatch.setattr("sys.argv", ["verilantern", "project", "budget", "lim", "--repo", str(repo), "--task", "t1"])
    assert main() == 3
    assert json.loads(capsys.readouterr().out)["allowed"] is False

    # 提高任务预算后安全恢复（空对象或降低既有上限必须拒绝，仅允许合并提升）
    import pytest
    with pytest.raises(ValueError, match="空对象"):
        budget.resume_after_budget_increase(repo, "lim", "t1", new_task_limits={})
    resumed = budget.resume_after_budget_increase(
        repo, "lim", "t1", new_task_limits={"max_total_tokens": 3000},
    )
    assert resumed["resumed"] is True
    after = budget.check_budget(repo, "lim", "t1")
    assert after["allowed"] is True
    assert after["safe_stopped"] is None
    assert after["task_limits"]["max_retries"] == 2  # 原有限制得以保留


def test_unknown_usage_blocks_positive_caps_max_retries_zero_and_concurrent_reserve(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "cap", title="边界测试")
    storage.create_managed_task(repo, "cap", "t1", title="T1")
    storage.create_managed_task(repo, "cap", "t2", title="T2")

    # 1. max_retries=0 允许首轮调用，但禁止重试
    budget.set_budget_limits(repo, "cap", task_id="t1", task_limits={"max_retries": 0})
    assert budget.check_budget(repo, "cap", "t1", is_retry=False)["allowed"] is True
    assert budget.check_budget(repo, "cap", "t1", is_retry=True)["allowed"] is False

    # 2. 正数 token/cost 上限下，未知用量必须触发阻断而非绕过
    budget.set_budget_limits(repo, "cap", task_id="t1", task_limits={"max_total_tokens": 100, "max_cost_usd": 1.0})
    rec = budget.record_usage(repo, "cap", "t1", role="planning", backend="generic_cli", raw_usage=None)
    assert rec["budget_exhausted"] is True
    assert any("unknown_token_usage_blocks_cap" in v for v in rec["violations"])
    assert any("unknown_cost_usage_blocks_cap" in v for v in rec["violations"])

    # 3. 并发 reserve_call 原子预留：max_agent_calls=1 时 6 并发仅有 1 个成功
    budget.set_budget_limits(repo, "cap", task_id="t2", task_limits={"max_agent_calls": 1})

    def _reserve(_):
        return budget.reserve_call(repo, "cap", "t2", role="design", backend="generic_cli")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_reserve, range(6)))
    allowed = [r for r in results if r["allowed"]]
    denied = [r for r in results if not r["allowed"]]
    assert len(allowed) == 1
    assert len(denied) == 5

    # 4. 重复结算同一 reservation_id 必须报错，且在途预留计入 token/cost 门禁
    import pytest
    rid = allowed[0]["reservation_id"]
    budget.record_usage(repo, "cap", "t2", role="design", backend="generic_cli", reservation_id=rid)
    with pytest.raises(ValueError, match="预算预留"):
        budget.record_usage(repo, "cap", "t2", role="design", backend="generic_cli", reservation_id=rid)

    storage.create_managed_task(repo, "cap", "t3", title="T3")
    budget.set_budget_limits(repo, "cap", task_id="t3", task_limits={"max_total_tokens": 1000})
    r_in_flight = budget.reserve_call(repo, "cap", "t3", role="design", backend="provider_api")
    assert r_in_flight["allowed"] is True
    r_second = budget.reserve_call(repo, "cap", "t3", role="design", backend="provider_api")
    assert r_second["allowed"] is False
    assert "in_flight_reservation_blocks_token_cap" in r_second["reason"]


def test_provider_agnostic_role_routing_and_custom_backend_adapter():
    # 注册自定义后端适配器
    budget.register_backend_adapter(
        budget.BackendCapabilities(
            backend="custom_rpc",
            supports_token_usage=True,
            supports_cost_reporting=True,
            supports_reasoning_effort=True,
            supports_structured_output=True,
            supports_read_only_sandbox=True,
        )
    )
    cfg = {
        "schema_version": 2,
        "backend": "custom_rpc",
        "profiles": {
            "primary_heavy": {"model": "configured-primary", "reasoning": "medium", "tier": "primary"},
            "subtask_light": {"model": "configured-light", "reasoning": "high", "tier": "subtask"},
        },
        "routing": {
            "orchestrator": "primary_heavy",
            "review": "primary_heavy",
            "subtask": "subtask_light",
        },
        "complexity_routing": {
            "complex": "primary_heavy",
            "simple": "subtask_light",
        },
    }
    p = router.resolve_role_assignment(cfg, "orchestrator")
    assert p["model"] == "configured-primary"
    assert p["backend"] == "custom_rpc"
    assert p["capabilities"]["supports_cost_reporting"] is True

    s = router.resolve_role_assignment(cfg, "unmapped-helper", task_complexity="simple")
    assert s["model"] == "configured-light"
    assert s["tier"] == "subtask"

    # 旧版 v1 codex 路由保持 100% 兼容，且不硬编码模型名
    legacy = router.resolve_profile(None, "review")
    assert legacy == {"model": "inherit", "reasoning": "medium"}
