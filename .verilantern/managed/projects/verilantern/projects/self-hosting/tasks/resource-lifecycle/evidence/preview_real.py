"""记录基线整合遗留资源。所有仓库和 Workspace 操作均为只读。"""

import hashlib
import json
import os
from pathlib import Path

from verilantern.core import git_manager as git
from verilantern.core import storage
from verilantern.core.resources import git_worktrees, measure, preview
from verilantern.core.task_status import runtime_task_status


def main():
    repo = Path.cwd().resolve()
    project_root = repo / ".verilantern/managed/projects/verilantern/projects/self-hosting"
    history = project_root / "tasks/git-baseline-consolidation"
    source = history / "artifacts/pilot-candidates.bundle"
    oracle = "refs/heads/codex/self-hosting-oracle"
    oracle_commit = git._git(repo, "rev-parse", oracle)
    main_commit = git._git(repo, "rev-parse", "refs/heads/main")
    before = git_worktrees(repo)
    output = {"base": main_commit, "bundle": {"path": str(source),
              "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "verified": git._git(repo, "bundle", "verify", str(source)),
              "heads": git._git(repo, "bundle", "list-heads", str(source)).splitlines()},
              "workspaces": [], "other_resources": []}
    bundle_heads = [row.split()[0] for row in output["bundle"]["heads"]]
    profiles = (("self-hosting", "self-hosting-20261207-646988f7"),
                ("self-hosting-refinement", "self-hosting-refinement-20261207-927e8977"))
    for project_id, folder in profiles:
        workspace = Path(os.environ["LOCALAPPDATA"]) / "VeriLantern" / folder
        manifest = workspace / "projects" / project_id / "project.yaml"
        registration_before = manifest.read_bytes()
        project = storage.load_project(workspace, project_id)
        task = storage.task_path(workspace, project_id, "runtime-self-hosting-pilot")
        status = runtime_task_status(task)
        details = preview(workspace, project, task, status)
        for resource in details["resources"]:
            if resource["kind"] in {"git-branch", "git-worktree"}:
                commit = (git._git(repo, "rev-parse", resource["path"]) if resource["kind"] == "git-branch"
                          else git._git(Path(resource["path"]), "rev-parse", "HEAD"))
                resource.update(commit=commit, ancestor_of_main=git._contains(repo, main_commit, commit))
                resource["source_attested_in_baseline_bundle"] = any(
                    git._contains(repo, tip, commit) for tip in bundle_heads)
        output["workspaces"].append({
            "path": str(workspace), "project": project["repository"], "status": status,
            "sizes_excluding_worktrees": measure(workspace, exclude=(workspace / "worktrees",)),
            "reclaimable": False, "estimated_release_bytes": 0,
            "dependencies": [str(manifest), str(task / "software")],
            "archive": "源码 bundle 已校验。任务回执、注册和运行时配置仍由本 Workspace 持有。",
            **details,
        })
        assert registration_before == manifest.read_bytes()
    output["other_resources"].append({
        "path": oracle, "commit": oracle_commit, "ancestor_of_main": git._contains(repo, main_commit, oracle_commit),
        "dependencies": [name for name, _ in profiles],
        "archive": "源码历史由 main 持有。V1 注册的集成目标仍隐式使用 base_ref。",
        "reclaimable": False, "estimated_release_bytes": 0,
    })
    v1 = next(row for row in before if Path(row["worktree"]).name == "VeriLantern-v1")
    old = Path(v1["worktree"])
    retained = old / ".verilantern/evidence"
    output["other_resources"].append({
        "path": str(old), "commit": v1["HEAD"],
        "ancestor_of_main": git._contains(repo, main_commit, v1["HEAD"]),
        **measure(old), "evidence_sizes": measure(retained),
        "dependencies": [str(retained), "P4–P7 历史证据与嵌套 Workspace"],
        "archive": "托管仓库有历史报告，旧工作树保有原始本地文件。",
        "reclaimable": False, "estimated_release_bytes": 0,
    })
    assert before == git_worktrees(repo)
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
