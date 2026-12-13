"""验证交付回执读取真实引擎证据并输出兼容的交接正文。"""

from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from verilantern.agents import budget
from verilantern.core import delivery_receipt, handoff, lifecycle, publication, review_protocol, storage, verification


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8",
    ).stdout.strip()


def _set_state(task, **fields):
    path = task / "state.json"
    state = storage.read_doc(path)
    storage.write_doc(path, {**state, **fields})


@pytest.fixture
def repo_tasks(tmp_path, monkeypatch):
    monkeypatch.delenv("UVM_HOME", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "switch", "-qc", "candidate")
    storage.create_managed_project(repo, "delivery")
    task = storage.create_managed_task(repo, "delivery", "check", title="交付验证")
    storage.create_managed_task(repo, "delivery", "draft", title="草稿")
    root = storage.create_managed_project(repo, "history")
    storage.create_managed_project(repo, "legacy", parent_id="history")
    historical = storage.create_managed_task(repo, "legacy", "pending", title="历史待验收")
    assert root in historical.parents
    _set_state(task, status="pending_acceptance", nodes={"check": "completed"})
    _set_state(historical, status="pending_acceptance")
    (repo / ".gitignore").write_text(
        ".verilantern/local/\n**/.vl-*.lock\n**/delivery-receipt.json\n**/delivery-receipt.md\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests/test_fixture.py").write_text(
        "import pytest\n\n"
        "def test_pass():\n    assert True\n\n"
        "@pytest.mark.skip(reason='UVM unavailable')\n"
        "def test_skip():\n    pass\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "登记测试工程")
    return repo, task, historical


def _run(repo, **kwargs):
    return verification.execute_pytest_run(
        repo, "delivery", "check", targets=["tests/test_fixture.py"], **kwargs,
    )


def _build(repo, **kwargs):
    return delivery_receipt.build_delivery_receipt(repo, "delivery", task_id="check", **kwargs)


def _append(repo, **kwargs):
    return review_protocol.append_review_event(repo, "delivery", "check", reviewer="测试审核", **kwargs)


def test_collects_verified_runs_reviews_and_publication(repo_tasks, tmp_path):
    repo, task_dir, _ = repo_tasks
    head = _git(repo, "rev-parse", "HEAD")
    run = _run(repo, receipt_path=task_dir / "evidence/verification-receipt.json")
    lifecycle.collect_evidence(repo, "delivery", "check", execution_receipt=run["receipt_path"])
    assert _build(repo)["objective_facts"]["git"]["frozen_source_commit"] == head
    first = _append(
        repo, verdict="change_requested",
        findings=[{"finding_id": "major", "severity": "major", "summary": "补证据"},
                  {"finding_id": "minor", "severity": "minor", "summary": "补说明"}],
    )
    assert first["review_round"] == 1
    _append(
        repo, verdict="approve_with_limitations", limitations=["暂未验证实机"],
        resolutions=[{"finding_id": "major", "resolved_in_commit": head, "verified_by": "测试审核"}],
    )
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "-q", "--bare")
    _git(repo, "remote", "add", "origin", str(remote))
    published = publication.publish_candidate_branch(
        repo, project_id="delivery", task_id="check", authorized=True, write_evidence=True,
        frozen_source_commit=head, allow_dirty_delivery=True,
    )
    assert published["publication_verified"], published

    facts = _build(repo)["objective_facts"]
    assert facts["project"]["total_tasks"] == 2
    assert facts["git"]["candidate_commit"] == facts["git"]["frozen_source_commit"] == head
    assert facts["publication"]["remote_sha"] == head
    assert facts["publication"]["branch"] == "candidate"
    assert facts["publication"]["status"] == "published"
    assert facts["publication"]["publication_verified"] is True
    assert facts["publication"]["publication_provenance"] == "local_journal_verified"
    assert facts["git"]["frozen_source_binding"] == "verified"
    task, = facts["tasks"]
    assert task["review"] == {
        "verdict": "approve_with_limitations", "reviewer": "测试审核", "review_round": 2,
        "history_status": "complete", "open_blocking_count": 0, "open_findings_count": 1,
        "resolved_findings_count": 1, "limitations": ["暂未验证实机"],
    }
    result, = task["verification_runs"]
    assert result["receipt_path"] == run["receipt_path"]
    assert result["runner_kind"] == "pytest" and result["tier"] == "L2_targeted"
    assert result["python_version"] and result["system"]
    assert [result[key] for key in ("passed", "failed", "errors", "skipped", "total")] == [1, 0, 0, 1, 2]
    assert result["uvm_home_configured"] is False and result["uvm_skipped_warning"] is True
    assert result["trust_level"] == "local_ledger_verified"
    assert result["trusted_as_engine_executed"] is True
    (repo / f".verilantern/local/verification-runs/{result['run_id']}.json").unlink()
    portable = _build(repo)
    assert portable["delivery_status"] == "incomplete"
    result, = portable["objective_facts"]["tasks"][0]["verification_runs"]
    assert result["trust_level"] == "unverified_portable_claim"
    assert result["trusted_as_engine_executed"] is False
    assert (result["passed"], result["skipped"]) == (1, 1)


