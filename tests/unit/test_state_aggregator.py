"""Task 01 state-aggregation 单元测试：递归聚合、幂等、重建、损坏检测与并发安全。"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

from verilantern.cli import main
from verilantern.core import state_aggregator as agg
from verilantern.core import storage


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


def test_recursive_aggregation_idempotent_and_rebuildable(tmp_path):
    repo = _init_repo(tmp_path)
    root_dir = storage.create_managed_project(repo, "root", title="总项目")
    mid_dir = storage.create_managed_project(repo, "mid", title="中层项目", parent_id="root")
    leaf_dir = storage.create_managed_project(repo, "leaf", title="叶子项目", parent_id="mid")

    t1 = storage.create_managed_task(repo, "leaf", "t1", title="任务一")
    t2 = storage.create_managed_task(repo, "leaf", "t2", title="任务二", depends_on=["t1"])

    (t1 / "report.md").write_text("# report\n", encoding="utf-8")
    storage.write_doc(t1 / "state.json", {
        "schema_version": 1,
        "task_id": "t1",
        "revision": 2,
        "status": "completed",
        "nodes": {"impl": "completed", "verify": "completed"},
        "acceptance": {"verdict": "pass", "gate_ids": ["verify"]},
        "integration": {"status": "merged", "target_ref": "refs/heads/main"},
        "resources": {"status": "archived"},
        "remaining": [],
        "evidence": ["report.md"],
    })
    storage.write_doc(t2 / "state.json", {
        "schema_version": 1,
        "task_id": "t2",
        "revision": 1,
        "status": "pending_acceptance",
        "nodes": {"impl": "completed", "review": "pending"},
        "remaining": ["待独立审核"],
        "evidence": [],
    })

    # 1. 首次刷新祖先链
    res1 = agg.refresh_ancestors(repo, "leaf", write=True, update_readme=False)
    assert res1["healthy"] is True
    assert res1["refreshed_chain"] == ["leaf", "mid", "root"]
    assert res1["root"]["status"] == "pending_acceptance"
    assert res1["root"]["summary"]["total_tasks"] == 2
    assert res1["root"]["summary"]["execution_counts"] == {"completed": 1, "pending_acceptance": 1}
    assert res1["root"]["summary"]["acceptance_counts"] == {"pass": 1, "pending": 1}
    assert res1["root"]["summary"]["integration_counts"] == {"merged": 1, "unknown": 1}
    assert res1["root"]["summary"]["resource_counts"] == {"archived": 1, "unrecorded": 1}
    assert res1["root"]["summary"]["nodes"]["completed"] == 3
    assert res1["root"]["summary"]["nodes"]["total"] == 4
    assert len(res1["written"]) == 3

    # 2. 重复执行应完全幂等，无任何写入
    root_bytes_before = (root_dir / "status.json").read_bytes()
    res2 = agg.refresh_ancestors(repo, "leaf", write=True, update_readme=False)
    assert res2["written"] == []
    assert (root_dir / "status.json").read_bytes() == root_bytes_before

    # 3. 删除所有派生 status.json 后可完全重建为相同内容
    for pdir in (root_dir, mid_dir, leaf_dir):
        (pdir / "status.json").unlink()
    rebuilt = agg.aggregate_repository(repo, write=True, rebuild=True)
    assert rebuilt["healthy"] is True
    assert (root_dir / "status.json").read_bytes() == root_bytes_before
    # 历史待验收任务绝不会被升级为 completed
    assert storage.read_doc(t2 / "state.json")["status"] == "pending_acceptance"


def test_readme_auto_section_preserves_human_content_and_rejects_malformed(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "demo", title="示例项目")
    storage.create_managed_task(repo, "demo", "t1", title="任务一")

    readme = pdir / "README.md"
    readme.write_text(
        "# 人工标题\n\n人工架构说明。\n\n"
        f"{agg.AUTO_START}\n旧内容\n{agg.AUTO_END}\n\n人工尾注，不得丢失。\n",
        encoding="utf-8",
    )
    first = agg.aggregate_project(repo, "demo", write=True, update_readme=True)
    assert first["healthy"] is True
    text = readme.read_text(encoding="utf-8")
    assert "# 人工标题" in text
    assert "人工架构说明。" in text
    assert "人工尾注，不得丢失。" in text
    assert "## 自动状态汇总" in text
    assert "旧内容" not in text

    # 再次运行无 diff
    second = agg.aggregate_project(repo, "demo", write=True, update_readme=True)
    assert second["written"] == []

    # 损坏标记应显式报错且拒绝覆写
    broken = f"# 标题\n\n{agg.AUTO_START}\n缺少结束标记\n"
    readme.write_text(broken, encoding="utf-8")
    third = agg.aggregate_project(repo, "demo", write=True, update_readme=True)
    assert third["healthy"] is False
    assert any(item["code"] == "malformed_readme_markers" for item in third["issues"])
    assert readme.read_text(encoding="utf-8") == broken


def test_corrupted_missing_conflicting_states_reported_explicitly(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "broken", title="异常测试")
    t1 = storage.create_managed_task(repo, "broken", "t1", title="损坏状态")
    t2 = storage.create_managed_task(repo, "broken", "t2", title="状态冲突")
    t3 = storage.create_managed_task(repo, "broken", "t3", title="缺失证据")

    (t1 / "state.json").write_text("{not valid json", encoding="utf-8")
    storage.write_doc(t2 / "state.json", {
        "schema_version": 1,
        "task_id": "t2",
        "status": "pending_acceptance",
        "acceptance": {"verdict": "pass", "gate_ids": ["g1"]},
        "remaining": [],
        "evidence": [],
    })
    storage.write_doc(t3 / "state.json", {
        "schema_version": 1,
        "task_id": "t3",
        "status": "completed",
        "remaining": [],
        "evidence": ["evidence/nonexistent.txt"],
    })

    report = agg.aggregate_project(repo, "broken", write=False)
    assert report["healthy"] is False
    assert report["status"] == "corrupted"
    codes = {item["code"] for item in report["issues"]}
    assert "corrupted_task_state" in codes
    assert "status_acceptance_conflict" in codes
    assert "missing_evidence_file" in codes

    # CLI status 和 doctor 必须返回退出码 3（不得静默成功）
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setattr("sys.argv", ["verilantern", "status", str(repo)])
    assert main() == 3
    out = json.loads(capsys.readouterr().out)
    assert out["aggregation"]["healthy"] is False

    monkeypatch.setattr("sys.argv", ["verilantern", "doctor", str(repo)])
    assert main() == 3
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is False
    assert any(item["code"] == "corrupted_task_state" for item in doc_out["integrity_issues"])


def test_concurrent_multi_agent_updates_preserve_all_states(tmp_path):
    repo = _init_repo(tmp_path)
    root_dir = storage.create_managed_project(repo, "root", title="根项目")
    sub_a = storage.create_managed_project(repo, "sub-a", title="子项目A", parent_id="root")
    sub_b = storage.create_managed_project(repo, "sub-b", title="子项目B", parent_id="root")

    tasks = []
    for i in range(6):
        pid = "sub-a" if i % 2 == 0 else "sub-b"
        tid = f"task-{i}"
        tdir = storage.create_managed_task(repo, pid, tid, title=f"任务 {i}")
        tasks.append((pid, tid, tdir))

    def worker(item):
        pid, tid, tdir = item
        with storage.file_lock_retry(tdir / ".vl-task.lock"):
            storage.write_doc(tdir / "state.json", {
                "schema_version": 1,
                "task_id": tid,
                "revision": 1,
                "status": "completed",
                "nodes": {"run": "completed"},
                "acceptance": {"verdict": "pass", "gate_ids": ["run"]},
                "remaining": [],
                "evidence": [],
            })
        agg.refresh_ancestors(repo, pid, write=True, update_readme=False)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, tasks))

    root_status = storage.read_doc(root_dir / "status.json")
    assert root_status["healthy"] is True
    assert root_status["status"] == "completed"
    assert root_status["summary"]["total_tasks"] == 6
    assert root_status["summary"]["execution_counts"] == {"completed": 6}
    assert root_status["summary"]["acceptance_counts"] == {"pass": 6}
    assert storage.read_doc(sub_a / "status.json")["summary"]["total_tasks"] == 3
    assert storage.read_doc(sub_b / "status.json")["summary"]["total_tasks"] == 3


def test_tampered_status_json_detected_even_with_same_fingerprint(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "demo", title="防篡改")
    storage.create_managed_task(repo, "demo", "t1", title="任务一")
    agg.aggregate_project(repo, "demo", write=True)
    status_path = pdir / "status.json"
    tampered = storage.read_doc(status_path)
    tampered["summary"]["total_tasks"] = 999
    storage.write_doc(status_path, tampered)

    assert "demo" in agg.check_derived_freshness(repo)
    refreshed = agg.aggregate_project(repo, "demo", write=True, rebuild=False)
    assert refreshed["written"]
    assert storage.read_doc(status_path)["summary"]["total_tasks"] == 1


def test_conflict_never_counts_as_pass_and_non_string_status_no_crash(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "edge", title="边界测试")
    t1 = storage.create_managed_task(repo, "edge", "t1", title="冲突项")
    t2 = storage.create_managed_task(repo, "edge", "t2", title="数组状态")
    storage.write_doc(t1 / "state.json", {
        "schema_version": 1, "task_id": "t1", "status": "pending_acceptance",
        "acceptance": {"verdict": "pass", "gate_ids": ["g"]}, "remaining": [], "evidence": [],
    })
    storage.write_doc(t2 / "state.json", {
        "schema_version": 1, "task_id": "t2", "status": [], "remaining": [], "evidence": [],
    })
    res = agg.aggregate_project(repo, "edge", write=False)
    assert res["healthy"] is False
    assert res["summary"]["acceptance_counts"].get("pass", 0) == 0
    assert res["summary"]["acceptance_counts"].get("conflict", 0) == 1

    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setattr("sys.argv", ["verilantern", "status", str(repo)])
    assert main() == 3
    out = json.loads(capsys.readouterr().out)
    assert out["aggregation"]["healthy"] is False


def test_readme_preserves_crlf_bytes_and_readonly_detects_malformed(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "crlf", title="CRLF 保护")
    storage.create_managed_task(repo, "crlf", "t1", title="任务一")
    readme = pdir / "README.md"
    prefix = b"# \xe6\xa0\x87\xe9\xa2\x98\r\n\r\n\xe4\xba\xba\xe5\xb7\xa5\xe5\x8c\xba\r\n\r\n"
    suffix = b"\r\n\r\n\xe5\xb0\xbe\xe6\xb3\xa8\r\n\r\n"
    readme.write_bytes(prefix + agg.AUTO_START.encode() + b"\r\nold\r\n" + agg.AUTO_END.encode() + suffix)
    agg.aggregate_project(repo, "crlf", write=True, update_readme=True)
    after = readme.read_bytes()
    assert after.startswith(prefix)
    assert after.endswith(suffix)

    # 只读聚合即报告损坏标记
    readme.write_bytes(b"# title\n" + agg.AUTO_START.encode() + b" inline\n")
    readonly = agg.aggregate_project(repo, "crlf", write=False)
    assert readonly["healthy"] is False
    assert any(item["code"] == "malformed_readme_markers" for item in readonly["issues"])


def test_file_lock_retry_propagates_inner_blocking_error(tmp_path):
    import pytest

    lock = tmp_path / ".vl-test.lock"
    with pytest.raises(BlockingIOError, match="inner-error"):
        with storage.file_lock_retry(lock):
            raise BlockingIOError("inner-error")


def test_v1_style_rebuild_reconstructs_milestones_and_maintenance(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "v1sim", title="V1 模拟")
    t0 = storage.create_managed_task(repo, "v1sim", "p0", title="P0")
    tm = storage.create_managed_task(repo, "v1sim", "maint", title="维护")
    (t0 / "report.md").write_text("# P0 report\n", encoding="utf-8")
    pdoc = storage.read_doc(pdir / "project.yaml")
    pdoc["plan"] = "plan.yaml"
    storage.write_doc(pdir / "project.yaml", pdoc)
    storage.write_doc(pdir / "plan.yaml", {
        "schema_version": 1,
        "kind": "documentation-project-plan",
        "project_id": "v1sim",
        "milestones": [{"id": "p0", "task": "tasks/p0/task.yaml", "depends_on": []}],
        "maintenance_tasks": ["tasks/maint/task.yaml"],
    })
    agg.aggregate_project(repo, "v1sim", write=True, rebuild=True)
    status = storage.read_doc(pdir / "status.json")
    assert status["milestone_states"] == ["tasks/p0/state.json"]
    assert status["maintenance_states"] == ["tasks/maint/state.json"]
    assert status["acceptance_report"] == "tasks/p0/report.md"


def test_symlink_task_rejected_without_following(tmp_path):
    import os
    import pytest

    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "sym", title="符号链接防护")
    outside = tmp_path / "outside-task"
    outside.mkdir()
    storage.write_doc(outside / "task.yaml", {"schema_version": 1, "id": "evil", "project_id": "sym"})
    storage.write_doc(outside / "state.json", {"schema_version": 1, "task_id": "evil", "status": "completed"})
    tasks_dir = pdir / "tasks"
    tasks_dir.mkdir(exist_ok=True)
    link_path = tasks_dir / "evil"
    try:
        os.symlink(outside, link_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境无创建目录符号链接权限")
    res = agg.aggregate_project(repo, "sym", write=False)
    assert res["healthy"] is False
    assert any(item["code"] == "reparse_or_unsafe_path" for item in res["issues"])


def test_project_sync_rejects_non_managed_workspace(tmp_path, monkeypatch):
    ws = storage.init_workspace(tmp_path / "ws")
    monkeypatch.setattr("sys.argv", ["verilantern", "project", "sync", "demo", "--workspace", str(ws)])
    assert main() == 2


def test_inline_duplicate_readme_marker_and_missing_parent_id_detected(tmp_path):
    repo = _init_repo(tmp_path)
    storage.create_managed_project(repo, "root", title="根")
    sub = storage.create_managed_project(repo, "sub", title="子", parent_id="root")
    # 1. 行内重复标记必须被拒绝
    readme = sub / "README.md"
    readme.write_text(
        f"# Sub\n{agg.AUTO_START}\nok\n{agg.AUTO_END}\ninline {agg.AUTO_START}\n",
        encoding="utf-8",
    )
    res1 = agg.aggregate_project(repo, "sub", write=False)
    assert res1["healthy"] is False
    assert any(item["code"] == "malformed_readme_markers" for item in res1["issues"])
    readme.unlink()

    # 2. 移除嵌套子项目的 parent_id，直接 project status 也必须报 parent_id_mismatch
    pdoc = storage.read_doc(sub / "project.yaml")
    pdoc.pop("parent_id")
    storage.write_doc(sub / "project.yaml", pdoc)
    res2 = agg.aggregate_project(repo, "sub", write=False)
    assert res2["healthy"] is False
    assert any(item["code"] == "parent_id_mismatch" for item in res2["issues"])


def test_readonly_status_creates_no_lock_and_detects_updated_at_tamper(tmp_path):
    repo = _init_repo(tmp_path)
    pdir = storage.create_managed_project(repo, "ro", title="只读锁检查")
    storage.create_managed_task(repo, "ro", "t1", title="任务一")
    agg.aggregate_project(repo, "ro", write=True)
    lock_file = repo / ".verilantern" / ".vl-managed-init.lock"
    if lock_file.exists():
        lock_file.unlink()
    agg.aggregate_repository(repo, write=False)
    assert not lock_file.exists()

    # 篡改派生 status.json 中的 updated_at 必须被检测为过期
    status_path = pdir / "status.json"
    tampered = storage.read_doc(status_path)
    tampered["updated_at"] = "2099-01-01"
    storage.write_doc(status_path, tampered)
    assert "ro" in agg.check_derived_freshness(repo)


def test_unverified_runtime_pass_never_pollutes_managed_acceptance(tmp_path):
    from verilantern.core.doc_bridge import bind_task

    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    ws = storage.init_workspace(tmp_path / "ws")
    storage.create_project(ws, "rtproj", repo, "python", ["a.py"])
    rt_task = storage.create_task(ws, "rtproj", "rttask")

    storage.create_managed_project(repo, "mproj", title="托管")
    storage.create_managed_task(repo, "mproj", "mtask", title="任务", prompt="验收需求")
    bind_task(repo, "mproj", "mtask", ws, "rtproj", "rttask")

    # 在运行时写入未通过托管回链核验的伪造/未链接 state.json acceptance=pass
    storage.write_doc(rt_task / "state.json", {
        "schema_version": 1, "task_id": "rttask", "revision": 1, "status": "completed", "nodes": {},
        "acceptance": {"verdict": "pass", "gate_ids": ["fake"]},
        "integration": {"status": "merged"},
    })
    res = agg.aggregate_project(repo, "mproj", workspace=ws, write=False)
    task_entry = res["summary"]["tasks"]["mtask"]
    assert task_entry["acceptance"]["verdict"] != "pass"
    assert task_entry["integration"]["status"] == "unknown"
    assert res["summary"]["acceptance_counts"].get("pass", 0) == 0
    obs = task_entry["runtime_observation"]
    assert obs["verified_link"] is False
    assert "acceptance" not in obs
    assert "integration" not in obs



