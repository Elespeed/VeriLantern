"""工作区与任务管理命令。"""
import json
import hashlib
import os
import shlex
import subprocess
import sys
from pathlib import Path


def add_commands(commands):
    for group, actions in {
        "workspace": ("init", "status", "doctor"),
        "project": ("create", "create-managed", "status", "scan"),
        "task": ("create", "edit", "plan", "run", "status", "report", "evaluate",
                 "design", "verify", "resume", "start", "sync", "bind", "debug", "cancel", "review", "integrate"),
    }.items():
        sub = commands.add_parser(group).add_subparsers(dest="action", required=True)
        for action in actions:
            command = sub.add_parser(action)
            if group == "workspace":
                command.add_argument("path", type=Path)
                continue
            command.add_argument("project")
            command.add_argument("--workspace", type=Path)
            if group == "task" and action in ("start", "sync", "resume", "review", "integrate", "create", "edit"):
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
            if group == "task" and action == "bind":
                command.add_argument("--repo", type=Path, required=True)
                command.add_argument("--runtime-project", required=True)
                command.add_argument("--runtime-task", required=True)
            if group == "project":
                if action == "create":
                    command.add_argument("--repo", required=True, type=Path)
                    command.add_argument("--domain", required=True)
                    command.add_argument("--scope", action="append", required=True)
                    command.add_argument("--base-ref")
                elif action == "create-managed":
                    command.add_argument("--repo", required=True, type=Path)
                    command.add_argument("--title")
                continue
            command.add_argument("task")
            if action in ("create", "edit"):
                command.add_argument("--prompt-file", help="Read UTF-8 prompt from file or - for stdin")
            if action in ("plan", "run"):
                command.add_argument("--backend", choices=("fake", "codex"), required=True)
            if action == "start":
                command.add_argument("--trusted-local", action="store_true")
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
            if action == "resume":
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
            if action == "run":
                command.add_argument("--from", dest="from_stage")
                command.add_argument("--trusted-local", action="store_true")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
            if action == "plan":
                command.add_argument("--replan", action="store_true")
                command.add_argument("--trusted-local", action="store_true",
                                     help="Authorize local Codex processing without verified read isolation")
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
            if action == "status":
                command.add_argument("--json", action="store_true")
            if action == "design":
                command.add_argument("--contract", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action in ("verify", "resume"):
                if action == "verify":
                    command.add_argument("--matrix", required=True, type=Path)
                command.add_argument("--from", dest="from_stage")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "debug":
                command.add_argument("--repair-spec", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "review":
                command.add_argument("--requirements", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "evaluate":
                command.add_argument("--config", required=True, help="Repository-relative TOML file")
                command.add_argument("--target", required=True)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[],
                                     help="Authorize a local external dependency directory")
                command.add_argument("--trusted-local", action="store_true", required=True,
                                     help="Authorize running trusted local HDL and simulator")


def _prompt(filename):
    if filename == "-":
        return sys.stdin.read()
    return Path(filename).read_text(encoding="utf-8-sig") if filename else None


def _edit(task, filename):
    from .core.storage import safe_path, task_lock, write_text

    path = safe_path(task, "prompt.md")
    with task_lock(task):
        text = _prompt(filename)
        if text is None:
            editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
            argv = shlex.split(editor) if editor else ["notepad" if os.name == "nt" else "vi"]
            if not argv or subprocess.run([*argv, str(path)]).returncode:
                raise ValueError("Editor did not finish successfully")
        else:
            if not text.strip():
                raise ValueError("Prompt is empty")
            write_text(path, text)
    return {"prompt": str(path)}


def _doctor(path):
    from .core import storage
    root = Path(path).expanduser().resolve()
    manifest = storage.read_doc(storage.safe_path(root, "workspace.yaml"))
    required = ("config", "projects", "worktrees", "locks", "knowledge")
    missing = [name for name in required if not storage.safe_path(root, name).is_dir()]
    return {"workspace": str(root), "status": "ready" if not missing else "blocked",
            "missing_directories": missing, "schema_version": manifest.get("schema_version")}


def _managed_repo_from(path, project_id=None, task_id=None):
    from .core.storage import managed_root
    resolved = Path(path).resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".verilantern" / "managed.yaml").is_file():
            root = managed_root(parent)
            if project_id is None or task_id is None:
                return parent
            candidates = (root / "projects" / project_id / "tasks" / task_id,
                          root / "projects" / "verilantern" / "projects" / project_id / "tasks" / task_id)
            if project_id is not None and any(candidate.is_dir() for candidate in candidates):
                return parent
    return None


def _discover_status(repo_path, workspace_path=None):
    from .core import storage
    repo = Path(repo_path).expanduser().resolve()
    if (repo / "workspace.yaml").is_file():
        return _discover_runtime_status(repo)
    repo = _managed_repo_from(repo) or repo
    managed_manifest = repo / ".verilantern" / "managed.yaml"
    if not managed_manifest.is_file():
        runtime_path = Path(workspace_path).expanduser() if workspace_path else repo
        runtime_root = storage.resolve_workspace(runtime_path)
        return _discover_runtime_status(runtime_root)
    managed = storage.managed_root(repo)
    manifest = storage.managed_manifest(repo)
    projects = []
    tasks = []
    for project_id, rel in manifest.get("projects", {}).items():
        project_file = storage.safe_path(managed, rel)
        project = storage.read_doc(project_file)
        projects.append({"id": project_id, "title": project.get("title"), "path": rel})
        task_parent = project_file.parent / "tasks"
        if task_parent.is_dir():
            for task_dir in sorted(p for p in task_parent.iterdir() if p.is_dir()):
                state_doc = task_dir / "state.json"
                if not state_doc.is_file():
                    continue
                status = storage.read_doc(state_doc).get("status", "unknown")
                binding = storage.read_doc(task_dir / "binding.json") if (task_dir / "binding.json").is_file() else None
                tasks.append({"project": project_id, "task": task_dir.name, "status": status,
                              "binding": "bound" if binding else (
                                  "unbound_history" if status in {"completed", "pending_acceptance"} else "unbound")})
    runtime = None
    if workspace_path:
        path = Path(workspace_path).expanduser()
        if path.exists():
            runtime = _discover_runtime_status(path)
    return {"repository": str(repo), "managed": str(managed), "projects": projects,
            "tasks": tasks, "runtime_workspace": runtime}


def _discover_runtime_status(runtime_root):
    from .core import storage
    runtime_root = storage.resolve_workspace(runtime_root)
    projects, tasks = [], []
    for project_dir in sorted(p for p in (runtime_root / "projects").iterdir() if p.is_dir()):
        projects.append({"id": project_dir.name})
        task_root = project_dir / "tasks"
        if task_root.is_dir():
            for task_dir in sorted(p for p in task_root.iterdir() if p.is_dir()):
                state = storage.read_doc(task_dir / "state.json") if (task_dir / "state.json").is_file() else {"status": "unknown"}
                for name in ("software", "delivery", "matrix", "planning"):
                    latest = storage.safe_path(task_dir, f"{name}/latest.json")
                    if latest.is_file():
                        record = storage.read_doc(latest)
                        state["status"] = record["status"]
                        state["runtime"] = {"kind": name, "record": str(latest), "reason": record.get("reason")}
                        break
                tasks.append({"project": project_dir.name, "task": task_dir.name, **state})
    return {"workspace": str(runtime_root), "projects": projects, "tasks": tasks, "managed": None}


def _refresh_changed_prompt_plan(task, workspace, project, args):
    from .core.storage import safe_path, read_doc
    latest = read_doc(safe_path(task, "planning/latest.json"))
    current = hashlib.sha256(safe_path(task, "prompt.md").read_bytes()).hexdigest()
    scope = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()
    prompt_changed = latest.get("prompt_sha256") != current
    scope_changed = latest.get("scope_sha256") != scope
    retry_rejected_replan = latest.get("status") == "blocked" and bool(latest.get("previous_approved"))
    if (prompt_changed or scope_changed) and (latest.get("status") == "planned" or retry_rejected_replan):
        if not args.trusted_local:
            raise ValueError("提示词已改变；重规划前需要 --trusted-local")
        from .domains.digital_ic.planning import plan_existing
        return plan_existing(task, workspace, project, trusted_local=True,
                             executable=args.codex, replan=True,
                             timeout=args.agent_timeout)
    return None


def dispatch(args):
    from .core import storage

    code = 0
    if args.command == "workspace":
        if args.action == "init":
            result = {"workspace": str(storage.init_workspace(args.path))}
        elif args.action == "doctor":
            result = _doctor(args.path)
            code = 0 if result["status"] == "ready" else 3
        else:
            root = args.path.expanduser().resolve()
            result = {"workspace": str(root), "projects": sorted(p.name for p in (root / "projects").iterdir() if p.is_dir())}
    else:
        managed_repo = getattr(args, "repo", None) if args.command == "task" else None
        if (args.command == "task" and args.workspace is None and managed_repo is None
                and args.action in ("start", "sync", "resume", "review", "edit")):
            managed_repo = _managed_repo_from(Path.cwd(), args.project, args.task)
        if args.command == "project" and args.action == "create-managed":
            result = {"project": str(storage.create_managed_project(args.repo, args.project, title=args.title))}
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if managed_repo is not None and args.action in ("create", "edit"):
            if args.action == "create":
                directory = storage.create_managed_task(managed_repo, args.project, args.task, title=args.task,
                                                        prompt=_prompt(args.prompt_file))
                result = {"task": str(directory), "prompt": str(directory / "prompt.md"), "managed": True}
            else:
                directory = storage.safe_path(storage.managed_project_dir(managed_repo, args.project),
                                              f"tasks/{storage._id(args.task)}")
                result = _edit(directory, args.prompt_file)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        try:
            workspace = storage.resolve_workspace(args.workspace)
        except ValueError:
            if args.command == "task" and args.action == "sync" and managed_repo is not None:
                project_dir = storage.managed_project_dir(managed_repo, args.project)
                task_dir = storage.safe_path(project_dir, f"tasks/{args.task}")
                from .core.incremental import impact_managed_plan
                impact = impact_managed_plan(project_dir, args.task)
                binding = storage.safe_path(task_dir, "binding.json")
                if binding.is_file():
                    result = {"status": "blocked", "reason": "runtime_workspace_required_for_bound_sync",
                              "managed_impact": impact}
                    code = 3
                else:
                    state = storage.read_doc(storage.safe_path(task_dir, "state.json"))
                    result = {"status": "history" if state.get("status") in ("completed", "pending_acceptance") else "blocked",
                              "reason": "no_runtime_workspace", "managed_impact": impact,
                              "binding": "unbound"}
                    code = 0 if result["status"] == "history" else 3
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return code
            if args.command == "task" and args.action in ("start", "resume", "review", "bind"):
                print(json.dumps({"status": "blocked", "reason": "runtime_workspace_required"}, indent=2))
                return 3
            raise
        if args.command == "project" and args.action == "create":
            result = storage.create_project(workspace, args.project, args.repo, args.domain,
                                            args.scope, args.base_ref)
        else:
            managed_runtime = managed_repo is not None and args.action in (
                "bind", "sync", "start", "resume", "review", "integrate",
            )
            project = None if managed_runtime else storage.load_project(workspace, args.project)
            if args.command == "project":
                if args.action == "scan":
                    if project["domain"] != "digital_ic":
                        raise ValueError("资源扫描需要 digital_ic 工程")
                    from .domains.digital_ic.discovery import discover

                    result = discover(project)
                    storage.write_doc(storage.safe_path(workspace, f"projects/{args.project}/inventory.yaml"), result)
                else:
                    result = project
            elif args.action == "create":
                directory = storage.create_task(workspace, args.project, args.task, _prompt(args.prompt_file))
                result = {"task": str(directory), "prompt": str(directory / "prompt.md")}
            else:
                from .core.engine import plan_task, run_task

                if args.action == "bind":
                    from .core.doc_bridge import bind_task
                    result = bind_task(args.repo, args.project, args.task, workspace,
                                       args.runtime_project, args.runtime_task)
                    print(json.dumps(result, indent=2, ensure_ascii=False))
                    return 0

                task = None
                if managed_runtime:
                    from .core import doc_bridge
                    if args.action == "sync":
                        from .core.incremental import impact_managed_plan
                        managed_project = storage.managed_project_dir(managed_repo, args.project)
                        binding_path = storage.safe_path(managed_project, f"tasks/{args.task}/binding.json")
                        if not binding_path.is_file():
                            state_path = storage.safe_path(managed_project, f"tasks/{args.task}/state.json")
                            state = storage.read_doc(state_path)
                            history = state.get("status") in ("completed", "pending_acceptance")
                            result = {"status": "history" if history else "blocked",
                                      "reason": "unbound_history_read_only" if history else "task_must_be_bound_before_sync",
                                      "binding": "unbound",
                                      "managed_impact": impact_managed_plan(managed_project, args.task)}
                            print(json.dumps(result, indent=2, ensure_ascii=False))
                            return 0 if history else 3
                    try:
                        rp, _, task, binding = doc_bridge.resolve_runtime_task(
                            managed_repo, args.project, args.task, workspace,
                        )
                    except (ValueError, FileNotFoundError) as error:
                        result = {"status": "blocked", "reason": str(error)}
                        if args.action == "sync":
                            result["managed_impact"] = impact_managed_plan(managed_project, args.task)
                        print(json.dumps(result, indent=2, ensure_ascii=False))
                        return 3
                    project = {**storage.load_project(workspace, rp), "managed_inputs": binding["effective_inputs"]}
                    if args.action == "sync":
                        from .core.incremental import sync_runtime
                        runtime = sync_runtime(task, workspace, project)
                        result = {"status": runtime["status"], "runtime_sync": runtime,
                                  "managed_impact": impact_managed_plan(managed_project, args.task)}
                        print(json.dumps(result, indent=2, ensure_ascii=False))
                        return 3 if runtime["status"] in ("blocked", "stale") else 0
                if task is None:
                    task = storage.task_path(workspace, args.project, args.task)
                if args.action == "sync":
                    from .core.incremental import sync_runtime
                    result = sync_runtime(task, workspace, project)
                    if project["domain"] == "python":
                        from .domains.software import python_registered
                        registration = python_registered(task, workspace, project)
                        latest = storage.safe_path(task, "software/latest.json")
                        result["domain_sync"] = {"registration": "valid" if registration else "missing",
                                                  "workflow": storage.read_doc(latest) if latest.is_file() else None}
                    elif project["domain"] == "digital_ic":
                        planning = storage.safe_path(task, "planning/latest.json")
                        if planning.is_file():
                            latest = storage.read_doc(planning)
                            result["domain_sync"] = {"planning": latest.get("status"),
                                                      "prompt_matches": latest.get("prompt_sha256") == hashlib.sha256(storage.safe_path(task, "prompt.md").read_bytes()).hexdigest()}
                        else:
                            result["domain_sync"] = {"planning": "missing"}
                    code = 3 if result.get("status") in ("blocked", "stale") else 0
                elif args.action in ("start", "resume"):
                    # 已有 Python 注册时，走受固定验收命令约束的软件工作流。
                    from .domains.software import python_registered
                    if project["domain"] == "python" and python_registered(task, workspace, project):
                        if not args.trusted_local:
                            result = {"status": "blocked", "reason": "trusted_local_permission_required"}
                            code = 3
                        else:
                            from .domains.software import start_python
                            result = start_python(task, workspace, project,
                                                  trusted_local=args.trusted_local,
                                                  executable=args.codex,
                                                  agent_timeout=args.agent_timeout)
                            code = 0 if result.get("status") == "completed" else (1 if result.get("status") == "failed" else 3)
                    elif project["domain"] == "digital_ic":
                        if not args.trusted_local:
                            result = {"status": "blocked", "reason": "trusted_local_permission_required"}
                        elif args.action == "start":
                            planning = storage.safe_path(task, "planning/latest.json")
                            if not planning.is_file():
                                if not args.trusted_local:
                                    result = {"status": "blocked", "reason": "trusted_local_permission_required",
                                              "next": "task start --trusted-local"}
                                    code = 3
                                else:
                                    from .domains.digital_ic.planning import plan_existing
                                    result = plan_existing(task, workspace, project,
                                                           trusted_local=args.trusted_local,
                                                           executable=args.codex,
                                                           timeout=args.agent_timeout)
                                    if result.get("status") == "blocked":
                                        code = 3
                                    else:
                                        planning = storage.safe_path(task, "planning/latest.json")
                                        if not planning.is_file():
                                            result = {"status": "blocked", "reason": "plan_not_materialized"}
                                            code = 3
                                        else:
                                            from .domains.digital_ic.planned_matrix import matrix_from_planning
                                            from .domains.digital_ic.matrix import run_matrix
                                            matrix, prompt_hash = matrix_from_planning(task, project)
                                            result = run_matrix(workspace, task, project, matrix,
                                                                executable=args.verilator,
                                                                external_read=args.external_read,
                                                                trusted_local=args.trusted_local,
                                                                resume=True, incremental=True,
                                                                expected_prompt_sha=prompt_hash,
                                                                expected_base=project["repository"]["base_commit"])
                            else:
                                plan_refresh = _refresh_changed_prompt_plan(task, workspace, project, args)
                                if plan_refresh and plan_refresh.get("status") == "blocked":
                                    result = plan_refresh
                                    code = 3
                                    planning = None
                                else:
                                    planning = True
                                if planning:
                                    from .domains.digital_ic.planned_matrix import matrix_from_planning
                                    from .domains.digital_ic.matrix import run_matrix
                                    matrix, prompt_hash = matrix_from_planning(task, project)
                                    result = run_matrix(workspace, task, project, matrix, executable=args.verilator,
                                                        external_read=args.external_read,
                                                        trusted_local=args.trusted_local,
                                                        resume=True, incremental=True,
                                                        expected_prompt_sha=prompt_hash,
                                                        expected_base=project["repository"]["base_commit"])
                        else:
                            from .domains.digital_ic.matrix import run_matrix
                            prior = storage.read_doc(storage.safe_path(task, "matrix/latest.json"))
                            result = run_matrix(workspace, task, project, prior["inputs"]["matrix"],
                                                executable=args.verilator, external_read=args.external_read,
                                                trusted_local=args.trusted_local, resume=True,
                                                from_stage=args.from_stage)
                        code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                                "interrupted": 4, "completed": 0, "failed": 1}[result.get("status", "blocked")]
                    else:
                        result = {"status": "blocked", "reason": "unsupported_domain_or_missing_registration",
                                  "hint": f"Python tasks require workspace config/python/{args.project}/{args.task}.json"}
                        code = 3
                    if managed_repo is not None and code == 0:
                        result_path = storage.safe_path(task, "software/latest.json")
                        if result_path.is_file():
                            doc_bridge.link_runtime_result(managed_repo, args.project, args.task, workspace, result_path)
                elif args.action in ("review", "integrate"):
                    if project["domain"] != "digital_ic":
                        raise ValueError("交付入口需要 digital_ic 工程")
                    from .domains.digital_ic.delivery import deliver, integrate

                    if args.action == "review":
                        doc = storage.read_doc(args.requirements)
                        if set(doc) != {"schema_version", "requirements"} or type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
                            raise ValueError("需求清单字段或版本无效")
                        result = deliver(workspace, task, project, doc["requirements"], executable=args.verilator,
                                         external_read=args.external_read, trusted_local=args.trusted_local,
                                         codex=args.codex, agent_timeout=args.agent_timeout)
                        code = {"completed": 0, "blocked": 3, "failed": 1}[result["status"]]
                        if managed_runtime and code == 0:
                            doc_bridge.link_runtime_result(managed_repo, args.project, args.task, workspace,
                                                           storage.safe_path(task, "delivery/latest.json"))
                    else:
                        result = integrate(workspace, task, project)
                        code = 0 if result["status"] == "merged" else 3
                elif args.action == "cancel":
                    from .domains.digital_ic.matrix import cancel_matrix

                    result = cancel_matrix(task)
                elif args.action == "debug":
                    if project["domain"] != "digital_ic":
                        raise ValueError("Debug 入口需要 digital_ic 工程")
                    from .domains.digital_ic.debug_loop import repair

                    request = storage.read_doc(args.repair_spec)
                    fields = {"schema_version", "config", "target", "seed", "rtl", "regressions"}
                    if set(request) != fields or type(request["schema_version"]) is not int or request["schema_version"] != 1:
                        raise ValueError("修复输入字段或版本无效")
                    request.pop("schema_version")
                    result = repair(workspace, task, project, **request, trusted_local=args.trusted_local,
                                    executable=args.codex, verilator=args.verilator)
                    code = {"repaired": 0, "failed": 1, "blocked": 3}[result["status"]]
                elif args.action in ("verify", "resume"):
                    if project["domain"] != "digital_ic":
                        raise ValueError("验证矩阵需要 digital_ic 工程")
                    from .domains.digital_ic.matrix import run_matrix

                    resume = args.action == "resume"
                    if resume:
                        prior = storage.read_doc(storage.safe_path(task, "matrix/latest.json"))
                        matrix = prior["inputs"]["matrix"]
                    else:
                        matrix = storage.read_doc(args.matrix)
                    result = run_matrix(workspace, task, project, matrix,
                                        executable=args.verilator, external_read=args.external_read,
                                        trusted_local=args.trusted_local, resume=resume,
                                        from_stage=args.from_stage)
                    code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                            "interrupted": 4}[result["status"]]
                elif args.action == "design":
                    if project["domain"] != "digital_ic":
                        raise ValueError("设计入口需要 digital_ic 工程")
                    from .domains.digital_ic.construction import design_task

                    result = design_task(workspace, task, project, storage.read_doc(args.contract),
                                         executable=args.codex, verilator=args.verilator,
                                         trusted_local=args.trusted_local, agent_timeout=args.agent_timeout)
                    code = {"evaluated": 0, "fail": 1}.get(result["status"], 3)
                elif args.action == "evaluate":
                    if project["domain"] != "digital_ic":
                        raise ValueError("评价入口需要 digital_ic 工程")
                    from .domains.digital_ic.verilator import evaluate

                    result = evaluate(workspace, task, project, args.config, args.target, args.verilator,
                                      external_read=args.external_read)
                    code = {"pass": 0, "fail": 1, "blocked": 3, "unknown": 3}[result["verdict"]]
                elif args.action == "plan":
                    if args.backend == "codex":
                        if project["domain"] != "digital_ic":
                            raise ValueError("Codex 规划入口需要 digital_ic 工程")
                        from .domains.digital_ic.planning import plan_existing

                        result = plan_existing(task, workspace, project,
                                               trusted_local=args.trusted_local, executable=args.codex,
                                               replan=args.replan, timeout=args.agent_timeout)
                        code = 3 if result["status"] == "blocked" else 0
                    else:
                        result = plan_task(task, project, replan=args.replan)
                elif args.action == "run":
                    if args.backend == "codex":
                        from .domains.digital_ic.matrix import run_matrix
                        from .domains.digital_ic.planned_matrix import matrix_from_planning

                        matrix, prompt_hash = matrix_from_planning(task, project)
                        result = run_matrix(workspace, task, project, matrix, executable=args.verilator,
                                            external_read=args.external_read, trusted_local=args.trusted_local,
                                            from_stage=args.from_stage, expected_prompt_sha=prompt_hash,
                                            expected_base=project["repository"]["base_commit"])
                        code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                                "interrupted": 4}[result["status"]]
                    else:
                        if args.from_stage:
                            raise ValueError("模拟入口暂不支持按阶段重跑")
                        result = run_task(task, project)
                        code = {"failed": 1, "blocked": 3, "interrupted": 4}.get(result["status"], 0)
                elif args.action == "edit":
                    result = _edit(task, args.prompt_file)
                elif args.action == "report":
                    print(storage.safe_path(task, "reports/final.md").read_text(encoding="utf-8"))
                    return 0
                else:
                    result = storage.read_doc(storage.safe_path(task, "state.json"))
                    planning = storage.safe_path(task, "planning/latest.json")
                    suffix = ""
                    if planning.is_file():
                        latest = storage.read_doc(planning)
                        result["codex_planning"] = {
                            key: latest[key] for key in ("status", "revision", "archive")
                        }
                        suffix = f"  Codex: {latest['status']}"
                    design = storage.safe_path(task, "design/status.json")
                    if design.is_file():
                        result["design"] = storage.read_doc(design)
                        suffix += f"  Design: {result['design']['status']}"
                    delivery = storage.safe_path(task, "delivery/latest.json")
                    if delivery.is_file():
                        outcome = storage.read_doc(delivery)
                        result["delivery"] = {"status": outcome["status"],
                                              "integration_status": outcome["integration_status"]}
                        suffix += f"  Delivery: {outcome['integration_status']}"
                    if not args.json:
                        print(f"{args.project}/{args.task}  {result['status']}{suffix}")
                        return 0
    print(json.dumps(result, indent=2))
    return code
