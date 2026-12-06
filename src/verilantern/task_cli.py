"""工作区与任务管理命令。"""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path


def add_commands(commands):
    for group, actions in {
        "workspace": ("init",),
        "project": ("create", "status", "scan"),
        "task": ("create", "edit", "plan", "run", "status", "report", "evaluate",
                 "design", "verify", "resume", "debug", "cancel", "review", "integrate"),
    }.items():
        sub = commands.add_parser(group).add_subparsers(dest="action", required=True)
        for action in actions:
            command = sub.add_parser(action)
            if group == "workspace":
                command.add_argument("path", type=Path)
                continue
            command.add_argument("project")
            command.add_argument("--workspace", type=Path)
            if group == "project":
                if action == "create":
                    command.add_argument("--repo", required=True, type=Path)
                    command.add_argument("--domain", required=True)
                    command.add_argument("--scope", action="append", required=True)
                    command.add_argument("--base-ref")
                continue
            command.add_argument("task")
            if action in ("create", "edit"):
                command.add_argument("--prompt-file", help="Read UTF-8 prompt from file or - for stdin")
            if action in ("plan", "run"):
                command.add_argument("--backend", choices=("fake", "codex"), required=True)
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


def dispatch(args):
    from .core import storage

    code = 0
    if args.command == "workspace":
        result = {"workspace": str(storage.init_workspace(args.path))}
    else:
        workspace = storage.resolve_workspace(args.workspace)
        if args.command == "project" and args.action == "create":
            result = storage.create_project(workspace, args.project, args.repo, args.domain,
                                            args.scope, args.base_ref)
        else:
            project = storage.load_project(workspace, args.project)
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
                text = _prompt(args.prompt_file)
                directory = storage.create_task(workspace, args.project, args.task, text)
                result = {"task": str(directory), "prompt": str(directory / "prompt.md")}
            else:
                from .core.engine import plan_task, run_task

                task = storage.task_path(workspace, args.project, args.task)
                if args.action in ("review", "integrate"):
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
