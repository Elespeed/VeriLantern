from pathlib import Path
import subprocess

import pytest

from verilantern.agents import budget, router
from verilantern.core import context_builder, handoff, storage


def test_policy_documentation():
    root = Path(__file__).resolve().parents[2]
    policy = (root / "AGENTS.md").read_text(encoding="utf-8")
    for rule in (
        "宿主应用中选择", "Python、Shell", "不委派",
        "`gpt-6.2-sol` Low", "`gpt-6.2-sol` Medium", "`gpt-6-luna` High",
        "受控委派后端", "不可用时明确报告", "不得静默换成更昂贵的模型",
        "请求模型、实际模型", "任务范围", "`unknown`", "无法强制拦截或观测",
    ):
        assert rule in policy
    skill = (root / "skills/verilantern/SKILL.md").read_text(encoding="utf-8")
    assert "[AGENTS.md](../../AGENTS.md)" in skill
    assert "无法强制拦截或观测" in skill


def test_default_and_custom_profiles():
    config = router.default_models()
    fast = {"model": "gpt-6.2-sol", "reasoning": "low"}
    balanced = {"model": "gpt-6.2-sol", "reasoning": "medium"}
    assert config["schema_version"] == 1
    assert config["profiles"] == {
        "fast": fast, "balanced": balanced, "deep": balanced,
        "research": {"model": "gpt-6-luna", "reasoning": "high"},
    }
    assert config["routing"] == {
        "planning": "balanced", "design": "balanced", "verification": "fast",
        "debug": "fast", "review": "balanced",
    }
    for role, name in config["routing"].items():
        assert router.resolve_profile(None, role) == config["profiles"][name]

    override = {"model": "custom-model", "reasoning": "inherit"}
    config["profiles"]["fast"] = override
    assert router.resolve_profile(config, "verification") == override
    assert router.resolve_role_assignment(config, "verification")["model"] == "custom-model"

    custom = {
        "schema_version": 2, "backend": "generic_cli",
        "profiles": {"custom": {**override, "tier": "configured"}},
        "complexity_routing": {"complex": "custom"},
    }
    assignment = router.resolve_role_assignment(custom, "review", task_complexity="complex")
    assert {key: assignment[key] for key in override} == override
    assert (assignment["backend"], assignment["tier"]) == ("generic_cli", "configured")


@pytest.mark.parametrize("complexity", [None, "simple", "complex"])
def test_default_role_assignments(complexity):
    groups = {
        "fast": ("implementation", "testing", "bugfix", "verification", "debug"),
        "balanced": ("planning", "design", "architecture", "review"),
        "research": ("research", "analysis", "readonly"),
    }
    profiles = router.default_models()["profiles"]
    for name, roles in groups.items():
        expected = "balanced" if (complexity == "complex" and name == "fast") else name
        for role in roles:
            result = router.resolve_role_assignment(None, role, task_complexity=complexity)
            assert result["profile"] == result["tier"] == expected
            assert {key: result[key] for key in profiles[expected]} == profiles[expected]
    fallback = router.resolve_role_assignment(None, "custom-role", task_complexity=complexity)
    assert fallback["profile"] == ("balanced" if complexity == "complex" else "fast")


@pytest.fixture
def managed_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    storage.create_managed_project(tmp_path, "demo", title="Demo")
    storage.create_managed_task(tmp_path, "demo", "task", title="Task", prompt="Test")
    return tmp_path


def test_usage_observation(managed_repo):
    args = (managed_repo, "demo", "task")
    usage = budget.record_usage(
        *args, role="design", backend="codex", model="legacy-model",
        requested_model="requested-model", actual_model="actual-model",
        reasoning_effort="medium", actual_reasoning_effort="low", task_scope="design API",
    )["entry"]
    assert {key: usage[key] for key in (
        "model", "requested_model", "actual_model", "reasoning_effort",
        "actual_reasoning_effort", "task_scope", "backend",
    )} == {
        "model": "legacy-model", "requested_model": "requested-model",
        "actual_model": "actual-model", "reasoning_effort": "medium",
        "actual_reasoning_effort": "low", "task_scope": "design API", "backend": "codex",
    }
    missing = budget.record_usage(
        *args, role="design", backend="codex", model="legacy-model",
        requested_model="", reasoning_effort="medium",
    )["entry"]
    assert missing["requested_model"] == missing["model"] == "legacy-model"
    for key in (
        "actual_model", "actual_reasoning_effort", "task_scope",
        "prompt_tokens", "completion_tokens", "total_tokens", "cost_usd",
    ):
        assert missing[key] == "unknown"


def test_context_and_handoff_reference_policy(managed_repo):
    bundle = context_builder.build_context(managed_repo, "demo", "task", include_git=False)
    assert bundle["model_policy_source"] == "AGENTS.md"
    note = "Model and delegation policy: AGENTS.md"
    assert note in context_builder.render_compact_text(bundle)
    assert note in handoff.render_handoff_text({})


def test_complex_implementation_uses_medium_effort():
    assigned = router.resolve_role_assignment(None, "implementation", task_complexity="complex")
    assert assigned["model"] == "gpt-6.2-sol"
    assert assigned["reasoning"] == "medium"
    assert assigned["profile"] == "balanced"
