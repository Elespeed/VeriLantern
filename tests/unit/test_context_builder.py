"""Task 03 context-builder 单元测试：按需加载、预算裁剪、缓存失效、脱敏与紧凑输出。"""

from __future__ import annotations

import json
import subprocess

import pytest

from verilantern.cli import main
from verilantern.core import context_builder as cb
from verilantern.core import storage


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    for argv in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
        ["add", "."],
        ["commit", "-qm", "init"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv], check=True)
    return repo


def test_context_builder_on_demand_redaction_and_formats(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "ctx", title="上下文测试", scope="模块范围")
    t1 = storage.create_managed_task(repo, "ctx", "up", title="上游", prompt="上游规格")
    t2 = storage.create_managed_task(
        repo, "ctx", "down", title="下游",
        prompt="实现接口，禁止泄露 sk-1234567890abcdefghij 和 password=super_secret_pw 及 Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        depends_on=["up"], objectives=["完成接口"], exit_criteria=["单测全过"],
    )
    monkeypatch.setenv("OPENAI_API_KEY", "my_env_secret_value_12345")
    (t2 / "prompt.md").write_text(
        (t2 / "prompt.md").read_text(encoding="utf-8") + "\nENV=my_env_secret_value_12345\n",
        encoding="utf-8",
    )
    # 登记设计文件、受保护文件及一个应被自动过滤的敏感文件
    tdoc = storage.read_doc(t2 / "task.yaml")
    tdoc["design_files"] = ["src/api.py", ".env", "secrets.key"]
    tdoc["protected_files"] = ["tests/test_api.py"]
    storage.write_doc(t2 / "task.yaml", tdoc)
    storage.write_doc(t2 / "plan.yaml", {
        "schema_version": 1, "kind": "documentation-task-plan", "task_id": "down",
        "nodes": [
            {"id": "design", "depends_on": [], "role": "design", "objective": "编写实现"},
            {"id": "verify", "depends_on": ["design"], "role": "verification", "gate": "运行测试"},
        ],
    })
    (t2 / "evidence").mkdir()
    (t2 / "evidence" / "wave.vcd").write_text("$end\n", encoding="utf-8")
    (t2 / "evidence" / "pytest.xml").write_text("<testsuite/>\n", encoding="utf-8")
    (t2 / "evidence" / ".env").write_text("SECRET=1\n", encoding="utf-8")

    storage.write_doc(t1 / "state.json", {
        "schema_version": 1, "task_id": "up", "status": "completed",
        "acceptance": {"verdict": "pass", "gate_ids": ["g1"]},
        "remaining": [], "evidence": [],
    })
    storage.write_doc(t2 / "state.json", {
        "schema_version": 1, "task_id": "down", "status": "blocked",
        "reason": "上次失败：token=abcd12345678 认证错误",
        "nodes": {"design": "pending", "verify": "pending"},
        "remaining": ["修复接口并返回 200"], "evidence": ["evidence/pytest.xml"],
    })
    (pdir / "memory").mkdir(exist_ok=True)
    (pdir / "memory" / "accepted-facts.jsonl").write_text(
        json.dumps({"id": "F1", "fact": "上游接口返回 UTF-8 JSON"}) + "\n", encoding="utf-8",
    )

    bundle = cb.build_context(repo, "ctx", "down")
    assert bundle["cache_hit"] is False
    assert bundle["current_execution"]["node_id"] == "design"
    assert bundle["current_execution"]["role"] == "design"
    assert bundle["files"]["design_files"] == ["src/api.py"]
    assert bundle["files"]["protected_files"] == ["tests/test_api.py"]
    assert bundle["git_baseline"]["head_commit"] is not None
    assert len(bundle["upstream_results"]) == 1
    assert bundle["upstream_results"][0]["task_id"] == "up"
    kinds = {item["path"]: item["kind"] for item in bundle["evidence_index"]}
    assert kinds["evidence/wave.vcd"] == "waveform"
    assert kinds["evidence/pytest.xml"] == "test"
    assert "evidence/.env" not in kinds

    # 敏感凭据必须全部脱敏
    serialized = json.dumps(bundle, ensure_ascii=False)
    for leaked in ("sk-1234567890abcdefghij", "super_secret_pw", "my_env_secret_value_12345", "abcd12345678"):
        assert leaked not in serialized
    assert "[REDACTED]" in serialized

    # 再次构建命中缓存
    cached = cb.build_context(repo, "ctx", "down")
    assert cached["cache_hit"] is True
    assert cached["cache_key"] == bundle["cache_key"]
    assert cached["budget"]["used_chars"] == cb._json_len(cached)

    # 紧凑文本输出包含恢复工作所需关键信息
    compact = cb.render_compact_text(bundle)
    assert "# Context: ctx/down" in compact
    assert "Protected Files (DO NOT MODIFY): tests/test_api.py" in compact
    assert "Required Gates: verify (运行测试)" in compact
    assert "Remaining: 修复接口并返回 200" in compact

    # CLI 验证 text 与 json 双输出
    monkeypatch.setattr("sys.argv", ["verilantern", "task", "context", "ctx", "down", "--repo", str(repo), "--format", "text"])
    assert main() == 0
    assert "# Context: ctx/down" in capsys.readouterr().out


