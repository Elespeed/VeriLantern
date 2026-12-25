"""将 Elvoye 通信接入 Elantio 的工程门禁。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import paths as layout, policy, storage

DEPRECATED_LEGACY_COMM_ENTRYPOINTS = (
    "inbox --agent", "handoff issue", "handoff reassign", "handoff find-or-create",
    "handoff publish", "handoff retry-publish", "handoff deliver",
)
RETAINED_ENGINEERING_ENTRYPOINTS = (
    "project", "task", "policy", "publish branch", "delivery receipt", "handoff tx",
)
_ROUTING_ONLY = {"identity_is_routing_only": True, "grants_engineering_authority": False}
_LINK_MODE = "id_reference_only"


class BridgeError(ValueError):
    """通信适配器无法完成所请求的操作。"""


def _run(argv, *, cwd=None, timeout=30):
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=timeout,
    )


def _cli_command(value):
    if isinstance(value, (str, os.PathLike)):
        return [os.fspath(value)]
    return [os.fspath(part) for part in value]


def _probe_cli(command):
    result = _run([*command, "--version"], timeout=5)
    match = re.fullmatch(r"elvoye (\S+) \(schema v(\d+), protocol v(\d+)\)", result.stdout.strip())
    if result.returncode or not match or int(match[3]) != 1:
        raise BridgeError("Elvoye CLI did not identify itself as protocol V1")
    return {
        "available": True, "backend_kind": "cli", "command": command,
        "version": match[1], "schema_version": int(match[2]), "protocol_version": int(match[3]),
    }


def detect_elvoye_backend(elvoye_cli=None):
    explicit = elvoye_cli or os.environ.get("ELANTIO_ELVOYE_BIN")
    try:
        if explicit:
            return _probe_cli(_cli_command(explicit))
        try:
            import elvoye
            from importlib import import_module

            for module in ("github", "identity", "protocol", "tasks", "storage"):
                import_module(f"elvoye.{module}")

            if elvoye.PROTOCOL_VERSION == 1:
                return {
                    "available": True, "backend_kind": "python", "version": elvoye.__version__,
                    "protocol_version": elvoye.PROTOCOL_VERSION, "schema_version": elvoye.SCHEMA_VERSION,
                }
            reason = "Installed Elvoye Python package does not implement protocol V1"
        except Exception as exc:
            reason = f"Elvoye Python backend unavailable: {exc}"
        executable = shutil.which("elvoye")
        if executable:
            return _probe_cli([executable])
    except (BridgeError, OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        reason = f"Elvoye CLI unavailable: {exc}"
    return {
        "available": False, "backend_kind": None, "reason": reason,
        "fallback": "Use existing Elantio engineering commands such as project, task and handoff tx.",
    }


def _backend(elvoye_cli):
    backend = detect_elvoye_backend(elvoye_cli)
    if not backend["available"]:
        raise BridgeError(backend["reason"])
    return backend


def _cli(backend, repo, *args):
    result = _run([*backend["command"], *args, "--repo", str(Path(repo).resolve()), "--json"], timeout=120)
    if result.returncode:
        try:
            detail = json.loads(result.stderr)["error"]
        except (ValueError, TypeError, KeyError):
            detail = result.stderr.strip()
        raise BridgeError(f"Elvoye CLI failed ({result.returncode}): {detail}")
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raise BridgeError("Invalid Elvoye CLI response")
    return payload


def _flags(**options):
    args = []
    for name, value in options.items():
        flag = "--" + name.replace("_", "-")
        if value is True:
            args.append(flag)
        elif isinstance(value, (list, tuple)):
            args.extend([flag, *map(str, value)])
        elif value is not None and value is not False:
            args.append(f"{flag}={value}")
    return args


def _identity_args(actor, runtime, role, session):
    return dict(actor=actor, runtime=runtime, role=role, session=session)


def resolve_elvoye_identity(repo, *, actor=None, runtime=None, role=None, session=None, elvoye_cli=None):
    return bind_elvoye_session(repo, actor=actor, runtime=runtime, role=role,
                               session=session, elvoye_cli=elvoye_cli)


def bind_elvoye_session(repo, *, actor=None, runtime=None, role=None, session=None,
                        new_session=False, continue_previous=False, elvoye_cli=None):
    if (new_session and (session or not actor)) or (continue_previous and not new_session):
        raise BridgeError("Use an explicit actor and no session when starting a new session")
    backend = _backend(elvoye_cli)
    options = _identity_args(actor, runtime, role, session)
    if backend["backend_kind"] == "cli":
        result = _cli(backend, repo, "identity", *_flags(
            **options, new_session=new_session, continue_previous=continue_previous,
        ))
    else:
        from elvoye.identity import resolve_identity, start_new_session
        from elvoye.storage import ElvoyePaths

        paths = ElvoyePaths.from_repo(repo)
        if new_session:
            identity = start_new_session(paths, actor=actor, runtime=runtime, role=role,
                                         auto_continue_previous=continue_previous)
        else:
            identity = resolve_identity(paths, **options)
        binding = "new_session" if new_session else "flag" if session else (
            "env" if os.environ.get("ELVOYE_SESSION") else "ephemeral"
        )
        result = {"identity": identity.to_dict(), "session_binding": binding}
    return {**result, **_ROUTING_ONLY}


def _snapshot_entries(issue_json, expected_issue):
    snapshot = json.loads(Path(issue_json).read_text(encoding="utf-8-sig"))
    if not isinstance(snapshot, dict):
        raise BridgeError("Issue snapshot must be a JSON object")
    issue = snapshot.get("issue", snapshot)
    comments = snapshot.get("comments", [])
    number = issue["number"]
    if type(number) is not int or number < 1 or (expected_issue is not None and number != expected_issue):
        raise BridgeError("Issue snapshot number is invalid or does not match the requested Issue")
    if not isinstance(comments, list):
        raise BridgeError("Issue snapshot comments must be a list")
    entries = []
    for index, item in enumerate([issue, *comments]):
        user = item.get("user") or {}
        comment_id = item.get("id") if index else None
        anchor = f"snapshot:#{number}"
        if index:
            anchor += f":comment:{comment_id}" if comment_id is not None else f":entry:{index}"
        entries.append({
            "anchor": anchor, "issue_number": number, "issue_title": issue.get("title"),
            "issue_state": issue.get("state"), "comment_id": comment_id,
            "body": item.get("body") or "", "url": item.get("html_url"),
            "author_login": user.get("login"), "author_id": user.get("id"),
        })
    return entries


def query_elvoye_inbox(repo, *, actor=None, runtime=None, role=None, session=None,
                       issue_number=None, limit=10, issue_json=None, trusted_authors=None,
                       elvoye_cli=None):
    simulated = issue_json is not None
    try:
        backend = _backend(elvoye_cli)
        options = _identity_args(actor, runtime, role, session)
        if backend["backend_kind"] == "cli" and not simulated:
            if trusted_authors is not None:
                raise BridgeError("Elvoye CLI inbox uses trusted authors from .elvoye/config.yaml")
            result = _cli(backend, repo, "inbox", *_flags(**options, issue=issue_number, limit=limit))
        else:
            import inspect
            from elvoye.github import GitHubAdapter
            from elvoye.identity import resolve_identity
            from elvoye.protocol import analyze_messages
            from elvoye.storage import ElvoyePaths, load_config
            from elvoye.tasks import list_tasks

            paths = ElvoyePaths.from_repo(repo)
            identity = resolve_identity(paths, **options)
            config = load_config(paths) if not simulated or paths.config_path.exists() else {}
            if simulated:
                entries = _snapshot_entries(issue_json, issue_number)
                fetched = {"has_more": False, "issues": [None]}
            else:
                fetched = GitHubAdapter(config.get("repository")).fetch_inbox(
                    issue_number=issue_number, limit=limit,
                )
                entries = fetched["entries"]
            analyze_kwargs = {
                "for_actor": identity.actor if identity.actor != "unknown" else None,
                "trusted_authors": (
                    config.get("trusted_github_authors") if trusted_authors is None
                    else trusted_authors
                ),
            }
            if "local_tasks" in inspect.signature(analyze_messages).parameters:
                analyze_kwargs["local_tasks"] = (
                    list_tasks(paths, open_only=False) if paths.tasks_dir.is_dir() else []
                )
            result = {
                "for_actor": identity.actor, "issue_count": len(fetched["issues"]),
                "has_more": fetched["has_more"],
                **analyze_messages(entries, **analyze_kwargs),
            }
        if not isinstance(result.get("messages"), list) or type(result.get("has_more")) is not bool:
            raise BridgeError("Incomplete Elvoye inbox response")
        messages, context = [], []
        for message in result["messages"]:
            if message["parsed"]["kind"] == "elvoye_v1":
                messages.append(message)
            else:
                context.append({**message, "legacy_read_only": True, "actionable": False, "executable": False})
        assignments = [
            message for message in messages
            if message["executable"] and message["addressed_to_me"]
            and message["parsed"]["msg_type"] in {"task", "handoff"}
        ]
        return {
            **result, "status": "ok", "simulated": simulated, "messages": messages,
            "legacy_or_context_messages": context, "assignments": assignments,
            "inbox_status": "partial" if result["has_more"] else "checked",
            "can_fallback_to_tasks": not assignments and not result["has_more"], **_ROUTING_ONLY,
        }
    except Exception as exc:
        # 查询结果不完整时保持失败状态，防止启动流程按空收件箱继续。
        return {
            "status": "query_failed", "inbox_status": "unavailable", "simulated": simulated,
            "can_fallback_to_tasks": False, "error": str(exc), **_ROUTING_ONLY,
        }


def _git(repo, *args):
    return _run(["git", "--no-replace-objects", *args], cwd=Path(repo))


def _verified_candidate(repo, candidate_commit, branch):
    if not isinstance(candidate_commit, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})",
                                                                candidate_commit):
        return False
    if not isinstance(branch, str) or not branch:
        return False
    ref = branch if branch.startswith(("refs/heads/", "refs/remotes/")) else f"refs/heads/{branch}"
    try:
        if _git(repo, "check-ref-format", ref).returncode:
            return False
        commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{candidate_commit}^{{commit}}")
        tip = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        return (
            not commit.returncode and commit.stdout.strip() == candidate_commit.lower()
            and not tip.returncode
            and not _git(repo, "merge-base", "--is-ancestor", commit.stdout.strip(), tip.stdout.strip()).returncode
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def send_elvoye_message(
    repo, *, actor, body, runtime=None, role=None, session=None, issue_number=None, title=None,
    msg_type="message", to=None, task_ids=None, reply_to=None, message_id=None, dry_run=False,
    authorized=None, project_id=None, engineering_task=None, candidate_commit=None, branch=None,
    delivery_receipt=None, elvoye_cli=None,
):
    try:
        if not dry_run:
            allowed, detail = policy.is_action_authorized(repo, "issue_delivery", explicit_override=authorized)
            if not allowed:
                return {"status": "blocked", "reason": "issue_delivery_not_authorized", "detail": detail}
        if candidate_commit is not None or branch is not None:
            if not _verified_candidate(repo, candidate_commit, branch):
                return {"status": "blocked", "reason": "candidate_branch_verification_failed"}
        if (issue_number is None) == (not title):
            raise BridgeError("Specify exactly one of issue_number or title")
        if not isinstance(body, str) or not body.strip():
            raise BridgeError("Message body must be a non-empty string")
        evidence = {
            key: value for key, value in dict(
                project_id=project_id, engineering_task=engineering_task, candidate_commit=candidate_commit,
                branch=branch, delivery_receipt=delivery_receipt,
            ).items() if value is not None
        }
        if evidence:
            lines = [f"- {key}: {json.dumps(value, ensure_ascii=False)}" for key, value in evidence.items()]
            body += "\n\n### 工程关联证据\n\n" + "\n".join(lines)
        backend = _backend(elvoye_cli)
        options = _identity_args(actor, runtime, role, session)
        if backend["backend_kind"] == "cli":
            result = _cli(backend, repo, "send", *_flags(
                **options, issue=issue_number, title=title, type=msg_type, body=body, to=to,
                task=task_ids, reply_to=reply_to, message_id=message_id, dry_run=dry_run,
            ))
        else:
            from elvoye.github import GitHubAdapter, reconcile_and_send
            from elvoye.identity import resolve_identity
            from elvoye.protocol import format_message
            from elvoye.storage import ElvoyePaths, load_config

            paths = ElvoyePaths.from_repo(repo)
            fields = dict(msg_type=msg_type, identity=resolve_identity(paths, **options),
                          body=body, message_id=message_id, to=to, task_ids=task_ids, reply_to=reply_to)
            if dry_run:
                msg_id, markdown = format_message(**fields)
                result = {"dry_run": True, "message_id": msg_id, "body": markdown,
                          "issue_number": issue_number, "title": title}
            else:
                adapter = GitHubAdapter(load_config(paths).get("repository"))
                result = reconcile_and_send(paths, adapter, target_issue=issue_number, title=title, **fields)
        return {"status": "preview" if dry_run else "sent", **result, **_ROUTING_ONLY}
    except Exception as exc:
        return {"status": "send_failed", "error": str(exc), **_ROUTING_ONLY}


def _elvoye_task(repo, task_id, elvoye_cli):
    backend = _backend(elvoye_cli)
    if backend["backend_kind"] == "cli":
        return _cli(backend, repo, "task", "show", "--no-content", task_id)
    from elvoye.storage import ElvoyePaths
    from elvoye.tasks import get_task

    return get_task(ElvoyePaths.from_repo(repo), task_id, include_content=False)


def _engineering_task(repo, project_id, task_id):
    from .doc_bridge import _managed_task

    directory = _managed_task(repo, project_id, task_id)
    project = storage.read_doc(storage.safe_path(directory.parent.parent, "project.yaml"))
    definition = storage.read_doc(storage.safe_path(directory, "task.yaml"))
    if (project.get("id") != project_id or definition.get("id") != task_id
            or definition.get("project_id", project_id) != project_id):
        raise BridgeError("Managed engineering Task ID does not match its definition")
    return definition


def _links_path(repo):
    return storage.safe_path(Path(repo).resolve(), ".elantio/local/elvoye-links.json")


def list_elvoye_task_links(repo):
    path = _links_path(repo)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"sync_mode": _LINK_MODE, "links": []}
    data = storage.parse_doc_bytes(raw, ".json", str(path))
    if not isinstance(data.get("links"), list) or any(not isinstance(link, dict) for link in data["links"]):
        raise BridgeError("Invalid Elvoye Task link registry")
    return {"sync_mode": _LINK_MODE, "links": data["links"]}


def link_elvoye_task(repo, *, elvoye_task_id, project_id, task_id, issue_number=None, elvoye_cli=None):
    elvoye_task_id = _elvoye_task(repo, elvoye_task_id, elvoye_cli)["meta"]["task_id"]
    _engineering_task(repo, project_id, task_id)
    layout.require_writable(Path(repo).resolve())
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise BridgeError("issue_number must be a positive integer")
    path = _links_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    with storage.file_lock_retry(path.with_suffix(".lock")):
        links = list_elvoye_task_links(repo)["links"]
        link = dict(elvoye_task_id=elvoye_task_id, project_id=project_id, task_id=task_id)
        if issue_number is not None:
            link["issue_number"] = issue_number
        for existing in links:
            keys = ("elvoye_task_id", "project_id", "task_id", "issue_number")
            if all(existing.get(key) == link.get(key) for key in keys):
                return {"status": "linked", "sync_mode": _LINK_MODE, "link": existing}
        link["linked_at"] = datetime.now(timezone.utc).isoformat()
        storage.write_doc(path, {"links": [*links, link]})
    return {"status": "linked", "sync_mode": _LINK_MODE, "link": link}


def _engineering_context(repo):
    resolved = policy.resolve_effective_policy(repo)
    branch = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    head = _git(repo, "rev-parse", "--verify", "HEAD")
    status = _git(repo, "--no-optional-locks", "status", "--porcelain")
    if status.returncode:
        raise BridgeError("Could not read repository Git status")
    return {
        "git": {"branch": branch.stdout.strip() or None, "head": head.stdout.strip() or None,
                "dirty": bool(status.stdout)},
        "policy": {key: resolved[key] for key in ("healthy", "effective_grants", "migration_notice")},
        "engineering_gate_hint": "Verify Elantio policy and acceptance gates before engineering actions.",
    }


def _pending_tasks(repo, elvoye_cli):
    backend = _backend(elvoye_cli)
    if backend["backend_kind"] == "cli":
        tasks = _cli(backend, repo, "task", "list", "--open")["tasks"]
    else:
        from elvoye.storage import ElvoyePaths
        from elvoye.tasks import list_tasks

        tasks = list_tasks(ElvoyePaths.from_repo(repo), open_only=True)
    return [task for task in tasks if task["status"] in {"todo", "in_progress", "blocked"}]


def _pending_engineering_tasks(repo):
    if not (Path(repo) / layout.read_relative(repo, ".elantio/managed.yaml")).is_file():
        return []
    pending = []
    root = storage.managed_root(repo)
    for project_id, relative in sorted(storage.managed_manifest(repo)["projects"].items()):
        project_path = storage.safe_path(root, relative)
        project = storage.read_doc(project_path)
        for task_path in project.get("tasks", []):
            definition_path = storage.safe_path(project_path.parent, task_path)
            definition = storage.read_doc(definition_path)
            state = storage.read_doc(storage.safe_path(definition_path.parent, definition.get("state", "state.json")))
            if state["status"] not in {"completed", "cancelled"}:
                pending.append({"project_id": project_id, "task_id": definition["id"], "status": state["status"]})
    return pending


def lightning_start(repo, *, actor, runtime=None, role=None, session=None, new_session=False,
                    continue_previous=False, issue_number=None, limit=10, issue_json=None,
                    trusted_authors=None, elvoye_cli=None):
    identity = bind_elvoye_session(
        repo, **_identity_args(actor, runtime, role, session), new_session=new_session,
        continue_previous=continue_previous, elvoye_cli=elvoye_cli,
    )
    result = {**identity, **_engineering_context(repo), "fallback_to_tasks": False}
    inbox = query_elvoye_inbox(
        repo, actor=actor, runtime=runtime, role=role, session=identity["identity"]["session"],
        issue_number=issue_number, limit=limit, issue_json=issue_json,
        trusted_authors=trusted_authors, elvoye_cli=elvoye_cli,
    )
    result["inbox"] = inbox
    if inbox["status"] == "query_failed":
        return {**result, "status": "issue_query_failed", "next_action": "report_query_failure",
                "error": inbox["error"]}
    if inbox["assignments"]:
        assignments = inbox["assignments"]
        ids = {task for message in assignments for task in message["parsed"]["task_ids"]}
        issues = {message["issue_number"] for message in assignments}
        links = list_elvoye_task_links(repo)
        return {**result, "status": "issue_assigned", "next_action": "handle_issue_assignment",
                "assignments": assignments, "sync_mode": links["sync_mode"],
                "task_links": [link for link in links["links"] if link["elvoye_task_id"] in ids
                               or link.get("issue_number") in issues]}
    if not inbox["can_fallback_to_tasks"]:
        return {**result, "status": "issue_query_incomplete", "next_action": "inspect_remaining_issues"}
    tasks = _pending_tasks(repo, elvoye_cli)
    engineering = _pending_engineering_tasks(repo)
    pending = bool(tasks or engineering)
    return {
        **result, "status": "pending_tasks_confirm" if pending else "idle",
        "next_action": "confirm_with_user" if pending else "wait",
        "requires_user_confirmation": pending, "fallback_to_tasks": True,
        "elvoye_tasks": tasks[:limit], "engineering_tasks": engineering[:limit],
    }


def lightning_execute(repo, *, requirement, actor, runtime=None, role=None, session=None,
                      issue_number=None, issue_json=None, elvoye_task_id=None, project_id=None,
                      task_id=None, trusted_authors=None, elvoye_cli=None):
    if (project_id is None) != (task_id is None):
        raise BridgeError("Specify project_id and task_id together")
    options = _identity_args(actor, runtime, role, session)
    identity = resolve_elvoye_identity(repo, **options, elvoye_cli=elvoye_cli)
    result = {**identity, **_engineering_context(repo), "requirement": requirement, "status": "ready",
              "next_action": "handle_requirement", "sync_mode": _LINK_MODE}
    issues = [issue_number] if issue_number is not None else [
        int(number) for number in dict.fromkeys(re.findall(r"(?<!#)#([1-9][0-9]*)(?![0-9A-Za-z_])", requirement))
    ]
    result["issues"] = {}
    for issue in issues:
        inbox = query_elvoye_inbox(
            repo, **{**options, "session": identity["identity"]["session"]}, issue_number=issue,
            issue_json=issue_json, trusted_authors=trusted_authors, elvoye_cli=elvoye_cli,
        )
        result["issues"][issue] = inbox
        if inbox["status"] == "query_failed":
            return {**result, "status": "issue_query_failed", "next_action": "report_query_failure",
                    "error": inbox["error"], "fallback_to_tasks": False}
    if elvoye_task_id is not None:
        result["elvoye_task"] = _elvoye_task(repo, elvoye_task_id, elvoye_cli)
        elvoye_task_id = result["elvoye_task"]["meta"]["task_id"]
    if project_id is not None:
        result["engineering_task"] = _engineering_task(repo, project_id, task_id)
    if elvoye_task_id is not None or project_id is not None or issues:
        result["task_links"] = [
            link for link in list_elvoye_task_links(repo)["links"]
            if (elvoye_task_id is not None and link["elvoye_task_id"] == elvoye_task_id)
            or (project_id is not None and (link["project_id"], link["task_id"]) == (project_id, task_id))
            or link.get("issue_number") in issues
        ]
    return result