def test_tracked_publication_claim_cannot_verify_itself(repo_tasks):
    repo, task_dir, _ = repo_tasks
    head = _git(repo, "rev-parse", "HEAD")
    claim = {
        "project_id": "delivery", "task_id": "check", "status": "published", "branch": "candidate",
        "local_sha": head, "remote_sha": head, "publication_verified": True,
    }
    evidence = task_dir / "evidence/publication.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    storage.write_doc(evidence, claim)
    journal = repo / ".verilantern/local/publications/delivery.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    storage.write_doc(journal, {**claim, "attempts": [claim]})
    _git(repo, "add", "-f", "--", str(evidence), str(journal))
    _git(repo, "commit", "-qm", "登记候选发布声明")
    facts = _build(repo)["objective_facts"]["publication"]
    assert facts["publication_provenance"] == "recorded_claim_unverified"
    assert facts["publication_verified"] is False
    assert facts["remote_sha"] is None
    assert facts["recorded_remote_sha"] == head
    assert facts["claimed_publication_verified"] is True


def test_frozen_source_requires_ancestry_and_matching_run(repo_tasks):
    repo, task_dir, _ = repo_tasks
    ancestor = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-qc", "unrelated")
    _git(repo, "commit", "--allow-empty", "-qm", "独立提交")
    unrelated = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "candidate")
    _git(repo, "commit", "--allow-empty", "-qm", "冻结候选源码")
    head = _git(repo, "rev-parse", "HEAD")
    run = _run(repo, receipt_path=task_dir / "evidence/verification-receipt.json")
    lifecycle.collect_evidence(repo, "delivery", "check", execution_receipt=run["receipt_path"])
    assert _build(repo, frozen_source_commit=head)["delivery_status"] == "ready_for_review"
    for wrong in (ancestor, unrelated, head[:12]):
        receipt = _build(repo, frozen_source_commit=wrong)
        assert receipt["objective_facts"]["git"]["frozen_source_binding"] == "mismatch"
        assert receipt["delivery_status"] == "blocked"

    storage.write_doc(task_dir / "evidence/publication.json", {"frozen_source_commit": ancestor})
    receipt = _build(repo)
    assert receipt["objective_facts"]["git"]["frozen_source_binding"] == "mismatch"
    assert receipt["delivery_status"] == "blocked"


def test_missing_and_partial_budget(repo_tasks):
    repo, _, _ = repo_tasks
    missing = _build(repo)["objective_facts"]["budget"]
    for usage in (missing["project_usage"], missing["task_usage"]):
        assert usage["calls"] == usage["total_tokens"] == usage["cost_usd"] == "unknown"
        assert "known_total_tokens" not in usage and "known_cost_usd" not in usage
    budget.set_budget_limits(repo, "delivery", project_limits={"max_agent_calls": 5})
    budget.record_usage(repo, "delivery", "check", role="implementation", backend="external")
    budget.record_usage(
        repo, "delivery", "check", role="review", backend="external", raw_usage={"total_tokens": 0, "cost_usd": 0},
    )
    recorded = _build(repo)["objective_facts"]["budget"]
    assert recorded["project_limits"] == {"max_agent_calls": 5}
    for usage in (recorded["project_usage"], recorded["task_usage"]):
        assert usage["calls"] == 2
        assert usage["total_tokens"] == usage["cost_usd"] == "partial"
        assert usage["known_total_tokens"] == usage["known_cost_usd"] == 0


def test_failed_execution_blocks_delivery(repo_tasks):
    repo, _, _ = repo_tasks
    path = repo / "tests/test_fixture.py"
    path.write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "登记失败测试")
    _run(repo)
    receipt = _build(repo)
    result, = receipt["objective_facts"]["tasks"][0]["verification_runs"]
    assert (result["passed"], result["failed"], result["skipped"]) == (0, 1, 0)
    assert receipt["delivery_status"] == "blocked"


def test_open_blocking_finding_overrides_passing_run(repo_tasks):
    repo, _, _ = repo_tasks
    assert _build(repo)["delivery_status"] == "incomplete"
    _run(repo)
    assert _build(repo)["delivery_status"] == "ready_for_review"
    _append(repo, verdict="change_requested", findings=[
        {"finding_id": "blocker", "severity": "blocking", "summary": "需要修复"},
    ])
    receipt = _build(repo, semantic_notes={"summary": "可以交付", "delivery_status": "ready_for_review"})
    assert receipt["objective_facts"]["tasks"][0]["review"]["open_blocking_count"] == 1
    assert receipt["delivery_status"] == "blocked"


def test_legacy_review_blockers_and_merged_state(repo_tasks):
    repo, task, _ = repo_tasks
    _set_state(task, status="completed", acceptance={"verdict": "pass"}, integration={"status": "merged"})
    assert _build(repo)["delivery_status"] == "merged"
    evidence = task / "evidence"
    evidence.mkdir(exist_ok=True)
    storage.write_doc(evidence / "review.json", {"verdict": "pass", "open_blocking_count": 1})
    receipt = _build(repo)
    review = receipt["objective_facts"]["tasks"][0]["review"]
    assert review["history_status"] == "unknown" and review["open_blocking_count"] == 1
    assert receipt["delivery_status"] == "blocked"


