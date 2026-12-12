"""Task 03 context-builder 单元测试：按需加载、预算裁剪、缓存失效、脱敏与紧凑输出。"""

from __future__ import annotations

import json
import subprocess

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

    # 紧凑文本输出包含恢复工作所需关键信息
    compact = cb.render_compact_text(bundle)
    assert "# Context: ctx/down" in compact
    assert "Protected Files (DO NOT MODIFY): tests/test_api.py" in compact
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
    storage.create_managed_project(repo, "bud", title="预算裁剪")
    storage.create_managed_task(repo, "bud", "big", title="大文本", prompt="X" * 5000)
    bundle = cb.build_context(repo, "bud", "big", max_chars=1500, use_cache=False)
    assert "task.prompt" in bundle["budget"]["truncated_sections"]
    assert "...[TRUNCATED_FOR_BUDGET]" in bundle["task"]["prompt"]
    assert bundle["budget"]["used_chars"] <= 1500
    assert bundle["allowed_actions"]
    assert bundle["forbidden_actions"]

    # 紧预算 512 字符（即使包含很长的受保护路径和超长 role/node_id）也必须严格满足 used_chars <= 512
    tdoc = storage.read_doc(repo / ".verilantern/managed/projects/bud/tasks/big/task.yaml")
    tdoc["protected_files"] = ["very/long/" + "nested/" * 30 + "test_file.py"]
    storage.write_doc(repo / ".verilantern/managed/projects/bud/tasks/big/task.yaml", tdoc)
    tight = cb.build_context(
        repo, "bud", "big", node_id="n" * 300, role="r" * 300, max_chars=512, use_cache=False,
    )
    assert tight["budget"]["used_chars"] <= 512
    assert len(json.dumps(tight, ensure_ascii=False, separators=(",", ":"))) <= 512


def test_context_rejects_sensitive_prompt_redacts_keys_and_transitive_invalidation(tmp_path):
    import pytest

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