def test_context_cache_and_semantic_summary_invalidate_on_upstream_change(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "inv", title="失效测试")
    t1 = storage.create_managed_task(repo, "inv", "up", title="上游", prompt="上游 v1")
    storage.create_managed_task(repo, "inv", "down", title="下游", prompt="下游需求", depends_on=["up"])

    cb.save_semantic_summary(
        repo, "inv", "down",
        summary_id="arch-summary",
        source="up/prompt.md",
        summary="基于上游 v1 生成的语义摘要",
        created_by="agent-alpha",
    )
    b1 = cb.build_context(repo, "inv", "down")
    assert len(b1["semantic_summaries"]) == 1
    assert b1["invalidated_summaries"] == []

    # 上游变化 -> 缓存必须失效重新构建，且旧语义摘要必须被拒绝进入有效列表
    (t1 / "prompt.md").write_text("上游 v2：新增强制字段\n", encoding="utf-8")
    b2 = cb.build_context(repo, "inv", "down")
    assert b2["cache_hit"] is False
    assert b2["cache_key"] != b1["cache_key"]
    assert b2["semantic_summaries"] == []
    assert any(item["id"] == "arch-summary" and "upstream_changed:up" in item["reason"]
               for item in b2["invalidated_summaries"])


def test_context_budget_truncation_keeps_core_constraints(tmp_path):
    repo = _init_repo(tmp_path)
    project = storage.create_managed_project(repo, "bud", title="预算裁剪", scope="背景" * 200)
    up = storage.create_managed_task(repo, "bud", "up", title="上游", prompt="上游规格")
    task = storage.create_managed_task(
        repo, "bud", "big", title="大文本", prompt='实现接口 "A"\n' * 500, depends_on=["up"],
        exit_criteria=["单测通过", "独立评审通过", "记录证据"],
    )
    tdoc = storage.read_doc(task / "task.yaml")
    tdoc["protected_files"] = ["tests/test_a.py", "tests/test_b.py", "docs/contract.md"]
    tdoc["design_files"] = ["src/" + "nested/" * 40 + f"module{i}.py" for i in range(5)]
    storage.write_doc(task / "task.yaml", tdoc)
    storage.write_doc(task / "plan.yaml", {"nodes": [
        {"id": "verify", "role": "verification", "depends_on": [], "gate": "运行单测"},
        {"id": "review", "role": "review", "depends_on": ["verify"], "gate": True},
    ]})
    for directory, count in ((up, 1), (task, 6)):
        state = storage.read_doc(directory / "state.json")
        state["evidence"] = [f"evidence/run-{i}.log" for i in range(count)]
        storage.write_doc(directory / "state.json", state)
    (project / "memory").mkdir(exist_ok=True)
    (project / "memory" / "accepted-facts.jsonl").write_text('{"fact":"verified"}\n', encoding="utf-8")
    cb.save_semantic_summary(repo, "bud", "big", summary_id="up", source="up/prompt.md", summary="上游摘要")

    full = cb.build_context(repo, "bud", "big", authorized_write=True, use_cache=False)
    bundle = cb.build_context(repo, "bud", "big", max_chars=1600, authorized_write=True, use_cache=False)
    for section in ("semantic_summaries", "accepted_facts", "evidence_index", "upstream_results"):
        assert full[section]
        assert bundle[section] == []
    assert full["upstream_results"][0]["evidence"]
    assert full["files"]["design_files"] and bundle["files"]["design_files"] == []
    assert bundle["budget"]["truncated_sections"][:6] == [
        "semantic_summaries", "accepted_facts", "evidence_index", "upstream_results.evidence",
        "upstream_results", "files.design_files",
    ]
    assert "task.prompt" in bundle["budget"]["truncated_sections"]
    assert "...[TRUNCATED_FOR_BUDGET]" in bundle["task"]["prompt"]
    assert bundle["budget"]["mandatory_preserved"] is True
    assert bundle["budget"]["min_safe_chars"] <= bundle["budget"]["used_chars"]
    assert bundle["budget"]["used_chars"] == len(json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))) <= 1600
    for section in ("allowed_actions", "forbidden_actions"):
        assert bundle[section] == full[section]
    assert bundle["files"]["protected_files"] == tdoc["protected_files"]
    assert bundle["task"]["exit_criteria"] == tdoc["exit_criteria"]
    assert bundle["task"]["required_gates"] == ["verify (运行单测)", "review"]

    compact = cb.render_compact_text(bundle)
    assert "Protected Files (DO NOT MODIFY): " + ", ".join(tdoc["protected_files"]) in compact
    assert "Exit Criteria: " + "; ".join(tdoc["exit_criteria"]) in compact
    assert "Required Gates: verify (运行单测); review" in compact
    assert "Allowed Actions: " + ", ".join(full["allowed_actions"]) in compact
    assert "Forbidden Actions: " + ", ".join(full["forbidden_actions"]) in compact
    assert "Git:" not in compact

    cache_path = repo / ".verilantern/local/context-cache/bud/big.json"
    with pytest.raises(cb.ContextBudgetError) as exc:
        cb.build_context(repo, "bud", "big", node_id="n" * 300, role="r" * 300, max_chars=512)
    assert exc.value.required_chars > exc.value.max_chars == 512
    assert not cache_path.exists()

    minimum = bundle["budget"]["min_safe_chars"]
    boundary = cb.build_context(repo, "bud", "big", max_chars=minimum, authorized_write=True)
    assert boundary["budget"]["used_chars"] == boundary["budget"]["min_safe_chars"] == minimum
    assert boundary["task"]["prompt"] == ""
    assert "Prompt:" not in cb.render_compact_text(boundary)
    cached_bytes = cache_path.read_bytes()
    with pytest.raises(cb.ContextBudgetError) as exc:
        cb.build_context(repo, "bud", "big", max_chars=minimum - 1, authorized_write=True)
    assert exc.value.required_chars == minimum
    assert cache_path.read_bytes() == cached_bytes


