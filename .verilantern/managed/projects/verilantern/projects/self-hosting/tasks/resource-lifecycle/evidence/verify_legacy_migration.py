"""在隔离仓库与真实历史记录副本中验证最小迁移、归档、状态查询和资源释放。

不修改真实仓库、真实自举 Workspace 或旧 V1 工作树。
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from verilantern.cli import _parser
from verilantern.core import git_manager as git
from verilantern.core import resources, storage
from verilantern.core.task_status import runtime_task_status
from verilantern.domains import software
from verilantern.task_cli import dispatch


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_hashes(root: Path, *, exclude_dirs=("worktrees",)) -> dict[str, str]:
    result = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(root)
        if rel.parts and rel.parts[0] in exclude_dirs:
            continue
        result[rel.as_posix()] = _sha256(item)
    return result


def _run_cli(*argv: str) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path.cwd().resolve() / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "verilantern", *argv],
        capture_output=True, text=True, encoding="utf-8", env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"CLI 失败 ({proc.returncode}) {' '.join(argv)}: {proc.stdout}\n{proc.stderr}")
    return proc.returncode, proc.stdout


def _copy_workspace_to_replica(real_ws: Path, dest_ws: Path, project_id: str, real_repo: Path,
                               replica_repo: Path, replica_common: Path):
    """复制真实历史 Workspace（不含 worktrees），将副本绑定到隔离仓库以模拟真实历史协议。"""
    shutil.copytree(real_ws, dest_ws, ignore=shutil.ignore_patterns("worktrees", "*.lock"))
    project_file = dest_ws / "projects" / project_id / "project.yaml"
    project_doc = storage.read_doc(project_file)
    project_doc["repository"]["path"] = str(replica_repo)
    project_doc["repository"]["common_dir"] = str(replica_common)
    storage.write_doc(project_file, project_doc)

    # 仅在构建隔离测试夹具时同步副本 inputs.json 中的仓库路径，并在迁移前重新冻结副本夹具基线。
    task_dir = dest_ws / "projects" / project_id / "tasks" / "runtime-self-hosting-pilot"
    latest_path = task_dir / "software" / "latest.json"
    latest = storage.read_doc(latest_path)
    archive_dir = task_dir / latest["archive"]
    inputs_path = archive_dir / "inputs.json"
    inputs = storage.read_doc(inputs_path)
    inputs["project"]["repository"]["path"] = str(replica_repo)
    inputs["project"]["repository"]["common_dir"] = str(replica_common)
    storage.write_doc(inputs_path, inputs)
    new_input_sha = software._key(inputs)
    new_inputs_file_sha = _sha256(inputs_path)

    receipt_path = archive_dir / "receipt.json"
    receipt = storage.read_doc(receipt_path)
    receipt["files"]["inputs.json"] = new_inputs_file_sha
    storage.write_doc(receipt_path, receipt)
    latest["input_sha256"] = new_input_sha

    if "checkpoint" in latest:
        cp_path = archive_dir / latest["checkpoint"]
        cp = storage.read_doc(cp_path)
        cp["files"]["inputs.json"] = new_inputs_file_sha
        storage.write_doc(cp_path, cp)
        latest["checkpoint_sha256"] = _sha256(cp_path)
        latest["receipt_sha256"] = _sha256(receipt_path)
        result_path = archive_dir / "result.json"
        if result_path.exists():
            storage.write_doc(result_path, latest)
    storage.write_doc(latest_path, latest)


def main():
    real_repo = Path.cwd().resolve()
    real_before_wts = resources.git_worktrees(real_repo)
    real_refs_before = git._git(real_repo, "show-ref")

    local_app = Path(os.environ["LOCALAPPDATA"]) / "VeriLantern"
    real_ws1 = local_app / "self-hosting-20261207-646988f7"
    real_ws2 = local_app / "self-hosting-refinement-20261207-927e8977"
    real_ws1_hashes_before = _snapshot_hashes(real_ws1)
    real_ws2_hashes_before = _snapshot_hashes(real_ws2)

    with TemporaryDirectory(prefix="vl-") as tmp:
        root = Path(tmp).resolve()
        replica_repo = root / "r"
        git._git(root, "clone", "--quiet", "--no-hardlinks", str(real_repo), str(replica_repo))
        # 复制真实仓库中的历史分支引用（main、oracle 与四个运行时分支）。
        refs_to_mirror = [
            ("refs/heads/main", "0982981f50151d732925bb6e598f41a7aaac8707"),
            ("refs/heads/codex/self-hosting-oracle", "f5c0d2f74ae077fd6d7ecca153877a2f174c4228"),
            ("refs/heads/vl/self-hosting/runtime-self-hosting-pilot/integration",
             "d3c67ea88ab063db93efb0529353a219eb122b35"),
            ("refs/heads/vl/self-hosting/runtime-self-hosting-pilot/python-a6465258159686372200",
             "05444ddfcc0bd9437b7d977cc83639c89ae07978"),
            ("refs/heads/vl/self-hosting-refinement/runtime-self-hosting-pilot/integration",
             "f5c0d2f74ae077fd6d7ecca153877a2f174c4228"),
            ("refs/heads/vl/self-hosting-refinement/runtime-self-hosting-pilot/python-a108182099294833331",
             "a6b0ab3b610ec87c11107061f8dd3842bac9d790"),
        ]
        git._git(replica_repo, "fetch", "--no-tags", str(real_repo),
                 *[f"{sha}:{ref}" for ref, sha in refs_to_mirror])
        git._git(replica_repo, "remote", "remove", "origin")
        git._git(replica_repo, "checkout", "--quiet", "main")
        replica_common = (replica_repo / ".git").resolve()

        ws1 = root / "w1"
        ws2 = root / "w2"
        _copy_workspace_to_replica(real_ws1, ws1, "self-hosting", real_repo, replica_repo, replica_common)
        _copy_workspace_to_replica(real_ws2, ws2, "self-hosting-refinement", real_repo, replica_repo, replica_common)

        # 在隔离副本中重建四个对应的运行时 Worktree。
        wt_specs = [
            (ws1 / "worktrees/self-hosting/runtime-self-hosting-pilot/integration",
             "vl/self-hosting/runtime-self-hosting-pilot/integration"),
            (ws1 / "worktrees/self-hosting/runtime-self-hosting-pilot/python-a6465258159686372200",
             "vl/self-hosting/runtime-self-hosting-pilot/python-a6465258159686372200"),
            (ws2 / "worktrees/self-hosting-refinement/runtime-self-hosting-pilot/integration",
             "vl/self-hosting-refinement/runtime-self-hosting-pilot/integration"),
            (ws2 / "worktrees/self-hosting-refinement/runtime-self-hosting-pilot/python-a108182099294833331",
             "vl/self-hosting-refinement/runtime-self-hosting-pilot/python-a108182099294833331"),
        ]
        for wt_path, branch in wt_specs:
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            git._git(replica_repo, "worktree", "add", "--quiet", str(wt_path), branch)

        # 冻结迁移前副本哈希，确认迁移不会修改任何既有注册或验收文件。
        ws1_pre_hashes = _snapshot_hashes(ws1)
        ws2_pre_hashes = _snapshot_hashes(ws2)

        # 1. 迁移前预演：应全部不可回收（与真实预演行为一致）。
        _, pre_ws1_out = _run_cli("task", "resources", "self-hosting", "runtime-self-hosting-pilot",
                                  "--workspace", str(ws1), "preview")
        _, pre_ws2_out = _run_cli("task", "resources", "self-hosting-refinement", "runtime-self-hosting-pilot",
                                  "--workspace", str(ws2), "preview")
        pre_ws1 = json.loads(pre_ws1_out)
        pre_ws2 = json.loads(pre_ws2_out)
        assert all(not r["reclaimable"] for r in pre_ws1["resources"])
        assert all(not r["reclaimable"] for r in pre_ws2["resources"])

        # 2. 执行最小非破坏性迁移与归档。
        _, mig1_out = _run_cli("project", "migrate-target", "self-hosting",
                               "--workspace", str(ws1), "--target-ref", "main")
        _, mig2_out = _run_cli("project", "migrate-target", "self-hosting-refinement",
                               "--workspace", str(ws2), "--target-ref", "main")
        _, arch1_out = _run_cli("task", "resources", "self-hosting", "runtime-self-hosting-pilot",
                                "--workspace", str(ws1), "archive-failed", "--full")
        _, int2_out = _run_cli("task", "integrate", "self-hosting-refinement", "runtime-self-hosting-pilot",
                               "--workspace", str(ws2), "--record-existing")
        mig1 = json.loads(mig1_out)
        mig2 = json.loads(mig2_out)
        arch1 = json.loads(arch1_out)
        int2 = json.loads(int2_out)
        assert int2["status"] == "merged" and int2["reason"] == "already_contains_verified"
        assert arch1["mode"] == "full" and arch1["candidate_commit"] == "05444ddfcc0bd9437b7d977cc83639c89ae07978"

        # 核对既有历史文件字节哈希全部原样保留。
        ws1_post_hashes = _snapshot_hashes(ws1)
        ws2_post_hashes = _snapshot_hashes(ws2)
        for rel, digest in ws1_pre_hashes.items():
            assert ws1_post_hashes.get(rel) == digest, f"WS1 历史文件被修改: {rel}"
        for rel, digest in ws2_pre_hashes.items():
            assert ws2_post_hashes.get(rel) == digest, f"WS2 历史文件被修改: {rel}"

        # 3. 迁移后预演：四个工作树与四个临时分支全部转为可回收。
        _, post_ws1_out = _run_cli("task", "resources", "self-hosting", "runtime-self-hosting-pilot",
                                   "--workspace", str(ws1), "preview")
        _, post_ws2_out = _run_cli("task", "resources", "self-hosting-refinement", "runtime-self-hosting-pilot",
                                   "--workspace", str(ws2), "preview")
        post_ws1 = json.loads(post_ws1_out)
        post_ws2 = json.loads(post_ws2_out)
        ws1_reclaimable = [r for r in post_ws1["resources"] if r["reclaimable"]]
        ws2_reclaimable = [r for r in post_ws2["resources"] if r["reclaimable"]]
        assert len([r for r in ws1_reclaimable if r["kind"] == "git-worktree"]) == 2
        assert len([r for r in ws1_reclaimable if r["kind"] == "git-branch"]) == 2
        assert len([r for r in ws2_reclaimable if r["kind"] == "git-worktree"]) == 2
        assert len([r for r in ws2_reclaimable if r["kind"] == "git-branch"]) == 2

        # 4. 在隔离副本中实际释放四个工作树、四个临时分支和旧 oracle 分支，并执行 GC。
        for wt_path, branch in wt_specs:
            git._git(replica_repo, "worktree", "remove", str(wt_path))
            git._git(replica_repo, "branch", "-D", branch)
        git._git(replica_repo, "branch", "-d", "codex/self-hosting-oracle")
        git._git(replica_repo, "reflog", "expire", "--expire=now", "--all")
        git._git(replica_repo, "gc", "--prune=now")
        assert len(resources.git_worktrees(replica_repo)) == 1
        assert git._git(replica_repo, "for-each-ref", "refs/heads/vl") == ""
        assert git._git(replica_repo, "for-each-ref", "refs/heads/codex/self-hosting-oracle") == ""

        # 验证被拒提交已从隔离仓库 GC 清除，恢复完全依赖完整归档 bundle。
        gc_removed_rejected = False
        try:
            git._git(replica_repo, "cat-file", "-e", "05444ddfcc0bd9437b7d977cc83639c89ae07978")
        except ValueError:
            gc_removed_rejected = True
        assert gc_removed_rejected

        # 5. 释放后验证状态查询、报告查询、历史复用与完整归档恢复。
        _, st1_out = _run_cli("task", "status", "self-hosting", "runtime-self-hosting-pilot",
                              "--workspace", str(ws1), "--json")
        _, rpt1_out = _run_cli("task", "report", "self-hosting", "runtime-self-hosting-pilot",
                               "--workspace", str(ws1))
        restored_dir = root / "restored-rejected"
        _, rest1_out = _run_cli("task", "resources", "self-hosting", "runtime-self-hosting-pilot",
                                "--workspace", str(ws1), "restore-failed", str(restored_dir))

        _, st2_out = _run_cli("task", "status", "self-hosting-refinement", "runtime-self-hosting-pilot",
                              "--workspace", str(ws2), "--json")
        _, st2_rev1_out = _run_cli("task", "status", "self-hosting-refinement", "runtime-self-hosting-pilot",
                                   "--workspace", str(ws2), "--json", "--revision", "1")
        _, rpt2_out = _run_cli("task", "report", "self-hosting-refinement", "runtime-self-hosting-pilot",
                               "--workspace", str(ws2))
        _, rpt2_rev1_out = _run_cli("task", "report", "self-hosting-refinement", "runtime-self-hosting-pilot",
                                    "--workspace", str(ws2), "--revision", "1")

        st1 = json.loads(st1_out)
        rest1 = json.loads(rest1_out)
        st2 = json.loads(st2_out)
        st2_rev1 = json.loads(st2_rev1_out)
        assert st1["execution"]["status"] == "blocked" and st1["execution"].get("terminal") is True
        assert st1["acceptance"]["verdict"] == "fail"
        assert st1["resources"] == {"status": "failed_archived", "mode": "full"}
        assert rest1["candidate_commit"] == "05444ddfcc0bd9437b7d977cc83639c89ae07978"
        assert git.revision(restored_dir)["commit"] == "05444ddfcc0bd9437b7d977cc83639c89ae07978"

        assert st2["execution"]["status"] == "completed"
        assert st2["acceptance"]["verdict"] == "pass"
        assert st2["integration"]["status"] == "merged"
        assert st2["integration"]["archive_ref"].startswith(
            "refs/verilantern/archive/self-hosting-refinement/runtime-self-hosting-pilot/"
        )
        assert st2["resources"]["status"] == "archived"
        assert st2_rev1["integration"]["archive_ref"] == st2["integration"]["archive_ref"]
        assert "a6b0ab3b610ec87c11107061f8dd3842bac9d790" in rpt2_out
        assert st2["integration"]["archive_ref"] in rpt2_rev1_out

        # 验证释放后仍可调用 load_project 且 start_python 直接复用历史已集成结果（不重建工作树）。
        p1 = storage.load_project(ws1, "self-hosting")
        p2 = storage.load_project(ws2, "self-hosting-refinement")
        assert git.project_target(p1, workspace=ws1)[1] == "refs/heads/main"
        assert git.project_target(p2, workspace=ws2)[1] == "refs/heads/main"
        t2 = storage.task_path(ws2, "self-hosting-refinement", "runtime-self-hosting-pilot")
        reused = software.start_python(t2, ws2, p2, trusted_local=True)
        assert reused["status"] == "completed" and reused["integration_status"] == "merged"
        assert len(resources.git_worktrees(replica_repo)) == 1

        source_files = (
            "src/verilantern/core/git_manager.py",
            "src/verilantern/core/storage.py",
            "src/verilantern/core/resources.py",
            "src/verilantern/core/task_status.py",
            "src/verilantern/task_cli.py",
            "src/verilantern/domains/software.py",
            "src/verilantern/domains/digital_ic/delivery.py",
        )
        summary = {
            "status": "pass",
            "source_sha256": {rel: _sha256(real_repo / rel) for rel in source_files},
            "replica_pre_migration": {
                "ws1_reclaimable_count": sum(1 for r in pre_ws1["resources"] if r["reclaimable"]),
                "ws2_reclaimable_count": sum(1 for r in pre_ws2["resources"] if r["reclaimable"]),
            },
            "migrations": {
                "ws1_target": mig1,
                "ws2_target": mig2,
                "ws1_failed_archive": arch1,
                "ws2_delivery_reconcile": int2,
            },
            "original_files_unchanged": {
                "ws1_checked_files": len(ws1_pre_hashes),
                "ws2_checked_files": len(ws2_pre_hashes),
                "all_sha256_preserved": True,
            },
            "replica_post_migration_preview": {
                "ws1_reclaimable_worktrees": [
                    {"path": Path(r["path"]).name, "logical_bytes": r["logical_bytes"],
                     "allocated_bytes": r["allocated_bytes"], "estimated_release_bytes": r["estimated_release_bytes"],
                     "archive": r["archive"]}
                    for r in ws1_reclaimable if r["kind"] == "git-worktree"
                ],
                "ws1_reclaimable_branches": [r["path"] for r in ws1_reclaimable if r["kind"] == "git-branch"],
                "ws2_reclaimable_worktrees": [
                    {"path": Path(r["path"]).name, "logical_bytes": r["logical_bytes"],
                     "allocated_bytes": r["allocated_bytes"], "estimated_release_bytes": r["estimated_release_bytes"],
                     "archive": r["archive"]}
                    for r in ws2_reclaimable if r["kind"] == "git-worktree"
                ],
                "ws2_reclaimable_branches": [r["path"] for r in ws2_reclaimable if r["kind"] == "git-branch"],
                "total_estimated_release_bytes": sum(r["estimated_release_bytes"] for r in ws1_reclaimable + ws2_reclaimable),
            },
            "post_release_verification": {
                "remaining_worktrees": len(resources.git_worktrees(replica_repo)),
                "vl_branches_remaining": 0,
                "oracle_branch_removed": True,
                "rejected_commit_gc_pruned_from_repo": gc_removed_rejected,
                "ws1_status": st1,
                "ws1_restored_commit": rest1["candidate_commit"],
                "ws2_status": st2,
                "ws2_reused_without_recreating_worktree": True,
            },
        }

    # 最终核对：真实仓库、真实分支、真实工作树与真实自举 Workspace 均零改动。
    assert resources.git_worktrees(real_repo) == real_before_wts
    assert git._git(real_repo, "show-ref") == real_refs_before
    assert _snapshot_hashes(real_ws1) == real_ws1_hashes_before
    assert _snapshot_hashes(real_ws2) == real_ws2_hashes_before
    summary["real_environment_untouched"] = True
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
