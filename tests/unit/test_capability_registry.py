"""覆盖能力关联、证据门禁与索引一致性。"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess

import pytest

from verilantern.core import capability_registry as registry
from verilantern.core import lifecycle, review_protocol, storage, verification


@pytest.fixture
def repo(tmp_path):
    for args in (("init", "-q"), ("config", "user.name", "Test"),
                 ("config", "user.email", "test@example.invalid")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    storage.create_managed_project(tmp_path, "root")
    storage.create_managed_project(tmp_path, "nested", parent_id="root")
    return tmp_path


def _commit(repo):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "冻结候选输入"], cwd=repo, check=True)


def _task(repo, name, project="nested", **fields):
    task = storage.create_managed_task(repo, project, name, title=name)
    path = task / "task.yaml"
    storage.write_doc(path, {**storage.read_doc(path), **fields})
    return task


def _definition(cid, **fields):
    return {"id": cid, "title": cid, "domain": "core", "summary": "索引证据", **fields}


def _define(repo, *definitions):
    storage.write_doc(repo / registry.CAPABILITIES_DEF_REL,
                      {"schema_version": 1, "capabilities": list(definitions)})


def _by_id(result):
    return {cap["id"]: cap for cap in result["capabilities"]}


def _state(task, **fields):
    path = task / "state.json"
    storage.write_doc(path, {**storage.read_doc(path), **fields})


def test_discovery_merges_many_to_many_task_scopes_and_query_filters(repo):
    (repo / "impl.py").touch()
    (repo / "contract.md").touch()
    first = _task(repo, "one", capability_id="core/index", capability_ids=["software/query", "core/index"],
                  implementation_files=["impl.py"], interface_files=["contract.md"])
    _task(repo, "two", project="root", capability_ids=["another"], implementation_files=["impl.py"])
    _state(first, status="completed")
    assert set(_by_id(registry.build_capability_index(repo))) == {"core/index", "software/query", "another"}
    _define(repo, _definition("core/index", entry_points=["verilantern lookup"],
                              tasks=["root/two", "nested/one"], depends_on=["software/query"]),
            _definition("planned", domain="delivery"))

    result = registry.rebuild_capability_index(repo)
    caps = _by_id(result)
    cap = caps["core/index"]
    assert cap["tasks"] == ["nested/one", "root/two"]
    assert cap["implementation_files"] == ["impl.py"]
    assert cap["interface_files"] == ["contract.md"]
    assert cap["dimensions"]["source"] == "present"
    assert cap["dimensions"]["interface"] == "declared"
    assert cap["readiness"] == "unknown"
    assert caps["software/query"]["tasks"] == ["nested/one"]
    assert caps["another"]["tasks"] == ["root/two"]
    assert caps["planned"]["readiness"] == "planned"
    assert registry.load_capability_definitions(repo)["issues"] == []

    for criteria, expected in (
        ({"capability_id": "core/index"}, {"core/index"}),
        ({"domain": "delivery"}, {"planned"}),
        ({"task_ref": "nested/one"}, {"core/index", "software/query"}),
        ({"readiness": "planned", "domain": "delivery"}, {"planned"}),
        ({"search": "VERILANTERN LOOKUP"}, {"core/index"}),
    ):
        assert set(_by_id(registry.query_capabilities(repo, **criteria))) == expected
    query = registry.query_capabilities(repo, capability_id="core/index", use_index=False)
    formatted = registry.format_capability_text(query)
    assert "能力 1 项" in formatted
    assert "core/index\tcore\tunknown\tmissing\tnested/one,root/two" in formatted


def test_discovery_ignores_posix_project_lock_file(repo):
    task = _task(repo, "one", project="root", capability_id="core/root")
    projects = task.parent.parent / "projects"
    (projects / ".vl-managed-nested.lock").touch()
    index = registry.build_capability_index(repo)
    assert index["issues"] == []
    assert _by_id(index)["core/root"]["tasks"] == ["root/one"]


def test_query_and_refresh_reject_unattested_verified_cache(repo):
    _task(repo, "one", capability_id="core/index")
    genuine = registry.rebuild_capability_index(repo)
    assert registry.query_capabilities(repo)["cache_valid"] is True
    forged = {key: value for key, value in genuine.items() if key not in {"source_fingerprint", "written"}}
    forged["capabilities"][0]["readiness"] = "verified"
    forged["source_fingerprint"] = registry._digest(forged)
    path = repo / registry.CAPABILITIES_INDEX_REL
    storage.write_text(path, registry._canonical(forged))
    assert registry._read_index(repo)[1] is None
    query = registry.query_capabilities(repo, readiness="verified")
    assert query["capabilities"] == []
    assert query["cache_valid"] is False and query["cache_revalidated"] is True

    attestation = repo / registry._CACHE_ATTESTATION_REL
    storage.write_doc(attestation, registry._cache_attestation(forged, path.read_bytes()))
    subprocess.run(["git", "add", "-f", str(attestation)], cwd=repo, check=True)
    assert registry.query_capabilities(repo, readiness="verified")["capabilities"] == []
    refreshed = registry.refresh_capability_index(repo, affected_tasks=[])
    assert _by_id(refreshed)["core/index"]["readiness"] != "verified"


def test_query_revalidates_attested_cache_after_task_changes(repo):
    task = _task(repo, "one", capability_id="core/index")
    registry.rebuild_capability_index(repo)
    assert registry.query_capabilities(repo)["source"] == "index"
    _state(task, status="pending_acceptance")
    query = registry.query_capabilities(repo)
    assert query["source"] == "live"
    assert query["cache_valid"] is False and query["cache_revalidated"] is True


def test_cache_is_byte_stable_and_incremental_matches_full(repo, monkeypatch):
    first = _task(repo, "one", capability_id="core/one", implementation_files=["missing.py"])
    _task(repo, "two", capability_id="core/two")
    path = repo / registry.CAPABILITIES_INDEX_REL
    first_run = registry.rebuild_capability_index(repo)
    assert first_run["written"] is True
    raw = path.read_bytes()
    assert registry.rebuild_capability_index(repo)["written"] is False
    assert path.read_bytes() == raw
    assert b"generated_at" not in raw

    _state(first, status="pending_acceptance")
    original = registry._task_evidence
    observed = []

    def capture(root, ref, *args):
        observed.append(ref)
        return original(root, ref, *args)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "_task_evidence", capture)
        refreshed = registry.refresh_capability_index(repo, affected_tasks=[("nested", "one")])
    assert observed == ["nested/one"]
    assert {key: value for key, value in refreshed.items() if key != "written"} == registry.build_capability_index(repo)
    assert registry.refresh_capability_index(repo, affected_tasks=[("nested", "one")])["written"] is False
    assert registry.check_capability_registry(repo)["stale"] is False


def test_check_reports_missing_corrupt_stale_and_dangling_inputs(repo):
    task = _task(repo, "one", capability_id="core/index",
                 implementation_files=["does-not-exist", "../unsafe"])
    _define(repo, _definition("core/index", tasks=["nested/absent"], depends_on=["core/absent"]),
            _definition("core/index"))
    report = registry.check_capability_registry(repo)
    assert report["stale"] is True
    assert report["healthy"] is False
    assert report["readiness_counts"] == {"blocked": 1}
    assert {issue["code"] for issue in report["issues"]} >= {
        "missing_index", "duplicate_capability_id", "dangling_task_ref",
        "dangling_capability_ref", "missing_path", "invalid_path",
    }
    path = repo / registry.CAPABILITIES_INDEX_REL
    assert not path.exists()
    registry.rebuild_capability_index(repo, write=False)
    assert not path.exists()
    registry.rebuild_capability_index(repo)
    assert registry.check_capability_registry(repo)["stale"] is False
    _state(task, status="completed")
    assert "stale_index" in {item["code"] for item in registry.check_capability_registry(repo)["issues"]}
    path.write_text("{", encoding="utf-8")
    assert "corrupted_index" in {item["code"] for item in registry.check_capability_registry(repo)["issues"]}
    assert registry.refresh_capability_index(repo, affected_tasks=[])["written"] is True
    assert registry.check_capability_registry(repo)["stale"] is False


def test_absent_optional_definition_and_empty_registry_check_cleanly(repo):
    assert registry.load_capability_definitions(repo)["capabilities"] == []
    assert registry.check_capability_registry(repo) == {
        "healthy": True, "stale": False, "issues": [], "capability_count": 0, "readiness_counts": {},
    }


def _candidate(repo, body):
    (repo / "impl.py").write_text("VALUE = 1\n", encoding="utf-8")
    test_file = "test_candidate.py"
    (repo / test_file).write_text(body, encoding="utf-8")
    task = _task(repo, "proof", capability_id="core/proof",
                 implementation_files=["impl.py"], test_files=[test_file])
    _commit(repo)
    return task, test_file


def _run(repo, test_file):
    return verification.execute_pytest_run(
        repo, "nested", "proof", targets=[test_file], tier="L2_targeted", require_clean_source=True,
    )


@pytest.mark.parametrize(("body", "coverage", "readiness"), [
    ("import pytest\n\ndef test_skip():\n    pytest.skip('fixture')\n", "skipped_only", "partial"),
    ("def test_fail():\n    assert False\n", "failed", "blocked"),
])
def test_nonpassing_engine_receipts(repo, body, coverage, readiness):
    task, test_file = _candidate(repo, body)
    run = _run(repo, test_file)
    evidence = task / "evidence"
    evidence.mkdir(exist_ok=True)
    # 生命周期验收不收录失败及全跳过的运行，直接构造其证据索引。
    receipt = repo / run["receipt_path"]
    storage.write_doc(evidence / "collected.json", {
        "git": run["receipt"]["start_git"], "tests": {"execution_receipts": [
            {"path": run["receipt_path"], "sha256": lifecycle._sha_file(receipt)},
        ]},
    })
    cap = _by_id(registry.build_capability_index(repo))["core/proof"]
    assert cap["dimensions"]["test_coverage"] == coverage
    assert cap["readiness"] == readiness
    assert bool(cap["dimensions"]["environment"]["skipped_notes"]) == (coverage == "skipped_only")


@pytest.mark.parametrize("review_kind", ["legacy", "history"])
def test_verified_receipt_binding_portability_and_drift(repo, review_kind):
    task, test_file = _candidate(repo, "def test_pass():\n    assert True\n")
    run = _run(repo, test_file)
    lifecycle.collect_evidence(repo, "nested", "proof", execution_receipt=run["receipt_path"])
    review_args = {"reviewer": "reviewer", "evidence_refs": ["evidence/collected.json"]}
    if review_kind == "history":
        review_protocol.append_review_event(repo, "nested", "proof", verdict="approve_with_limitations",
                                            limitations=["仅覆盖当前环境"], **review_args)
    else:
        lifecycle.record_review_receipt(repo, "nested", "proof", verdict="approve", **review_args)
    index = registry.rebuild_capability_index(repo)
    cap = _by_id(index)["core/proof"]
    assert cap["readiness"] == "verified", cap
    assert cap["dimensions"]["version_binding"] == "bound"
    assert cap["dimensions"]["freshness"] == "fresh"
    assert cap["dimensions"]["test_coverage"] == "verified_single_env"
    assert cap["dimensions"]["environment"]["verified_os"] == ["windows" if os.name == "nt" else "posix"]
    assert registry.rebuild_capability_index(repo)["written"] is False

    ledger = review_protocol._ledger_path(repo, run["receipt"]["run_id"])
    ledger_bytes = ledger.read_bytes()
    ledger.unlink()
    portable = _by_id(registry.refresh_capability_index(repo, affected_tasks=[]))["core/proof"]
    assert portable["dimensions"]["test_coverage"] == "unverified_portable"
    assert portable["readiness"] == "partial"
    ledger.write_bytes(ledger_bytes)

    (repo / "impl.py").write_text("VALUE = 2\n", encoding="utf-8")
    stale = _by_id(registry.refresh_capability_index(repo, affected_tasks=[]))["core/proof"]
    assert stale["dimensions"]["freshness"] == "stale"
    assert stale["dimensions"]["source"] == "drifted"
    assert stale["readiness"] == "stale"


def test_target_files_parse_as_python_310():
    for path in (Path(registry.__file__), Path(__file__)):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 10))


def test_dual_environment_and_review_blocking(repo, monkeypatch):
    task, test_file = _candidate(repo, "def test_pass():\n    assert True\n")
    original = verification._probe_environment
    receipts = []
    for os_name in ("nt", "posix"):
        # 两次执行均产生真实产物和账本，仅模拟环境探针的操作系统字段。
        with monkeypatch.context() as patch:
            def environment(*args, **kwargs):
                return {**original(*args, **kwargs), "os_name": os_name}

            patch.setattr(verification, "_probe_environment", environment)
            receipts.append(_run(repo, test_file)["receipt_path"])
    lifecycle.collect_evidence(repo, "nested", "proof", execution_receipt=receipts)
    review_protocol.append_review_event(repo, "nested", "proof", reviewer="reviewer", verdict="pass",
                                        evidence_refs=["evidence/collected.json"])
    storage.write_doc(task / "evidence" / "publication.json", {"publication_verified": True})
    cap = _by_id(registry.rebuild_capability_index(repo))["core/proof"]
    assert cap["dimensions"]["test_coverage"] == "verified_dual_env"
    assert cap["dimensions"]["environment"]["verified_os"] == ["posix", "windows"]
    assert cap["dimensions"]["integration"] == "published"
    assert cap["readiness"] == "verified"

    review_protocol.append_review_event(repo, "nested", "proof", reviewer="reviewer", verdict="change_requested")
    cap = _by_id(registry.refresh_capability_index(repo, affected_tasks=[("nested", "proof")]))["core/proof"]
    assert cap["dimensions"]["review"] == "change_requested"
    assert cap["readiness"] == "blocked"
