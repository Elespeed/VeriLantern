"""覆盖普通候选交付、风险门禁与独立回归积压。"""

import subprocess

import pytest

from elantio.core import delivery_receipt, regression_backlog, storage, verification
from test_verification_policy import _init_repo_with_completed_task


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.delenv("UVM_HOME", raising=False)
    repo = tmp_path
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    storage.create_managed_project(repo, "demo")
    task = storage.create_managed_task(repo, "demo", "change", title="Change")
    state = storage.read_doc(task / "state.json")
    storage.write_doc(task / "state.json", {**state, "status": "pending_acceptance"})
    (repo / "tests").mkdir()
    (repo / "tests/__init__.py").touch()
    (repo / "tests/test_change.py").write_text("def test_change():\n    assert True\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".elantio/local/\n**/.vl-*.lock\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "candidate")
    return repo, task


def _run(repo, tier="L2_targeted"):
    targets = ["tests"] if tier == "L3_full" else ["tests/test_change.py"]
    return verification.execute_pytest_run(repo, "demo", "change", tier=tier, targets=targets)


def _delivery(repo, **options):
    return delivery_receipt.build_delivery_receipt(repo, "demo", task_id="change", **options)


@pytest.mark.parametrize("mode", ["fast", "balanced"])
def test_ordinary_audit_and_explicit_l3_requirement(tmp_path, mode):
    repo = _init_repo_with_completed_task(tmp_path)
    result = verification.audit_project_self_hosting(
        repo, "demo", verification_mode=mode, require_historical_baseline=False,
    )
    assert result["passed"], result["blocking_issues"]
    assert result["full_regression_status"] == "deferred"
    assert result["verification_scope"] == "lightweight_candidate"
    explicit = verification.audit_project_self_hosting(
        repo, "demo", verification_mode=mode, require_full_regression=True, require_historical_baseline=False,
    )
    assert not explicit["passed"]
    assert explicit["full_regression_status"] == "pending"


def test_delivery_deferred_and_real_failures_block(candidate):
    repo, _ = candidate
    _run(repo)
    result = _delivery(repo)
    assert result["delivery_status"] == "ready_for_review"
    assert result["full_regression_status"] == "deferred"
    assert result["verification_scope"] == "lightweight_candidate"
    assert _delivery(repo, require_full_regression=True)["delivery_status"] == "blocked"

    (repo / "tests/test_change.py").write_text("def test_change():\n    assert False\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "introduce failure")
    assert _run(repo)["receipt"]["tests"]["failed"] == 1
    regression_backlog.record_backlog_item(
        repo, affected_modules=["demo"], test_targets=["tests/test_change.py"], source_task="demo/change",
        candidate_commit=_git(repo, "rev-parse", "HEAD"), software_version="1.0", rationale="其他环境尚未运行",
    )
    assert _delivery(repo)["delivery_status"] == "blocked"


def test_high_risk_requires_targeted_coverage(candidate):
    repo, task = candidate
    policy_path = repo / "src/elantio/core/policy.py"
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text("VERSION = 1\n", encoding="utf-8")
    task_doc = storage.read_doc(task / "task.yaml")
    storage.write_doc(task / "task.yaml", {
        **task_doc, "implementation_files": ["src/elantio/core/policy.py"], "test_files": ["tests/test_change.py"],
    })
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "high-risk change")
    _run(repo, "L1_smoke")
    blocked = _delivery(repo)
    assert blocked["delivery_status"] == "blocked"
    gate = blocked["objective_facts"]["tasks"][0]["high_risk_targeted_gate"]
    assert gate["required"] and gate["missing_targets"] == ["tests/test_change.py"]
    _run(repo)
    assert _delivery(repo)["delivery_status"] == "ready_for_review"


def test_evidence_reuse_checks_identity_environment_and_targets():
    context = {"current_commit": "a", "current_tree_sha": "b",
               "current_env": {"pytest": "8", "config": "v1"}, "required_targets": ["tests/test_change.py"]}
    receipt = {"candidate_commit": "a", "candidate_tree": "b", "environment": context["current_env"],
               "selected_targets": ["tests"], "exit_code": 0, "tests": {"failed": 0}}
    assert verification.can_reuse_verification_evidence(receipt, **context)
    for changed in (
        {"current_commit": "older"}, {"current_tree_sha": "changed"}, {"current_env": {"pytest": "9", "config": "v1"}},
        {"current_env": {"pytest": "8", "config": "v2"}}, {"required_targets": ["other/test_change.py"]},
    ):
        assert not verification.can_reuse_verification_evidence(receipt, **(context | changed))
    assert not verification.can_reuse_verification_evidence({**receipt, "exit_code": 1}, **context)


def test_backlog_merges_plans_conflicts_and_resolves(candidate):
    repo, _ = candidate
    commit = _git(repo, "rev-parse", "HEAD")
    targeted = _run(repo)
    common = {"candidate_commit": commit, "software_version": "1.0", "rationale": "独立回归补测"}
    first = regression_backlog.record_backlog_item(
        repo, affected_modules=["core"], source_task="demo/change", test_targets=["tests/test_change.py"], **common,
    )
    merged = regression_backlog.record_backlog_item(
        repo, affected_modules=["core"], source_task="demo/other", test_targets=["tests/test_other.py"], **common,
    )
    assert first["item_id"] == merged["item_id"]
    assert merged["source_tasks"] == ["demo/change", "demo/other"]
    assert merged["test_targets"] == ["tests/test_change.py", "tests/test_other.py"]
    regression_backlog.record_backlog_item(
        repo, affected_modules=["core/security"], source_task="demo/security", test_targets=["tests/test_change.py"], **common,
    )
    regression_backlog.record_backlog_item(
        repo, affected_modules=["ui"], source_task="demo/ui", test_targets=["ui_tests/test_smoke.py"], **common,
    )
    plan = regression_backlog.plan_regression_batch(repo, pinned_commit=commit)
    assert plan["pinned_commit"] == commit
    assert sorted(map(len, plan["parallel_groups"])) == [1, 2]
    assert _delivery(repo)["regression_backlog_summary"]["pending"] == 1
    full = _run(repo, "L3_full")
    verified = _delivery(repo, require_full_regression=True)
    assert verified["delivery_status"] == "ready_for_review"
    assert verified["full_regression_status"] == "passed"
    assert verified["verification_scope"] == "full_verified"
    with pytest.raises(ValueError, match="L3"):
        regression_backlog.mark_backlog_resolved(repo, first["item_id"], receipt_path=targeted["receipt_path"])
    resolved = regression_backlog.mark_backlog_resolved(repo, first["item_id"], receipt_path=full["receipt_path"])
    assert resolved["resolution_receipt"] == {"path": full["receipt_path"], "sha256": full["receipt_sha256"]}
    assert regression_backlog.list_backlog_items(repo, status="completed") == [resolved]


def test_static_tier_uses_preflight(candidate):
    repo, _ = candidate
    result = verification.run_tiered_verification(repo, "demo", tier="l0")
    assert result["tier"] == "L0_static"
    assert result["checks"]["syntax"]["status"] == "ok"
