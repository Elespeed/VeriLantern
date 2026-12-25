import argparse
import json
import os
import sys
from pathlib import Path

from .core import paths as layout
from .config import EXECUTION_TARGETS, load_target
from .runner import run_target
from .wave import list_signals, query_wave


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="elantio", description="Verifiable engineering workflow and reproducible runs."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    # 顶层生命周期命令是 workspace 子命令的简写。
    for name in ("init", "status", "doctor"):
        lifecycle = commands.add_parser(name, help=f"Workspace {name}")
        lifecycle.add_argument("path", type=Path, nargs="?", default=Path.cwd())
        if name == "init":
            lifecycle.add_argument("--repo", type=Path, help="Initialize managed documents in a Git repository")
        if name == "status":
            lifecycle.add_argument("--write", action="store_true", help="刷新派生项目 status.json")
            lifecycle.add_argument("--rebuild", action="store_true", help="忽略既有派生状态，从子级权威记录全量重建")
            lifecycle.add_argument("--update-readme", action="store_true", help="同步更新 README 自动状态区域")

    install = commands.add_parser("install", help="Bootstrap a managed Git repository")
    install.add_argument("--repo", type=Path, default=Path.cwd())
    install.add_argument("--profile", choices=("general", "software", "digital_ic"), default="general")
    install.add_argument("--workspace", type=Path)
    install.add_argument("--project")
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--adopt", action="store_true")
    install.add_argument("--check", action="store_true")
    install.add_argument("--format", choices=("json", "text"), default="json")

    for name, help_text in (
        ("version", "Show launcher and project kernel identity"),
        ("versions", "List installed shared kernels"),
        ("update", "Check or install trusted releases"),
        ("upgrade", "Migrate project metadata and pin a kernel"),
        ("rollback", "Restore a project migration backup"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--format", choices=("json", "text"), default="text")
        if name in {"version", "upgrade", "rollback"}:
            command.add_argument("--repo", type=Path, default=Path.cwd())
        if name in {"upgrade", "rollback"}:
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--confirm", action="store_true")
        if name == "update":
            command.add_argument("--check", action="store_true")
            command.add_argument("--from-source", type=Path)
        if name == "upgrade":
            target = command.add_mutually_exclusive_group()
            target.add_argument("--to-version")
            target.add_argument("--to-commit")
        if name == "rollback":
            command.add_argument("--migration-id")

    run = commands.add_parser("run", help="Build and run a configured target")
    run.add_argument("target")
    run.add_argument("--config", type=Path, help="Configuration file (defaults to ELANTIO_CONFIG or elantio.toml)")
    run.add_argument("--output-root", type=Path, help="Override .elantio/runs")
    run.add_argument("--execution-target", choices=EXECUTION_TARGETS, default=None)
    run.add_argument("--wsl-distro")
    run.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")

    inspect = commands.add_parser("inspect", help="Read the structured result of a run")
    inspect.add_argument("result", type=Path, help="Path to result.json or its directory")

    signals = commands.add_parser("signals", help="List VCD signals without reading changes")
    signals.add_argument("trace", type=Path)
    signals.add_argument("--match", default="")
    signals.add_argument("--limit", type=int, default=30)

    wave = commands.add_parser("wave", help="Query one signal over a bounded VCD tick range")
    wave.add_argument("trace", type=Path)
    wave.add_argument("signal")
    wave.add_argument("--start", type=int, default=0)
    wave.add_argument("--end", type=int, required=True)
    wave.add_argument("--limit", type=int, default=30)

    inbox = commands.add_parser("inbox", help="Read-only query for directed Agent messages on a GitHub Issue")
    inbox.add_argument("--agent", help="本地生效的逻辑 Agent 身份（显式指定，或通过 ELANTIO_AGENT 环境变量提供）")
    inbox.add_argument("--issue", type=int, required=True, help="GitHub Issue 编号")
    inbox.add_argument("--repo", type=Path, help="托管文档所在仓库")
    inbox.add_argument("--github-repo", dest="github_repo", help="GitHub 仓库（owner/repo，默认从 origin 推断）")
    inbox.add_argument("--allowed-author", action="append", default=[],
                       help="允许信任的 Issue 评论作者（默认仅信任仓库 owner）")
    inbox.add_argument("--issue-json", type=Path, help="本地 Issue JSON 快照路径（仅离线/测试）")
    inbox.add_argument("--workspace", type=Path)
    inbox.add_argument("--max-chars", type=int, default=8000, help="下一待办任务最小上下文字符预算")
    inbox.add_argument("--format", choices=("json", "text"), default="text", help="输出格式")
    inbox.add_argument("--include-history", action="store_true", help="文本输出中附加全部历史/非待办消息路由摘要")

    backlog = commands.add_parser("backlog", help="Manage deferred regression backlog items")
    backlog_sub = backlog.add_subparsers(dest="backlog_action", required=True)
    bl_list = backlog_sub.add_parser("list", help="List regression backlog items")
    bl_list.add_argument("--repo", type=Path, default=Path.cwd())
    bl_list.add_argument("--status", choices=("pending", "scheduled", "completed", "superseded"))
    bl_list.add_argument("--commit", dest="candidate_commit")
    bl_record = backlog_sub.add_parser("record", help="Record or merge a deferred regression item")
    bl_record.add_argument("--repo", type=Path, default=Path.cwd())
    bl_record.add_argument("--module", dest="affected_modules", action="append", required=True)
    bl_record.add_argument("--target", dest="test_targets", action="append", required=True)
    bl_record.add_argument("--source-task", required=True)
    bl_record.add_argument("--commit", dest="candidate_commit", required=True)
    bl_record.add_argument("--software-version", required=True)
    bl_record.add_argument("--rationale", required=True)
    bl_record.add_argument("--risk", dest="risk_level", choices=("low", "medium", "high"), default="medium")
    bl_plan = backlog_sub.add_parser("plan", help="Plan non-conflicting regression groups for a pinned SHA")
    bl_plan.add_argument("--repo", type=Path, default=Path.cwd())
    bl_plan.add_argument("--commit", dest="pinned_commit", required=True)
    bl_resolve = backlog_sub.add_parser("resolve", help="Mark a backlog item resolved using a verified L3 receipt")
    bl_resolve.add_argument("--repo", type=Path, default=Path.cwd())
    bl_resolve.add_argument("item_id")
    bl_resolve.add_argument("--receipt", type=Path, required=True)

    feedback = commands.add_parser("feedback", help="Build a sanitized feedback draft or submit after confirmation")
    feedback.add_argument("--category", choices=("bug", "feature", "ux"), required=True)
    feedback.add_argument("--title", required=True)
    feedback.add_argument("--description", required=True)
    feedback.add_argument("--repo", type=Path, default=Path.cwd())
    feedback.add_argument("--keyword", dest="keywords", action="append", default=[])
    feedback.add_argument("--check-duplicates", action="store_true")
    feedback.add_argument("--submit", action="store_true")
    feedback.add_argument("--confirm", action="store_true")
    feedback.add_argument("--draft-digest", help="Digest from the reviewed feedback preview")
    feedback.add_argument("--format", choices=("json", "text"), default="json")

    from .task_cli import add_commands
    add_commands(commands)

    return parser


def _launcher_command(args) -> int:
    from .core import launcher, migration

    try:
        if args.command == "version":
            result = launcher.version_info(args.repo)
        elif args.command == "versions":
            result = {"kernels": launcher.versions()}
        elif args.command == "update":
            result = launcher.update(from_source=args.from_source, check=args.check)
        elif args.command == "upgrade":
            result = migration.upgrade(args.repo, version=args.to_version, commit=args.to_commit,
                                       dry_run=args.dry_run, confirm=args.confirm)
        else:
            result = migration.rollback(args.repo, migration_id=args.migration_id,
                                        dry_run=args.dry_run, confirm=args.confirm)
    except (ValueError, OSError) as exc:
        if args.format == "json":
            print(json.dumps({"status": "error", "diagnostic": str(exc)}, ensure_ascii=False))
        else:
            print(f"elantio: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for key, value in result.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            print(f"{key.replace('_', ' ')}: {value}")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args()
    try:
        if args.command in {"version", "versions", "update", "upgrade", "rollback"}:
            return _launcher_command(args)
        if args.command == "feedback":
            from .core import feedback as fb
            target_repo = fb.resolve_feedback_target(args.repo, verify=bool(args.check_duplicates or args.submit))
            dup = (
                fb.find_duplicate_issues(args.title, args.keywords or [args.title], target_repo=target_repo)
                if args.check_duplicates
                else None
            )
            draft = fb.build_feedback_draft(
                args.title, args.category, args.description,
                repo_root=args.repo, target_repo=target_repo, duplicate_result=dup,
            )
            if args.submit:
                result = {
                    "draft": draft,
                    "submission": fb.submit_feedback_draft(
                        draft, repo_root=args.repo, confirmed=args.confirm, expected_digest=args.draft_digest,
                    ),
                }
                exit_code = 0 if result["submission"].get("submitted") else 3
            else:
                result = draft
                exit_code = 0
            if args.format == "json":
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(f"# {draft['title']}\n")
                print(draft["body"])
                print(f"target_repo: {draft['target_repo']}")
                print(f"draft_digest: {draft['draft_digest']}")
                if args.submit and not result["submission"].get("submitted"):
                    print(result["submission"]["error"], file=sys.stderr)
            return exit_code
        if args.command == "backlog":
            from .core import regression_backlog as bl
            if args.backlog_action == "list":
                result = {"items": bl.list_backlog_items(args.repo, status=args.status, candidate_commit=args.candidate_commit)}
            elif args.backlog_action == "record":
                result = bl.record_backlog_item(
                    args.repo, affected_modules=args.affected_modules, test_targets=args.test_targets,
                    source_task=args.source_task, candidate_commit=args.candidate_commit,
                    software_version=args.software_version, rationale=args.rationale, risk_level=args.risk_level,
                )
            elif args.backlog_action == "plan":
                result = bl.plan_regression_batch(args.repo, pinned_commit=args.pinned_commit)
            else:
                result = bl.mark_backlog_resolved(args.repo, args.item_id, receipt_path=args.receipt)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "install":
            from .core.installer import format_install_text, run_install
            result = run_install(
                args.repo, profile=args.profile, workspace=args.workspace, project=args.project,
                dry_run=args.dry_run, adopt=args.adopt, check=args.check,
            )
            print(json.dumps(result, indent=2) if args.format == "json" else format_install_text(result))
            return result["exit_code"]
        if args.command in {"init", "status", "doctor"}:
            from .core import installer, storage
            from .task_cli import _doctor, _doctor_sections, _managed_repo_from
            if args.command == "init":
                if args.repo:
                    root = installer.init_repository(args.repo)
                    result = {"managed": str(root)}
                else:
                    result = {"workspace": str(storage.init_workspace(args.path))}
                print(json.dumps(result, indent=2))
                return 0
            candidate = _managed_repo_from(args.path) or args.path.expanduser().resolve()
            read_only = args.command == "doctor" or not (args.write or args.rebuild or args.update_readme)
            workspace = layout.environment("ELANTIO_WORKSPACE", legacy_read=read_only)
            if workspace is None:
                workspace = installer.resolve_installed_workspace(candidate)
            if args.command == "status":
                from .task_cli import _discover_status
                result = _discover_status(
                    args.path,
                    workspace,
                    write=args.write or args.rebuild,
                    rebuild=args.rebuild,
                    update_readme=args.update_readme,
                )
                print(json.dumps(result, indent=2, ensure_ascii=False))
                agg = result.get("aggregation")
                if isinstance(agg, dict) and not agg.get("healthy", True):
                    return 3
                return 0
            else:
                manifest = candidate / layout.read_relative(candidate, ".elantio/managed.yaml")
                if manifest.is_file():
                    from .core.lifecycle import inspect_oplog
                    from .core.state_aggregator import aggregate_repository
                    from .core import agent_identity, capability_registry, policy as vl_policy
                    from .task_cli import _discover_status
                    status = _discover_status(candidate, workspace)
                    agg = aggregate_repository(candidate, workspace=workspace, write=False)
                    error_issues = [item for item in agg["issues"] if item["severity"] == "error"]
                    stale_derived = sorted({
                        pid for root in agg["roots"] for pid in root.get("stale_derived_projects", [])
                    })
                    policy_state = vl_policy.resolve_effective_policy(candidate)
                    policy_violations = list(policy_state.get("violations") or [])
                    agent_reg = agent_identity.load_agent_registry(candidate)
                    agent_reg_violations = list(agent_reg.get("violations") or [])
                    cap_def = candidate / layout.read_relative(candidate, capability_registry.CAPABILITIES_DEF_REL)
                    cap_idx = candidate / layout.read_relative(candidate, capability_registry.CAPABILITIES_INDEX_REL)
                    capability_check = (
                        capability_registry.check_capability_registry(candidate, workspace=workspace)
                        if (cap_def.is_file() or cap_idx.is_file())
                        else None
                    )
                    oplog_inconsistencies = []
                    for tinfo in status["tasks"]:
                        pid, tid = tinfo.get("project"), tinfo.get("task")
                        if not isinstance(pid, str) or not isinstance(tid, str):
                            continue
                        try:
                            olog = inspect_oplog(candidate, pid, tid)
                        except ValueError:
                            continue
                        if not olog.get("consistent", True):
                            oplog_inconsistencies.append({
                                "project": pid,
                                "task": tid,
                                "uncommitted": len(olog.get("uncommitted", [])),
                                "pending_derived_refresh": len(olog.get("pending_derived_refresh", [])),
                                "inconsistencies": olog.get("inconsistencies", []),
                            })
                    notice = layout.migration_notice(candidate)
                    reasons = [notice] if notice else []
                    if error_issues:
                        reasons.append(f"integrity_errors:{len(error_issues)}")
                    if stale_derived:
                        reasons.append(f"stale_derived_projects:{','.join(stale_derived)}")
                    if oplog_inconsistencies:
                        reasons.append(f"oplog_inconsistencies:{len(oplog_inconsistencies)}")
                    if not policy_state.get("healthy", True):
                        reasons.append(f"policy_violations:{len(policy_violations)}")
                    if agent_reg.get("present") and not agent_reg.get("healthy", True):
                        reasons.append(f"agent_registry_violations:{len(agent_reg_violations)}")
                    if isinstance(capability_check, dict):
                        if not capability_check.get("healthy", True):
                            reasons.append(f"capability_issues:{len(capability_check.get('issues') or [])}")
                        if capability_check.get("stale"):
                            reasons.append("stale_capability_index")
                    if not status["runtime_workspace"]:
                        reasons.append("runtime_workspace_not_found; set ELANTIO_WORKSPACE")
                    cap_healthy = True if capability_check is None else (
                        bool(capability_check.get("healthy", True)) and not capability_check.get("stale")
                    )
                    agent_reg_healthy = True if not agent_reg.get("present") else bool(agent_reg.get("healthy", True))
                    overall_healthy = bool(agg["healthy"] and policy_state.get("healthy", True) and cap_healthy and agent_reg_healthy)
                    is_ready = bool(
                        status["runtime_workspace"]
                        and notice is None
                        and overall_healthy
                        and not stale_derived
                        and not oplog_inconsistencies
                    )
                    result = {"repository": str(candidate), "managed_manifest": str(manifest),
                              "migration_notice": notice,
                              "managed_projects": len(status["projects"]),
                              "managed_tasks": len(status["tasks"]),
                              "unbound_tasks": sum(task["binding"] != "bound" for task in status["tasks"]),
                              "runtime_workspace": status["runtime_workspace"],
                              "healthy": overall_healthy,
                              "integrity_issues": agg["issues"],
                              "stale_derived_projects": stale_derived,
                              "oplog_inconsistencies": oplog_inconsistencies,
                              "policy": {
                                  "healthy": policy_state.get("healthy", True),
                                  "effective_grants": policy_state.get("effective_grants"),
                                  "escalation_attempts": policy_state.get("escalation_attempts", []),
                                  "violations": policy_violations,
                              },
                              "agent_registry": {
                                  "present": agent_reg.get("present", False),
                                  "healthy": agent_reg.get("healthy", True),
                                  "agent_count": len(agent_reg.get("agents") or {}),
                                  "violations": agent_reg_violations,
                              },
                              "capability_registry": capability_check,
                              "status": "ready" if is_ready else "blocked",
                              "reason": "; ".join(reasons) if reasons else None}
                    _doctor_sections(result, reasons, runtime_available=bool(status["runtime_workspace"]))
                else:
                    result = _doctor(args.path)
                from .core.elvoye_bridge import detect_elvoye_backend

                result["elvoye"] = detect_elvoye_backend()
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return 0 if result["status"] == "ready" else 3
        if args.command in {"workspace", "project", "task", "handoff", "inbox", "comm", "policy", "publish", "review", "delivery", "capability"}:
            from .task_cli import dispatch
            try:
                return dispatch(args)
            except BlockingIOError as error:
                print(f"elantio: {error}", file=sys.stderr)
                return 3
        if args.command == "run":
            target = load_target(layout.config_path(args.config), args.target)
            if args.output_root is None:
                layout.require_writable(target.root)
            root = args.output_root or (target.root / layout.METADATA_DIR / "runs")
            layout.reject_legacy_write(root.resolve())
            result_file, result = run_target(
                target, root, args.verilator,
                execution_target=args.execution_target or target.execution_target,
                wsl_distro=args.wsl_distro if args.wsl_distro is not None else target.wsl_distro,
            )
            print(json.dumps({
                "result": str(result_file),
                "status": result["status"],
                "phase": result["phase"],
                "reason": result["reason"],
            }))
            return {"pass": 0, "fail": 1, "unknown": 3}[result["status"]]
        if args.command == "inspect":
            path = args.result / "result.json" if args.result.is_dir() else args.result
            with path.open(encoding="utf-8") as source:
                data = json.load(source)
        elif args.command == "signals":
            data = list_signals(args.trace, args.match, args.limit)
        else:
            data = query_wave(args.trace, args.signal, args.start, args.end, args.limit)
        print(json.dumps(data, indent=2, ensure_ascii=False))
    except (OSError, ValueError) as error:
        print(f"elantio: {error}", file=sys.stderr)
        return 2
    return 0