@pytest.mark.parametrize("section", ["protected_files", "exit_criteria", "required_gates"])
def test_context_budget_blocks_oversized_mandatory_section(tmp_path, section):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "bud", title="预算裁剪")
    task = storage.create_managed_task(repo, "bud", "big", title="大文本", prompt="原始需求")
    if section == "required_gates":
        storage.write_doc(task / "plan.yaml", {"nodes": [
            {"id": "verify", "depends_on": [], "role": "verification", "gate": "验收" * 800},
        ]})
    else:
        tdoc = storage.read_doc(task / "task.yaml")
        tdoc[section] = (
            ["tests/" + "nested/" * 250 + "test_file.py"] if section == "protected_files"
            else [f"验收条件 {i}" for i in range(250)]
        )
        storage.write_doc(task / "task.yaml", tdoc)

    with pytest.raises(cb.ContextBudgetError) as exc:
        cb.build_context(repo, "bud", "big", max_chars=1200)
    assert exc.value.required_chars > exc.value.max_chars == 1200
    assert any(path.endswith(section) for path in exc.value.mandatory_sections)
    assert not (repo / ".verilantern/local/context-cache/bud/big.json").exists()


def test_context_cli_reports_insufficient_budget(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "bud", title="预算裁剪")
    storage.create_managed_task(repo, "bud", "big", title="大文本", prompt="原始需求")
    monkeypatch.setattr("sys.argv", [
        "verilantern", "task", "context", "bud", "big", "--repo", str(repo), "--max-chars", "512",
    ])
    assert main() != 0
    result = capsys.readouterr()
    assert not result.out
    assert "上下文预算不足" in result.err
    assert "512" in result.err
    assert "拒绝丢弃强制约束" in result.err
    assert not (repo / ".verilantern/local/context-cache/bud/big.json").exists()


