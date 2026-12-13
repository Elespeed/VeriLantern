"""验证审核事件重放、回执恢复和跨机器信任边界。"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from zipfile import ZipFile

import pytest

from verilantern.core import review_protocol as protocol, storage


@pytest.fixture
def task(tmp_path):
    repo = tmp_path.resolve()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    project = storage.create_managed_project(repo, "project")
    task_dir = project / "tasks" / "task"
    (task_dir / "evidence").mkdir(parents=True)
    (repo / "source.txt").write_text("candidate", encoding="utf-8")
    (repo / ".gitignore").write_text("**/.vl-*.lock\n", encoding="utf-8")
    for args in (
        ["add", "."],
        ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "candidate"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    return repo, task_dir / "evidence"


def _append(repo, **kwargs):
    return protocol.append_review_event(repo, "project", "task", reviewer="审核人", **kwargs)


def _history(repo):
    return protocol.read_review_history(repo, "project", "task")


def test_rounds_are_append_only_and_summary_is_derived(task):
    repo, evidence = task
    (evidence / "notes.txt").write_bytes(b"notes")
    first = _append(repo, verdict="change_requested", event_id="round-one",
                    findings=[dict(finding_id="minor-1", severity="minor", summary="改善诊断")])
    history = evidence / protocol.REVIEW_HISTORY_FILENAME
    prefix = history.read_bytes()
    second = _append(repo, verdict="approve_with_limitations", limitations=["暂未验证实机"],
                     evidence_refs=["evidence/notes.txt"], summary="通过仿真")

    state = _history(repo)
    derived = state["summary"]
    assert history.read_bytes().startswith(prefix)
    assert [first, second] == state["events"]
    assert derived == storage.read_doc(evidence / "review.json")
    assert derived == protocol.derive_review_summary([first, second], project_id="project", task_id="task")
    assert derived["review_round"] == 2
    assert derived["history_status"] == "complete"
    assert derived["protocol"] == "review_history_v1"
    assert derived["verdict"] == "approve_with_limitations"
    assert derived["summary"] == "通过仿真"
    assert derived["limitations"] == ["暂未验证实机"]
    assert derived["evidence_sha256"] == {"evidence/notes.txt": hashlib.sha256(b"notes").hexdigest()}
    assert derived["git"]["source_clean"] is True
    assert derived["git"]["candidate_commit"]

    with pytest.raises(ValueError, match="event_id"):
        _append(repo, verdict="fail", event_id="round-one")
    with pytest.raises(ValueError, match="finding_id"):
        _append(repo, verdict="fail", findings=[first["findings"][0]])
    with pytest.raises(ValueError, match="finding_id"):
        new_finding = dict(first["findings"][0], finding_id="minor-2")
        _append(repo, verdict="fail", findings=[new_finding, new_finding])
    with pytest.raises(ValueError, match="review_round|轮次"):
        _append(repo, verdict="fail", review_round=2)
    with pytest.raises(ValueError, match="不存在"):
        _append(repo, verdict="fail", evidence_refs=["evidence/missing.txt"])
    with pytest.raises(ValueError, match="路径"):
        _append(repo, verdict="fail", evidence_refs=["../source.txt"])
    assert _history(repo) == state


@pytest.mark.parametrize("approval", ["pass", "approve_with_limitations"])
def test_resolving_a_blocker_preserves_review_snapshot(task, approval):
    repo, evidence = task
    first = _append(repo, verdict="change_requested", findings=[
        dict(finding_id="bug", severity="major", summary="回归失败"),
        dict(finding_id="note", severity="minor", summary="可读性"),
    ])
    with pytest.raises(ValueError, match="blocking/major"):
        _append(repo, verdict=approval)
    with pytest.raises(ValueError, match="finding_id"):
        protocol.resolve_review_finding(repo, "project", "task", finding_id="unknown", verified_by="复核人")
    assert _history(repo)["summary"]["open_blocking_count"] == 1
    (evidence / "fix.txt").write_bytes(b"retest")
    event = protocol.resolve_review_finding(
        repo, "project", "task", finding_id="bug", status="resolved",
        resolved_in_commit=first["git"]["candidate_commit"],
        resolution_evidence=["evidence/fix.txt"], verified_by="复核人", notes="重验通过",
    )
    summary = _history(repo)["summary"]
    assert summary["git"] == first["git"]
    assert summary["reviewer"] == first["reviewer"]
    assert summary["verdict"] == first["verdict"]
    assert summary["latest_event_id"] == event["event_id"]
    assert summary["open_blocking_count"] == 0
    assert [item["finding_id"] for item in summary["open_findings"]] == ["note"]
    assert summary["resolved_findings"][0]["verified_by"] == "复核人"
    assert summary["resolved_findings"][0]["resolved_in_commit"] == first["git"]["candidate_commit"]
    assert summary["evidence_sha256"]["evidence/fix.txt"] == hashlib.sha256(b"retest").hexdigest()
    _append(repo, verdict=approval, resolutions=[dict(finding_id="note", status="waived", verified_by="复核人")])
    assert _history(repo)["summary"]["verdict"] == approval
    assert _history(repo)["summary"]["open_findings"] == []


def test_rebuild_repairs_derived_summary_only(task):
    repo, evidence = task
    _append(repo, verdict="fail")
    path = evidence / "review.json"
    expected = path.read_bytes()
    history = evidence / protocol.REVIEW_HISTORY_FILENAME
    authoritative = history.read_bytes()
    path.write_bytes(b'{"verdict": "pass"}')
    read_only = protocol.rebuild_review_summary(repo, "project", "task", write=False)
    assert not read_only["consistent"] and not read_only["written"]
    assert path.read_bytes() != expected
    rebuilt = protocol.rebuild_review_summary(repo, "project", "task")
    assert not rebuilt["consistent"] and rebuilt["written"]
    assert path.read_bytes() == expected
    assert history.read_bytes() == authoritative
    assert protocol.rebuild_review_summary(repo, "project", "task")["consistent"]


def test_legacy_summary_remains_read_only(task):
    repo, evidence = task
    summary = evidence / "review.json"
    legacy = {"schema_version": 1, "reviewer": "R3", "verdict": "approve"}
    storage.write_doc(summary, legacy)
    original = summary.read_bytes()
    assert _history(repo) == {"events": [], "summary": legacy, "history_status": "unknown", "legacy_only": True}
    assert not protocol.rebuild_review_summary(repo, "project", "task")["written"]
    with pytest.raises(ValueError, match="只读"):
        _append(repo, verdict="fail")
    assert summary.read_bytes() == original
    assert not (evidence / protocol.REVIEW_HISTORY_FILENAME).exists()


@pytest.mark.parametrize("corruption", [b"broken\n", b"\n", b'{"schema_version":1}\n', b"\xff"])
def test_invalid_history_is_rejected(task, corruption):
    repo, evidence = task
    _append(repo, verdict="fail")
    history = evidence / protocol.REVIEW_HISTORY_FILENAME
    history.write_bytes(history.read_bytes() + corruption)
    with pytest.raises(ValueError):
        _history(repo)
    with pytest.raises(ValueError):
        protocol.rebuild_review_summary(repo, "project", "task")


def test_concurrent_rounds_receive_distinct_ids_and_rounds(task):
    repo, _ = task
    with ThreadPoolExecutor(max_workers=4) as pool:
        events = list(pool.map(lambda _: _append(repo, verdict="fail"), range(8)))
    assert len({event["event_id"] for event in events}) == 8
    assert [event["review_round"] for event in _history(repo)["events"]] == list(range(1, 9))


@pytest.fixture
def receipt_data(tmp_path):
    repo = tmp_path.resolve()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    receipt_path = repo / "receipt.json"
    (repo / "log.txt").write_bytes(b"passed")
    receipt = {
        "schema_version": 1, "kind": "verification_run", "run_id": "fresh",
        "evidence_origin": "engine_executed", "all_passed": True,
        "start_git": {"candidate_commit": "a" * 40, "source_snapshot_sha256": "b" * 64},
        "artifacts": {"log": {"path": "log.txt", "sha256": hashlib.sha256(b"passed").hexdigest()}},
    }
    storage.write_doc(receipt_path, receipt)
    return repo, receipt_path, receipt


def test_local_missing_and_imported_trust(receipt_data):
    repo, path, receipt = receipt_data
    local = protocol.evaluate_receipt_trust(repo, path, receipt, local_ledger_verified=True)
    assert local["trust_level"] == protocol.TRUST_LOCAL_LEDGER_VERIFIED
    assert local["trusted_as_engine_executed"]
    portable = protocol.evaluate_receipt_trust(
        repo, path, receipt, local_ledger_verified=False, local_ledger_errors=["local_ledger_missing"],
    )
    assert portable["trust_level"] == protocol.TRUST_UNVERIFIED_PORTABLE_CLAIM
    assert not portable["trusted_as_engine_executed"]
    assert portable["reverification_required"] and not portable["local_ledger_present"]
    assert portable["claimed_origin"] == "engine_executed"
    imported = protocol.evaluate_receipt_trust(
        repo, path, dict(receipt, evidence_origin="imported_unverified"), local_ledger_verified=False,
    )
    assert imported["trust_level"] == protocol.TRUST_IMPORTED_UNVERIFIED
    assert not imported["trusted_as_engine_executed"]


def test_git_supplied_ledger_is_rejected_in_index_and_fresh_clone(receipt_data, tmp_path):
    repo, path, receipt = receipt_data
    receipt["runner_kind"] = "pytest"
    storage.write_doc(path, receipt)
    receipt_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    record = protocol.verification._record_local_run_ledger
    record(repo, path.name, receipt_sha, receipt)
    ledger_rel = ".verilantern/local/verification-runs/fresh.json"
    ledger_path = repo / ledger_rel
    ledger = storage.read_doc(ledger_path)
    from verilantern.core import policy as vl_policy
    assert ledger["repo_common_dir_sha256"] == hashlib.sha256(
        vl_policy._path_identity((repo / ".git").resolve()).encode("utf-8")
    ).hexdigest()
    del ledger["repo_common_dir_sha256"]
    storage.write_doc(ledger_path, ledger)
    (repo / ".gitignore").write_text(".verilantern/local/\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", ledger_rel], cwd=repo, check=True)

    def assert_rejected(target):
        with pytest.raises(ValueError, match="检测到受 Git 跟踪或暂存的伪造本地运行账本"):
            protocol.verification.verify_execution_receipt(target, path.name, require_local_ledger=False)
        for verified in (False, True):
            trust = protocol.evaluate_receipt_trust(
                target, target / path.name, receipt, local_ledger_verified=verified,
            )
            assert trust["trust_level"] == protocol.TRUST_TAMPERED
            assert trust["reason"] == "git_supplied_ledger_rejected"
            assert trust["local_ledger_verified"] is False
            assert trust["trusted_as_engine_executed"] is False

    assert_rejected(repo)
    with pytest.raises(ValueError, match="检测到受 Git 跟踪或暂存的伪造本地运行账本"):
        record(repo, path.name, receipt_sha, receipt)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "candidate"],
        cwd=repo, check=True,
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], cwd=repo, check=True)
    assert_rejected(clone)
    subprocess.run(["git", "rm", "--cached", ledger_rel], cwd=clone, check=True)
    assert_rejected(clone)


def test_untracked_ledger_copied_from_another_clone_is_rejected(receipt_data, tmp_path):
    repo, path, receipt = receipt_data
    receipt["runner_kind"] = "pytest"
    storage.write_doc(path, receipt)
    protocol.verification._record_local_run_ledger(repo, path.name, hashlib.sha256(path.read_bytes()).hexdigest(), receipt)
    copied = tmp_path / "other-clone"
    copied.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=copied, check=True)
    (copied / path.name).write_bytes(path.read_bytes())
    rel = ".verilantern/local/verification-runs/fresh.json"
    (copied / rel).parent.mkdir(parents=True)
    (copied / rel).write_bytes((repo / rel).read_bytes())
    with pytest.raises(ValueError, match="运行回执与本地引擎运行账本不符"):
        protocol.verification.verify_execution_receipt(copied, path.name)


@pytest.mark.parametrize("flags", [
    {"local_ledger_errors": ["ledger hash mismatch"]}, {"artifacts_verified": False},
    {"git_binding_verified": False},
])
def test_failed_verification_is_tampered(receipt_data, flags):
    verdict = protocol.evaluate_receipt_trust(*receipt_data, local_ledger_verified=False, **flags)
    assert verdict["trust_level"] == protocol.TRUST_TAMPERED
    assert not verdict["trusted_as_engine_executed"]


@pytest.mark.parametrize("failure", [
    None, "allowlist", "workflow", "workflow_content", "event", "status", "conclusion", "run_attempt",
    "artifact_attempt", "artifact_time", "artifact_sha", "artifact_run", "receipt",
])
def test_ci_attestation_requires_independently_matching_receipt(receipt_data, monkeypatch, failure):
    repo, path, receipt = receipt_data
    source = "https://github.com/example/project/actions/runs/123"
    protocol.record_external_attestation(repo, path, proof_kind="ci_workflow_run",
                                         source_ref=source, attested_by="CI", metadata={"run_attempt": 2})
    workflow = ".github/workflows/verilantern-verify.yml"
    candidate = receipt["start_git"]["candidate_commit"]
    run = {"head_sha": candidate, "conclusion": "success", "status": "completed",
           "path": f"{workflow}@candidate", "event": "push", "run_attempt": 2,
           "run_started_at": "2026-01-01T12:00:00Z", "updated_at": "2026-01-01T12:05:00Z"}
    artifact = {"id": 456, "name": "verilantern-receipt", "expired": False,
                "created_at": "2026-01-01T12:02:00Z", "workflow_run": {"id": 123, "head_sha": candidate}}
    if failure == "workflow":
        run["path"] = ".github/workflows/candidate.yml"
    if failure in {"event", "status", "conclusion", "run_attempt"}:
        run[failure] = {"event": "pull_request_target", "status": "in_progress",
                        "conclusion": "failure", "run_attempt": 1}[failure]
    if failure == "artifact_attempt":
        artifact["workflow_run"]["run_attempt"] = 1
    if failure == "artifact_time":
        artifact["created_at"] = "2026-01-01T11:59:00Z"
    if failure == "artifact_sha":
        artifact["workflow_run"]["head_sha"] = "c" * 40
    if failure == "artifact_run":
        artifact["workflow_run"]["id"] = 789

    receipt_bytes = path.read_bytes() + (b" " if failure == "receipt" else b"")
    archive = io.BytesIO()
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("receipt.json", receipt_bytes)

    monkeypatch.setattr(protocol.lifecycle, "_git_run", lambda *args: (0, "git@github.com:example/project.git"))
    prefix = "repos/example/project"
    responses = {
        f"{prefix}/actions/runs/123": run,
        f"{prefix}/actions/runs/123/attempts/2": run,
        f"{prefix}/actions/runs/123/artifacts?name=verilantern-receipt": {"artifacts": [artifact]},
        prefix: {"default_branch": "main"},
        f"{prefix}/contents/{workflow}?ref=main": {"type": "file", "sha": "d" * 40},
        f"{prefix}/contents/{workflow}?ref={candidate}": {
            "type": "file", "sha": ("e" if failure == "workflow_content" else "d") * 40,
        },
    }

    def api(repo_path, endpoint):
        assert repo_path == repo
        if endpoint == f"{prefix}/actions/artifacts/456/zip":
            return archive.getvalue()
        return json.dumps(responses[endpoint]).encode()

    monkeypatch.setattr(protocol, "_gh_api", api)
    allowed = [] if failure == "allowlist" else [workflow]
    proof = protocol.verify_external_attestation(*receipt_data, allowed_workflows=allowed)
    result = protocol.evaluate_receipt_trust(*receipt_data, local_ledger_verified=False, allowed_workflows=allowed)
    if failure is None:
        assert proof["verified"]
        assert result["trust_level"] == protocol.TRUST_EXTERNAL_ATTESTATION_VERIFIED
        assert result["trusted_as_engine_executed"] and not result["local_ledger_present"]
    else:
        assert proof["verified"] is False
        assert proof["reason"] == "untrusted_ci_workflow"
        assert result["trust_level"] == protocol.TRUST_UNVERIFIED_PORTABLE_CLAIM
        assert not result["trusted_as_engine_executed"]


def test_peer_attestation_requires_independent_ledger_and_matching_scope(receipt_data, monkeypatch):
    repo, path, receipt = receipt_data
    receipt.update(project_id="project", task_id="task", runner_kind="pytest",
                   tier="L2_targeted", selected_targets=["tests/scope.py"], command=["pytest", "tests/scope.py"])
    storage.write_doc(path, receipt)
    proof = protocol.record_external_attestation(
        repo, path, proof_kind="peer_reverification", source_ref="peer-run", attested_by="复核人",
    )
    ledger = repo / ".verilantern/local/verification-runs/peer-run.json"
    ledger.parent.mkdir(parents=True)
    storage.write_doc(ledger, {"receipt_path": "peer/receipt.json"})
    peer = {**receipt, "run_id": "peer-run", "passed": True, "local_ledger_verified": True,
            "candidate_commit": receipt["start_git"]["candidate_commit"]}

    def verify(repo_path, receipt_path, **kwargs):
        assert repo_path == repo
        assert receipt_path == "peer/receipt.json"
        assert kwargs["require_local_ledger"]
        assert kwargs["expected_snapshot"] == receipt["start_git"]["source_snapshot_sha256"]
        return peer

    monkeypatch.setattr(protocol.verification, "verify_execution_receipt", verify)
    assert protocol.evaluate_receipt_trust(*receipt_data, local_ledger_verified=False)["trust_level"] == (
        protocol.TRUST_EXTERNAL_ATTESTATION_VERIFIED
    )
    (repo / "attestation.json").unlink()
    inline = protocol.evaluate_receipt_trust(
        repo, path, dict(receipt, external_proof=proof), local_ledger_verified=False,
    )
    assert inline["trust_level"] == protocol.TRUST_EXTERNAL_ATTESTATION_VERIFIED
    storage.write_doc(repo / "attestation.json", proof)
    peer["selected_targets"] = ["tests/other.py"]
    assert protocol.evaluate_receipt_trust(*receipt_data, local_ledger_verified=False)["trust_level"] == (
        protocol.TRUST_UNVERIFIED_PORTABLE_CLAIM
    )


@pytest.mark.parametrize("changed", ["proof", "bytes", "artifact"])
def test_attestation_detects_changes(receipt_data, changed):
    repo, path, receipt = receipt_data
    proof = protocol.record_external_attestation(
        repo, path, proof_kind="peer_reverification", source_ref="another-run", attested_by="复核人",
    )
    assert protocol.evaluate_receipt_trust(*receipt_data, local_ledger_verified=False)["trust_level"] == (
        protocol.TRUST_UNVERIFIED_PORTABLE_CLAIM
    )
    if changed == "proof":
        storage.write_doc(repo / "attestation.json", dict(proof, all_passed=False))
    elif changed == "bytes":
        path.write_bytes(path.read_bytes() + b" ")
    else:
        (repo / "log.txt").write_bytes(b"changed")
    result = protocol.evaluate_receipt_trust(repo, path, receipt, local_ledger_verified=False)
    assert result["trust_level"] == protocol.TRUST_TAMPERED
    assert not result["trusted_as_engine_executed"]
