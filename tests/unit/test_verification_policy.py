"""测试 Task 2（verification-policy）：Fast/Balanced/Strict 验证强度策略与门禁一致性。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from verilantern import cli, task_cli
from verilantern.core import lifecycle, policy, state_aggregator, storage, verification


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def _init_repo_with_completed_task(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_mod.py").write_text(
        "from src.mod import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )

    storage.init_managed(repo)
    storage.create_managed_project(repo, "demo", title="Demo")
    tdir = storage.create_managed_task(repo, "demo", "t1", title="T1", prompt="demo")
    tdoc = storage.read_doc(tdir / "task.yaml")
    tdoc["implementation_files"] = ["src/mod.py"]
    tdoc["test_files"] = ["tests/test_mod.py"]
    storage.write_doc(tdir / "task.yaml", tdoc)
    storage.write_doc(
        tdir / "plan.yaml",
        {
            "schema_version": 1,
            "kind": "documentation-task-plan",
            "task_id": "t1",
            "nodes": [{"id": "impl", "depends_on": [], "objective": "impl"}],
        },
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # 在冻结源码上运行单环境 L2_targeted，不运行双环境 L3
    run_res = verification.run_tiered_verification(
        repo,
        "demo",
        tier="l2",
        task_id="t1",
        require_clean_source=True,
    )
    assert run_res["receipt"]["all_passed"] is True
    lifecycle.collect_evidence(
        repo,
        "demo",
        "t1",
        execution_receipt=run_res["receipt_path"],
        coverage_from_task_scope=True,
        evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
        require_clean_source=True,
    )
    lifecycle.record_review_receipt(
        repo,
        "demo",
        "t1",
        reviewer="independent-reviewer",
        verdict="approve",
        evidence_refs=["evidence/collected.json"],
        summary="L2 verified",
        require_clean_source=True,
    )
    lifecycle.transition_task(repo, "demo", "t1", "planned", actor="dev", authorized=True)
    lifecycle.transition_task(repo, "demo", "t1", "running", actor="dev", authorized=True)
    lifecycle.transition_task(
        repo,
        "demo",
        "t1",
        "completed",
        nodes_update={"impl": "completed"},
        acceptance={
            "verdict": "pass",
            "gate_ids": ["l2-verify"],
            "reviewer": "independent-reviewer",
            "reviewed_at": "2026-12-14",
            "summary": "ok",
        },
        evidence=["evidence/collected.json", "evidence/review.json"],
        actor="dev",
        authorized=True,
    )
    state_aggregator.aggregate_repository(repo, write=True, update_readme=True)
    return repo


def test_policy_default_verification_mode_and_validation(tmp_path):
    repo = tmp_path / "polrepo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    eff = policy.resolve_effective_policy(repo)
    assert eff["defaults"]["default_verification_mode"] == "fast"
    assert eff["defaults"]["default_verification_tier"] == "l2"

    # 合法候选配置可设置 balanced 或 strict，非法模式会被记录为违规
    pol_path = repo / ".verilantern" / "policy.yaml"
    pol_path.parent.mkdir(parents=True, exist_ok=True)
    pol_path.write_text("schema_version: 1\ndefault_verification_mode: balanced\n", encoding="utf-8")
    eff2 = policy.resolve_effective_policy(repo)
    assert eff2["healthy"] is True
    assert eff2["defaults"]["default_verification_mode"] == "balanced"

    pol_path.write_text("schema_version: 1\ndefault_verification_mode: invalid_mode\n", encoding="utf-8")
    eff3 = policy.resolve_effective_policy(repo)
    assert eff3["healthy"] is False


def test_normalize_verification_mode():
    assert verification.normalize_verification_mode(None) == "fast"
    assert verification.normalize_verification_mode("Fast") == "fast"
    assert verification.normalize_verification_mode("BALANCED") == "balanced"
    assert verification.normalize_verification_mode("strict") == "strict"
    with pytest.raises(ValueError, match="不支持的验证模式"):
        verification.normalize_verification_mode("ultra")


def test_audit_modes_fast_balanced_do_not_require_dual_l3_while_strict_does(tmp_path):
    repo = _init_repo_with_completed_task(tmp_path)

    # Fast 模式：仅有可信 L2 回执即可通过，不强制要求双环境 L3
    fast_res = verification.audit_project_self_hosting(
        repo, "demo", verification_mode="fast", require_historical_baseline=False,
    )
    assert fast_res["verification_mode"] == "fast"
    assert fast_res["require_dual_env_l3"] is False
    assert fast_res["passed"] is True, fast_res["blocking_issues"]

    # Balanced 模式（默认）：不无条件强制双环境 L3
    balanced_res = verification.audit_project_self_hosting(
        repo, "demo", verification_mode="balanced", require_historical_baseline=False,
    )
    assert balanced_res["verification_mode"] == "balanced"
    assert balanced_res["require_dual_env_l3"] is False
    assert balanced_res["passed"] is True, balanced_res["blocking_issues"]

    # Strict 模式：保留双环境 L3 严格门禁
    strict_res = verification.audit_project_self_hosting(
        repo, "demo", verification_mode="strict", require_historical_baseline=False,
    )
    assert strict_res["verification_mode"] == "strict"
    assert strict_res["require_dual_env_l3"] is True
    assert strict_res["passed"] is False
    assert any("missing_dual_env_l3_receipts" in item for item in strict_res["blocking_issues"])

    # 直接 API 省略 verification_mode 时与 policy 默认一致（fast）
    default_api_res = verification.audit_project_self_hosting(
        repo, "demo", require_historical_baseline=False,
    )
    assert default_api_res["verification_mode"] == "fast"
    assert default_api_res["require_dual_env_l3"] is False
    assert default_api_res["passed"] is True, default_api_res["blocking_issues"]

    # CLI project audit 省略 --mode 且无 policy.yaml 时默认遵循 policy（fast）
    omitted_default_args = cli._parser().parse_args(["project", "audit", "demo", "--repo", str(repo)])
    assert task_cli.dispatch(omitted_default_args) == 0

    # CLI project audit --mode balanced 与 --mode strict 与核心门禁一致
    balanced_args = cli._parser().parse_args(["project", "audit", "demo", "--repo", str(repo), "--mode", "balanced"])
    strict_args = cli._parser().parse_args(["project", "audit", "demo", "--repo", str(repo), "--mode", "strict"])
    assert task_cli.dispatch(balanced_args) == 0
    assert task_cli.dispatch(strict_args) == 3

    # VL4-07：省略 --mode 时遵循仓库 policy.yaml 的 default_verification_mode
    pol_path = repo / ".verilantern" / "policy.yaml"
    pol_path.write_text("schema_version: 1\ndefault_verification_mode: strict\n", encoding="utf-8")
    omitted_args = cli._parser().parse_args(["project", "audit", "demo", "--repo", str(repo)])
    assert task_cli.dispatch(omitted_args) == 3


def test_engineering_skill_documents_verification_modes_without_hard_caps():
    skill_path = Path(__file__).resolve().parents[2] / "skills" / "verilantern-engineering" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    for token in ("Fast", "Balanced", "Strict", "不设置全量/重型测试的最大触发次数", "不设置审核轮数硬上限"):
        assert token in text