def test_context_rejects_sensitive_prompt_redacts_keys_and_transitive_invalidation(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "sec", title="sk-secretkey1234567890abcd 项目")
    ta = storage.create_managed_task(repo, "sec", "a", title="A", prompt="A v1")
    tb = storage.create_managed_task(repo, "sec", "b", title="B", prompt="B v1", depends_on=["a"])
    tc = storage.create_managed_task(repo, "sec", "c", title="C", prompt="C v1", depends_on=["b"])

    # 1. prompt 指向 .env 必须拒绝
    tdoc_a = storage.read_doc(ta / "task.yaml")
    tdoc_a["prompt"] = ".env"
    storage.write_doc(ta / "task.yaml", tdoc_a)
    (ta / ".env").write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="敏感文件"):
        cb.build_context(repo, "sec", "a", use_cache=False)
    tdoc_a["prompt"] = "prompt.md"
    storage.write_doc(ta / "task.yaml", tdoc_a)

    # 2. 字典键含凭据、结构化敏感字段（password/api_key）以及标题含凭据均须脱敏
    (pdir / "memory").mkdir(exist_ok=True)
    (pdir / "memory" / "accepted-facts.jsonl").write_text(
        json.dumps({
            "sk-keyname1234567890abcdef": "val",
            "password": "synthetic-password-val",
            "api_key": "synthetic-apikey-val",
        }) + "\n",
        encoding="utf-8",
    )
    cb.save_semantic_summary(repo, "sec", "c", summary_id="chain", source="a/prompt.md", summary="基于 A v1")
    b1 = cb.build_context(repo, "sec", "c")
    raw1 = json.dumps(b1, ensure_ascii=False)
    assert "sk-secretkey1234567890abcd" not in raw1
    assert "sk-keyname1234567890abcdef" not in raw1
    assert "synthetic-password-val" not in raw1
    assert "synthetic-apikey-val" not in raw1
    assert len(b1["semantic_summaries"]) == 1

    # 3. A->B->C 中修改自定义 prompt 文件（req.md）-> C 的缓存与语义摘要必须失效
    tdoc_a["prompt"] = "req.md"
    storage.write_doc(ta / "task.yaml", tdoc_a)
    (ta / "req.md").write_text("Custom req v1\n", encoding="utf-8")
    cb.save_semantic_summary(repo, "sec", "c", summary_id="chain", source="a/req.md", summary="基于 req v1")
    b_custom1 = cb.build_context(repo, "sec", "c")
    assert len(b_custom1["semantic_summaries"]) == 1

    (ta / "req.md").write_text("Custom req v2\n", encoding="utf-8")
    b2 = cb.build_context(repo, "sec", "c")
    assert b2["cache_hit"] is False
    assert b2["semantic_summaries"] == []
    assert any("upstream_changed:a" in item["reason"] for item in b2["invalidated_summaries"])


def test_a2_protected_files_not_dropped_by_sensitive_filter_and_tampered_cache_rejected(tmp_path):
    """A2-01 & A3-02 回归：名称含 secret/token 的受保护文件绝不静默丢弃，篡改缓存被拒绝，workspace 上游源码变动令上下文缓存失效。"""
    repo = _init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "up_impl.py").write_text("V = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_secret_guard.py").write_text("def test_s(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init-a2"], check=True)

    storage.create_managed_project(repo, "p", title="保护测试")
    storage.create_managed_task(repo, "p", "up", title="上游", prompt="上游")
    td = storage.create_managed_task(repo, "p", "down", title="下游", prompt="下游", depends_on=["up"])
    tdoc = storage.read_doc(td / "task.yaml")
    tdoc["protected_files"] = ["tests/test_secret_guard.py", "config/token_policy.yaml"]
    storage.write_doc(td / "task.yaml", tdoc)

    ws = storage.init_workspace(tmp_path / "ws")
    storage.create_project(ws, "rp", repo, "python", ["src/up_impl.py", "tests/test_secret_guard.py"])
    storage.create_task(ws, "rp", "rt")
    (ws / "config/python/rp").mkdir(parents=True)
    storage.write_doc(ws / "config/python/rp/rt.json", {
        "schema_version": 1, "tests": ["tests/test_secret_guard.py"], "implementation": "src/up_impl.py", "timeout": 30,
    })
    from verilantern.core import doc_bridge
    doc_bridge.bind_task(repo, "p", "up", ws, "rp", "rt")

    b1 = cb.build_context(repo, "p", "down", workspace=ws)
    assert "tests/test_secret_guard.py" in b1["files"]["protected_files"]
    assert "config/token_policy.yaml" in b1["files"]["protected_files"]

    # 篡改缓存移除 forbidden_actions -> 再次构建必须忽略篡改缓存并完整重建
    cpath, _ = cb._cache_and_lock(repo, "p", "down", create=False)
    tampered = storage.read_doc(cpath)
    tampered["forbidden_actions"] = []
    storage.write_doc(cpath, tampered)
    b_rebuilt = cb.build_context(repo, "p", "down", workspace=ws)
    assert b_rebuilt["cache_hit"] is False
    assert b_rebuilt["forbidden_actions"]

    # A3-02：修改绑定上游的 Python 实现源码 -> 下游带 workspace 的上下文缓存必须自动失效
    (repo / "src" / "up_impl.py").write_text("V = 2\n", encoding="utf-8")
    b_after = cb.build_context(repo, "p", "down", workspace=ws)
    assert b_after["cache_hit"] is False
    assert b_after["cache_key"] != b_rebuilt["cache_key"]