def test_tampered_execution_does_not_contribute_counts(repo_tasks):
    repo, _, _ = repo_tasks
    run = _run(repo)
    path = repo / run["receipt_path"]
    raw = storage.read_doc(path)
    raw["tests"]["passed"] = 200
    storage.write_doc(path, raw)
    receipt = _build(repo)
    result, = receipt["objective_facts"]["tasks"][0]["verification_runs"]
    assert result["trust_level"] == "tampered"
    assert result["passed"] is None
    assert receipt["delivery_status"] == "blocked"


def test_markdown_header_and_semantic_isolation(repo_tasks):
    repo, _, _ = repo_tasks
    run = _run(repo)
    head = _git(repo, "rev-parse", "HEAD")
    receipt = _build(repo, frozen_source_commit=head, reply_to=23, delivery_id="stage-b",
                     semantic_notes={"summary": "建议异机重验", "next_actions": ["核对通过数"]})
    without_notes = _build(repo, frozen_source_commit=head, reply_to=23, delivery_id="stage-b")
    facts = receipt["objective_facts"]
    assert facts["origin"] == "engine_derived"
    assert facts == without_notes["objective_facts"]
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert receipt["content_sha256"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert receipt["semantic_analysis"]["origin"] == "agent_or_human_supplied"
    markdown = delivery_receipt.render_delivery_markdown(receipt)
    assert markdown.startswith("```yaml\n")
    header = storage.parse_doc_bytes(markdown.split("```", 2)[1][len("yaml\n"):].encode(), ".yaml")
    assert header == {
        "schema_version": 1, "message_type": "DELIVERY", "delivery_id": "stage-b",
        "project_id": "delivery", "task_id": "check", "candidate_commit": head,
        "frozen_source_commit": head, "branch": "candidate", "remote_sha": None, "status": "ready_for_review",
        "reply_to": 23, "objective_sha256": receipt["content_sha256"],
    }
    parsed = handoff._extract_structured_message(markdown, comment_id=24, is_body=False, author="agent", created_at=None)
    assert parsed["raw_header"] == header
    assert "建议异机重验" not in markdown.split("### 语义分析", 1)[0]
    assert "建议异机重验" in markdown and "核对通过数" in markdown
    assert f"]({run['receipt_path']})" in markdown and len(markdown) < 3000
    assert "### 语义分析" not in delivery_receipt.render_delivery_markdown(without_notes)


def test_write_paths_repeatability_and_preserved_history(repo_tasks):
    repo, task, historical = repo_tasks
    before = (historical / "state.json").read_bytes()
    written = delivery_receipt.write_delivery_receipt(repo, "delivery", task_id="check", semantic_notes="预览")
    assert written["json_path"] == task / "evidence/delivery-receipt.json"
    assert written["markdown_path"] == task / "evidence/delivery-receipt.md"
    assert storage.read_doc(written["json_path"]) == written["receipt"]
    assert written["markdown_path"].read_text(encoding="utf-8") == written["markdown"]
    json_bytes = written["json_path"].read_bytes()
    assert delivery_receipt.write_delivery_receipt(repo, "delivery", task_id="check", semantic_notes="预览") == written
    assert written["json_path"].read_bytes() == json_bytes
    assert written["receipt"]["objective_facts"]["preserved_pending_acceptance"] == [
        {"project_id": "legacy", "task_id": "pending", "status": "pending_acceptance", "read_only": True},
    ]
    project = delivery_receipt.write_delivery_receipt(repo, "delivery", write_markdown=False)
    assert project["json_path"] == task.parents[1] / "evidence/delivery-receipt.json"
    assert project["markdown_path"] is project["markdown"] is None
    assert not project["json_path"].with_suffix(".md").exists()
    assert (historical / "state.json").read_bytes() == before


def test_sibling_task_reuses_same_project_l3_receipt(repo_tasks):
    repo, _, _ = repo_tasks
    peer = storage.create_managed_task(repo, "delivery", "peer", title="同项目兄弟任务")
    _set_state(peer, status="pending_acceptance", nodes={"check": "completed"})
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "新增同项目兄弟任务")
    l3_run = verification.execute_pytest_run(
        repo, "delivery", "check", targets=["tests"], tier="L3_full", require_clean_source=True,
    )
    lifecycle.collect_evidence(repo, "delivery", "check", execution_receipt=l3_run["receipt_path"])
    lifecycle.collect_evidence(repo, "delivery", "peer", execution_receipt=l3_run["receipt_path"])
    receipt = delivery_receipt.build_delivery_receipt(repo, "delivery", task_id="peer")
    task_facts, = receipt["objective_facts"]["tasks"]
    run_info, = task_facts["verification_runs"]
    assert run_info["trust_level"] == review_protocol.TRUST_LOCAL_LEDGER_VERIFIED
    assert run_info["trusted_as_engine_executed"] is True
    assert run_info["tier"] == "L3_full"
    assert run_info["passed"] == 1
    assert receipt["delivery_status"] == "ready_for_review"
