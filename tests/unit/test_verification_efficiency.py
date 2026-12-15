"""测试 Task 3（verification-efficiency）：廉价预检前置、超时默认值、证据复用/继承与收口简化。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from verilantern import cli, task_cli
from verilantern.core import (
    delivery_receipt,
    lifecycle,
    publication,
    review_protocol,
    state_aggregator,
    storage,
    verification,
)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def test_snapshot_cleanup_preserves_worktree_from_another_host(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "commit", "--allow-empty", "-m", "base")
    _git(repo, "config", "gc.worktreePruneExpire", "now")
    commit = _git(repo, "rev-parse", "HEAD")
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "--detach", str(other), commit)
    hidden = tmp_path / "inaccessible-on-this-host"
    # 模拟另一宿主注册了工作树，但其绝对路径在当前宿主不可见。
    other.rename(hidden)
    try:
        assert "prunable" in _git(repo, "worktree", "list", "--porcelain")
        with verification._isolated_snapshot_worktree(repo, commit) as checkout:
            assert _git(checkout, "rev-parse", "HEAD") == commit
        assert not checkout.exists()
        assert f"worktree {other.as_posix()}" in _git(repo, "worktree", "list", "--porcelain")
    finally:
        hidden.rename(other)


def _setup_two_task_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "eff_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "src").mkdir()
    (repo / "src" / "alpha.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "beta.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_alpha.py").write_text(
        "from src.alpha import a\n\ndef test_a():\n    assert a() == 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_beta.py").write_text(
        "from src.beta import b\n\ndef test_b():\n    assert b() == 2\n",
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.md").write_text("initial\n", encoding="utf-8")

    storage.init_managed(repo)
    storage.create_managed_project(repo, "eff", title="Eff")
    for tid, impl, tf in (("t1", "src/alpha.py", "tests/test_alpha.py"), ("t2", "src/beta.py", "tests/test_beta.py")):
        tdir = storage.create_managed_task(repo, "eff", tid, title=tid, prompt="demo")
        tdoc = storage.read_doc(tdir / "task.yaml")
        tdoc["implementation_files"] = [impl]
        tdoc["test_files"] = [tf]
        storage.write_doc(tdir / "task.yaml", tdoc)
        storage.write_doc(
            tdir / "plan.yaml",
            {
                "schema_version": 1,
                "kind": "documentation-task-plan",
                "task_id": tid,
                "nodes": [{"id": "impl", "depends_on": [], "objective": "impl"}],
            },
        )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_tier_default_timeouts_and_cli_default():
    assert verification.default_timeout_for_tier("l1") == 180.0
    assert verification.default_timeout_for_tier("L1_smoke") == 180.0
    assert verification.default_timeout_for_tier("l2") == 600.0
    assert verification.default_timeout_for_tier("L2_targeted") == 600.0
    assert verification.default_timeout_for_tier("l3") == 1800.0
    assert verification.default_timeout_for_tier("L3_full") == 1800.0

    args = cli._parser().parse_args(["project", "verify", "eff", "--tier", "l3"])
    assert args.timeout is None


def test_preflight_catches_syntax_and_real_secret_in_working_junit(tmp_path):
    repo = _setup_two_task_repo(tmp_path)

    # 干净仓库预检通过
    ok_res = verification.run_preflight_checks(repo, "eff")
    assert ok_res["passed"] is True, ok_res
    assert ok_res["checks"]["syntax"]["status"] == "ok"
    assert ok_res["checks"]["publication_scan"]["status"] == "ok"
    assert ok_res["checks"]["working_artifacts_scan"]["status"] == "ok"

    # CLI project preflight 退出码 0
    pf_args = cli._parser().parse_args(["project", "preflight", "eff", "--repo", str(repo)])
    assert task_cli.dispatch(pf_args) == 0

    # 未提交的 JUnit 产物包含真实形态密钥必须被拦截（不放宽真实密钥扫描）
    junit_dir = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t1" / "evidence" / "runs" / "r1"
    junit_dir.mkdir(parents=True, exist_ok=True)
    leaked_junit = junit_dir / "junit.xml"
    leaked_junit.write_text(
        '<testsuite><testcase name="test_ok"><system-out>leaked ' + 'sk-' + '1234567890abcdef123456</system-out></testcase></testsuite>\n',
        encoding="utf-8",
    )
    sec_res = verification.run_preflight_checks(repo, "eff")
    assert sec_res["passed"] is False
    assert sec_res["checks"]["working_artifacts_scan"]["status"] == "blocked"
    assert any("working_artifacts_scan" in item for item in sec_res["blocking_issues"])

    # 清理敏感测试产物后，引入语法错误应被廉价语法预检拦截
    leaked_junit.unlink()
    (repo / "src" / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    syn_res = verification.run_preflight_checks(repo, "eff")
    assert syn_res["passed"] is False
    assert syn_res["checks"]["syntax"]["status"] == "blocked"
    assert any("syntax_errors" in item for item in syn_res["blocking_issues"])


def test_scope_inheritance_reuses_valid_evidence_and_invalidates_on_scope_or_unknown_change(tmp_path):
    repo = _setup_two_task_repo(tmp_path)
    base_commit = _git(repo, "rev-parse", "HEAD")

    # 在 base_commit 上运行 L3_full（或覆盖全部测试的受控回执）
    l3_res = verification.run_tiered_verification(
        repo, "eff", tier="l3", task_id="t1", require_clean_source=True,
    )
    assert l3_res["receipt"]["all_passed"] is True
    receipt_path = l3_res["receipt_path"]

    # 1. 仅修改无关文档与 beta 模块，t1 作用域未受影响 -> 允许继承，t2 受影响 -> 拒绝继承
    (repo / "docs" / "notes.md").write_text("updated doc\n", encoding="utf-8")
    (repo / "src" / "beta.py").write_text("def b():\n    return 20\n", encoding="utf-8")
    _git(repo, "add", "docs/notes.md", "src/beta.py")
    _git(repo, "commit", "-m", "update docs and beta")
    head_commit = _git(repo, "rev-parse", "HEAD")

    inh_t1 = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=base_commit, target_commit=head_commit,
    )
    assert inh_t1["eligible"] is True
    assert inh_t1["unchanged_scope_sha256"]

    inh_t2 = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=head_commit,
    )
    assert inh_t2["eligible"] is False
    assert inh_t2["reason"] == "scope_affected_by_changes"
    assert "src/beta.py" in inh_t2["affected_paths"]

    # t1 采集作用域级继承证据并核验，明确区分 evidence_mode == "scope_inherited"
    col_t1 = lifecycle.collect_evidence(
        repo,
        "eff",
        "t1",
        execution_receipt=receipt_path,
        coverage_from_task_scope=True,
        evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
        require_clean_source=True,
        allow_scope_inheritance=True,
    )
    assert col_t1["tests"]["evidence_mode"] == "scope_inherited"
    assert col_t1["tests"]["inherited_from_commit"] == base_commit
    assert col_t1["tests"]["unchanged_scope_sha256"] == inh_t1["unchanged_scope_sha256"]

    # 交付回执明确区分继承证据与当前提交完整重跑
    rec = delivery_receipt.build_delivery_receipt(repo, "eff")
    t1_entry = next(t for t in rec["objective_facts"]["tasks"] if t["task_id"] == "t1")
    t1_runs = t1_entry["verification_runs"]
    assert any(r.get("evidence_mode") == "scope_inherited" for r in t1_runs)
    assert any("作用域级继承" in msg for msg in t1_entry["limitations"])

    # t2 尝试继承必须失败
    with pytest.raises(ValueError, match="不允许作用域级证据继承"):
        lifecycle.collect_evidence(
            repo,
            "eff",
            "t2",
            execution_receipt=receipt_path,
            coverage_from_task_scope=True,
            evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
            require_clean_source=True,
            allow_scope_inheritance=True,
        )

    # 2. 未知/空作用域保守拒绝，绝不误判通过
    t3_dir = storage.create_managed_task(repo, "eff", "t3", title="t3", prompt="no scope")
    assert t3_dir.is_dir()
    inh_t3 = verification.evaluate_scope_inheritance(
        repo, "eff", "t3", base_commit=base_commit, target_commit=head_commit,
    )
    assert inh_t3["eligible"] is False
    assert inh_t3["reason"].startswith(("empty_or_unknown_scope", "invalid_or_unknown_scope"))

    # 3. 修改全局配置 pytest.ini / pyproject.toml 均令 t1 的继承立即失效（VL4-01）
    (repo / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    _git(repo, "add", "pytest.ini")
    _git(repo, "commit", "-m", "touch pytest.ini")
    inh_pytest = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=base_commit,
    )
    assert inh_pytest["eligible"] is False
    assert "pytest.ini" in inh_pytest["affected_paths"]

    # 4. 显式传入不存在的产物路径时 scan_working_artifacts 必须 fail-closed 且对凭据形态脱敏（VL4-06）
    secret_missing = repo / ("missing-" + "sk-" + "1234567890abcdef123456.xml")
    missing_scan = publication.scan_working_artifacts(repo, paths=[secret_missing])
    assert missing_scan["status"] == "blocked"
    assert missing_scan["reason"] == "artifact_read_failed"
    assert missing_scan["scanned_files"] == 0
    assert missing_scan["unreadable_files"] == ["[REDACTED]"]

    # 5. 工作树中缩小 task.yaml 作用域不能让已受影响的提交对变为允许继承（VL4-01）
    t2_yaml = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t2" / "task.yaml"
    t2_doc = storage.read_doc(t2_yaml)
    t2_doc["implementation_files"] = ["src/alpha.py"]
    storage.write_doc(t2_yaml, t2_doc)
    inh_t2_tampered = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=head_commit,
    )
    assert inh_t2_tampered["eligible"] is False
    assert "src/beta.py" in inh_t2_tampered["affected_paths"]


def test_batch_collect_and_report_shares_receipt_verification_and_cross_round_review(tmp_path):
    repo = _setup_two_task_repo(tmp_path)
    l3_res = verification.run_tiered_verification(
        repo, "eff", tier="l3", task_id="t1", require_clean_source=True,
    )
    assert l3_res["receipt"]["all_passed"] is True

    # 批量收口共享同一次 git 探测和回执核验缓存
    batch = lifecycle.batch_collect_and_report(
        repo,
        "eff",
        ["t1", "t2"],
        execution_receipt=l3_res["receipt_path"],
        require_clean_source=True,
    )
    assert batch["cached_receipts_count"] == 1
    assert set(batch["collected"].keys()) == {"t1", "t2"}
    assert all(Path(p).is_file() for p in batch["reports"].values())

    # 跨轮次审核：Round 1 解决缺陷绑定旧 collected.json，Round 2 刷新 collected.json 后不应因可变路径哈希冲突崩溃
    t1_dir = storage.managed_project_dir(repo, "eff") / "tasks" / "t1"
    ev_col = t1_dir / "evidence" / "collected.json"
    sha_r1 = lifecycle._sha_file(ev_col)
    r1_finding = {
        "finding_id": "F-1",
        "severity": "major",
        "status": "open",
        "summary": "need fix",
        "location": "src/alpha.py:1",
    }
    review_protocol.append_review_event(
        repo,
        "eff",
        "t1",
        reviewer="rev-1",
        verdict="change_requested",
        findings=[r1_finding],
        evidence_refs=["evidence/collected.json"],
        summary="round 1",
        require_clean_source=True,
    )
    review_protocol.resolve_review_finding(
        repo,
        "eff",
        "t1",
        finding_id="F-1",
        status="resolved",
        resolution_evidence=["evidence/collected.json"],
        verified_by="rev-1",
        notes="fixed",
    )
    # 刷新 collected.json（生成新的 collected_at -> 新 sha256）
    lifecycle.collect_evidence(
        repo,
        "eff",
        "t1",
        execution_receipt=l3_res["receipt_path"],
        coverage_from_task_scope=True,
        evidence_origin=verification.EVIDENCE_ORIGIN_ENGINE,
        require_clean_source=True,
    )
    sha_r2 = lifecycle._sha_file(ev_col)
    assert sha_r2 != sha_r1

    review_protocol.append_review_event(
        repo,
        "eff",
        "t1",
        reviewer="rev-2",
        verdict="pass",
        findings=[],
        evidence_refs=["evidence/collected.json"],
        summary="round 2 pass",
        require_clean_source=True,
    )
    hist = review_protocol.read_review_history(repo, "eff", "t1")
    assert hist["summary"]["verdict"] == "pass"
    assert hist["summary"]["evidence_sha256"]["evidence/collected.json"] == sha_r2
    # VL4-05：不向派生 review.json 添加破坏历史一致性的多余字段
    assert "historical_evidence_sha256" not in hist["summary"]

    # VL4-04：最新轮次若未显式绑定 evidence/collected.json，绝不从历史轮次回填
    other_ev = t1_dir / "evidence" / "note.txt"
    other_ev.write_text("round 3 note\n", encoding="utf-8")
    review_protocol.append_review_event(
        repo,
        "eff",
        "t1",
        reviewer="rev-3",
        verdict="pass",
        findings=[],
        evidence_refs=["evidence/note.txt"],
        summary="round 3 without collected.json",
        require_clean_source=True,
    )
    hist3 = review_protocol.read_review_history(repo, "eff", "t1")
    assert "evidence/collected.json" not in hist3["summary"]["evidence_sha256"]
    assert "evidence/note.txt" in hist3["summary"]["evidence_sha256"]


def test_scope_inheritance_respects_upstream_deps_package_init_and_environment(tmp_path):
    repo = _setup_two_task_repo(tmp_path)
    # 声明 t2 依赖上游 t1，且 t1 暴露接口文件
    (repo / "src" / "__init__.py").write_text("# pkg\n", encoding="utf-8")
    (repo / "src" / "iface.py").write_text("API_VER = 1\n", encoding="utf-8")
    t1_yaml = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t1" / "task.yaml"
    t2_yaml = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t2" / "task.yaml"
    t1_doc = storage.read_doc(t1_yaml)
    t1_doc["interface_files"] = ["src/iface.py"]
    storage.write_doc(t1_yaml, t1_doc)
    t2_doc = storage.read_doc(t2_yaml)
    t2_doc["depends_on"] = ["t1"]
    storage.write_doc(t2_yaml, t2_doc)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "wire upstream dep and iface")
    base_commit = _git(repo, "rev-parse", "HEAD")

    # 1. 修改无关文档：t2 仍可继承，但若显式要求不兼容的目标环境则必须拒绝
    (repo / "docs" / "notes.md").write_text("doc only\n", encoding="utf-8")
    _git(repo, "add", "docs/notes.md")
    _git(repo, "commit", "-m", "doc only")
    doc_commit = _git(repo, "rev-parse", "HEAD")

    ok_env = {
        "os_name": "posix",
        "system": "Linux",
        "python_version": "3.12.3",
        "verilator_available": True,
    }
    inh_ok = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=doc_commit,
        receipt_environment=ok_env,
        required_environment={"os_name": "posix", "python_major_minor": "3.12", "verilator_available": True},
    )
    assert inh_ok["eligible"] is True

    inh_bad_env = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=doc_commit,
        receipt_environment={"os_name": "nt", "system": "Windows", "python_version": "3.13.5"},
        required_environment={"os_name": "posix", "python_major_minor": "3.12"},
    )
    assert inh_bad_env["eligible"] is False
    assert inh_bad_env["reason"].startswith("incompatible_environment:")

    inh_missing_env = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=doc_commit,
        receipt_environment=None,
        required_environment={"os_name": "posix"},
    )
    assert inh_missing_env["eligible"] is False
    assert inh_missing_env["reason"] == "missing_receipt_environment"

    # 2. 修改上游 t1 的接口文件：即使 t2 自身文件未改，下游 t2 的继承也必须失效（与 scheduler 一致）
    (repo / "src" / "iface.py").write_text("API_VER = 2\n", encoding="utf-8")
    _git(repo, "add", "src/iface.py")
    _git(repo, "commit", "-m", "change upstream interface")
    iface_commit = _git(repo, "rev-parse", "HEAD")
    inh_upstream = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=base_commit, target_commit=iface_commit,
    )
    assert inh_upstream["eligible"] is False
    assert inh_upstream["reason"] == "scope_affected_by_changes"
    assert "src/iface.py" in inh_upstream["affected_paths"]

    # 3. 仅修改祖先包 __init__.py（含根目录 __init__.py）：依赖该包下 Python 源码的任务继承必须失效
    (repo / "src" / "__init__.py").write_text("# pkg v2\n", encoding="utf-8")
    _git(repo, "add", "src/__init__.py")
    _git(repo, "commit", "-m", "touch package init")
    init_commit = _git(repo, "rev-parse", "HEAD")
    inh_init = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=iface_commit, target_commit=init_commit,
    )
    assert inh_init["eligible"] is False
    assert inh_init["reason"] == "scope_affected_by_changes"
    assert "src/__init__.py" in inh_init["affected_paths"]

    (repo / "__init__.py").write_text("# root pkg\n", encoding="utf-8")
    _git(repo, "add", "__init__.py")
    _git(repo, "commit", "-m", "touch root init")
    root_init_commit = _git(repo, "rev-parse", "HEAD")
    inh_root_init = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=init_commit, target_commit=root_init_commit,
    )
    assert inh_root_init["eligible"] is False
    assert "__init__.py" in inh_root_init["affected_paths"]

    # 4. .pytest.toml 与上游 source_files / 非法 required_environment 均保守拒绝
    (repo / ".pytest.toml").write_text("[pytest]\n", encoding="utf-8")
    _git(repo, "add", ".pytest.toml")
    _git(repo, "commit", "-m", "add .pytest.toml")
    toml_commit = _git(repo, "rev-parse", "HEAD")
    inh_toml = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=root_init_commit, target_commit=toml_commit,
    )
    assert inh_toml["eligible"] is False
    assert ".pytest.toml" in inh_toml["affected_paths"]

    (repo / "src" / "extra_src.py").write_text("VAL = 1\n", encoding="utf-8")
    t1_doc = storage.read_doc(t1_yaml)
    t1_doc["source_files"] = ["src/extra_src.py"]
    storage.write_doc(t1_yaml, t1_doc)
    _git(repo, "add", "src/extra_src.py", str(t1_yaml.relative_to(repo)))
    _git(repo, "commit", "-m", "declare upstream source_files")
    src_base = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "extra_src.py").write_text("VAL = 2\n", encoding="utf-8")
    _git(repo, "add", "src/extra_src.py")
    _git(repo, "commit", "-m", "modify upstream source_files")
    src_head = _git(repo, "rev-parse", "HEAD")
    inh_up_src = verification.evaluate_scope_inheritance(
        repo, "eff", "t2", base_commit=src_base, target_commit=src_head,
    )
    assert inh_up_src["eligible"] is False
    assert "src/extra_src.py" in inh_up_src["affected_paths"]

    inh_invalid_env_type = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=src_base, target_commit=src_base,
        required_environment=[],
    )
    assert inh_invalid_env_type["eligible"] is False
    assert inh_invalid_env_type["reason"] == "invalid_required_environment"


def test_scope_inheritance_nested_pytest_config_null_symlink_and_env_chain(tmp_path, monkeypatch):
    repo = _setup_two_task_repo(tmp_path)
    base_commit = _git(repo, "rev-parse", "HEAD")

    # 1. 嵌套目录下的 .pytest.toml 变更必须使任务继承失效
    nested_toml = repo / "tests" / "unit" / ".pytest.toml"
    nested_toml.parent.mkdir(parents=True, exist_ok=True)
    nested_toml.write_text("[pytest]\naddopts = '-q'\n", encoding="utf-8")
    _git(repo, "add", "tests/unit/.pytest.toml")
    _git(repo, "commit", "-m", "add nested .pytest.toml")
    nested_toml_commit = _git(repo, "rev-parse", "HEAD")
    inh_nested = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=base_commit, target_commit=nested_toml_commit,
    )
    assert inh_nested["eligible"] is False
    assert inh_nested["reason"] == "scope_affected_by_changes"
    assert "tests/unit/.pytest.toml" in inh_nested["affected_paths"]

    # 2. 显式 null 与调度器一致必须被保守拒绝；单字符串路径与调度器一致可正常解析
    t1_yaml = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t1" / "task.yaml"
    t1_doc = storage.read_doc(t1_yaml)
    t1_doc["shared_dependencies"] = None
    storage.write_doc(t1_yaml, t1_doc)
    _git(repo, "add", str(t1_yaml.relative_to(repo)))
    _git(repo, "commit", "-m", "explicit null shared_dependencies")
    null_commit = _git(repo, "rev-parse", "HEAD")
    inh_null = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=null_commit, target_commit=null_commit,
    )
    assert inh_null["eligible"] is False
    assert inh_null["reason"].startswith("invalid_or_unknown_scope:")

    t1_doc.pop("shared_dependencies", None)
    t1_doc["implementation_files"] = " src/alpha.py "
    storage.write_doc(t1_yaml, t1_doc)
    _git(repo, "add", str(t1_yaml.relative_to(repo)))
    _git(repo, "commit", "-m", "single string scope path")
    str_commit = _git(repo, "rev-parse", "HEAD")
    inh_str = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=str_commit, target_commit=str_commit,
    )
    assert inh_str["eligible"] is True

    # 3. Git 树包含 120000 符号链接条目时必须拒绝继承
    orig_git_run_raw = lifecycle._git_run_raw

    def _fake_symlink_ls_tree(repo_p, *args):
        if args and args[0] == "ls-tree":
            return 0, "120000 blob 1111111111111111111111111111111111111111\tsrc/alpha.py\x00"
        return orig_git_run_raw(repo_p, *args)

    monkeypatch.setattr(lifecycle, "_git_run_raw", _fake_symlink_ls_tree)
    inh_symlink = verification.evaluate_scope_inheritance(
        repo, "eff", "t1", base_commit=str_commit, target_commit=str_commit,
    )
    assert inh_symlink["eligible"] is False
    assert inh_symlink["reason"].startswith("scope_hash_failed:")
    monkeypatch.setattr(lifecycle, "_git_run_raw", orig_git_run_raw)

    # 4. 正式证据链（collect_evidence -> verify -> delivery_receipt）贯通 required_environment 校验
    t2_yaml = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t2" / "task.yaml"
    assert t2_yaml.is_file()
    l2_res = verification.run_tiered_verification(
        repo, "eff", tier="l2", task_id="t2", require_clean_source=True,
    )
    receipt_path = Path(l2_res["receipt_path"])
    actual_os = l2_res["receipt"]["environment"]["os_name"]
    actual_pytest_ver = l2_res["receipt"]["environment"]["pytest_version"]
    wrong_os = "posix" if actual_os != "posix" else "nt"

    (repo / "docs" / "chain.md").write_text("unrelated doc\n", encoding="utf-8")
    _git(repo, "add", "docs/chain.md")
    _git(repo, "commit", "-m", "doc change after t2 receipt")
    doc_commit = _git(repo, "rev-parse", "HEAD")

    # 省略 required_environment 时，collect + _verify_collected_evidence_chain + delivery_receipt 均正常通过
    col_default = lifecycle.collect_evidence(
        repo, "eff", "t2",
        execution_receipt=receipt_path,
        allow_scope_inheritance=True,
    )
    lifecycle._verify_collected_evidence_chain(repo, "eff", "t2", col_default, expected_commit=doc_commit)

    with pytest.raises(ValueError, match="不允许作用域级证据继承"):
        lifecycle.collect_evidence(
            repo, "eff", "t2",
            execution_receipt=receipt_path,
            allow_scope_inheritance=True,
            required_environment={"os_name": wrong_os},
        )

    col_env = lifecycle.collect_evidence(
        repo, "eff", "t2",
        execution_receipt=receipt_path,
        allow_scope_inheritance=True,
        required_environment={"os_name": actual_os, "pytest_version": actual_pytest_ver},
    )
    lifecycle._verify_collected_evidence_chain(repo, "eff", "t2", col_env, expected_commit=doc_commit)
    dr_ok = delivery_receipt.build_delivery_receipt(repo, "eff")
    t2_ok_entry = next(t for t in dr_ok["objective_facts"]["tasks"] if t["task_id"] == "t2")
    t2_runs = [r for r in t2_ok_entry["verification_runs"] if r.get("evidence_mode") == "scope_inherited"]
    assert t2_runs and all(r.get("scope_inheritance_valid") is True for r in t2_runs)

    # 篡改已收集的 required_environment 为不兼容环境：lifecycle 复核与 delivery_receipt 均拒绝
    col_path = repo / ".verilantern" / "managed" / "projects" / "eff" / "tasks" / "t2" / "evidence" / "collected.json"
    col_doc = storage.read_doc(col_path)
    col_doc["tests"]["execution_receipts"][0]["required_environment"] = {"os_name": wrong_os}
    storage.write_doc(col_path, col_doc)
    with pytest.raises(ValueError, match="作用域级证据继承已失效"):
        lifecycle._verify_collected_evidence_chain(repo, "eff", "t2", col_doc, expected_commit=doc_commit)
    dr_bad = delivery_receipt.build_delivery_receipt(repo, "eff")
    t2_bad_entry = next(t for t in dr_bad["objective_facts"]["tasks"] if t["task_id"] == "t2")
    t2_bad_runs = [r for r in t2_bad_entry["verification_runs"] if r.get("evidence_mode") == "scope_inherited"]
    assert t2_bad_runs and all(r.get("scope_inheritance_valid") is False for r in t2_bad_runs)
