"""固定 Elantio 源码并引导 Git 仓库的托管工作流。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import elantio
import yaml

from . import agent_identity, policy, storage
from .lifecycle import _git_run
from .state_aggregator import _write_bytes_atomic, aggregate_repository

from . import paths as layout

BASE = layout.METADATA_DIR
SHARED = f"{BASE}/install.yaml"
LOCAL = f"{BASE}/local/install.json"
MANAGED = f"{BASE}/managed.yaml"
ENTRY = "skills/elantio/SKILL.md"
ENGINEERING = "skills/elantio-engineering/SKILL.md"
SOFTWARE = "skills/elantio-software/SKILL.md"
IC = "skills/elantio-ic/SKILL.md"
DEBUG = "skills/elantio-debug/SKILL.md"
REQUIRED = ("AGENTS.md", ENTRY, ENGINEERING, SOFTWARE, IC, DEBUG,
            "docs/agent-communication.md", "docs/workflow-automation.md",
            "docs/templates/project/README.md", "docs/templates/task/README.md",
            "src/elantio/resources/digital_ic/roles.md",
            "src/elantio/resources/digital_ic/planning.md",
            ".verilantern/managed/projects/verilantern/projects/v1/spec/runtime-compatibility.md")
OFFICIAL_REPOSITORY = "Elespeed/Elantio"
OFFICIAL_ORIGIN = "https://github.com/Elespeed/Elantio"
LEGACY_OFFICIAL_REPOSITORIES = ("Elespeed/VeriLantern",)
_TRUSTED_REPOSITORIES = (OFFICIAL_REPOSITORY, *LEGACY_OFFICIAL_REPOSITORIES)
_ORIGIN_PATTERN = re.compile(
    r"(?:(?:https://|ssh://git@)(?i:github\.com)/|git@(?i:github\.com):)"
    r"(?P<repository>(?i:elespeed/(?:elantio|verilantern)))(?i:\.git)?",
    re.ASCII,
)
PROFILES = {
    "general": ([ENGINEERING], [], "通用托管工作流，使用项目原生构建与测试工具。"),
    "software": ([ENGINEERING, SOFTWARE], ["python"],
                 "Python 提供运行时支持。C++/MFC 等使用原生构建、测试工具及托管工作流。"),
    "digital_ic": ([ENGINEERING, IC, DEBUG], ["digital_ic"],
                   "Verilator 和 UVM 仅用于 digital_ic，按项目配置选用。"),
}
LEGACY_MARKERS = {
    "AGENTS.md": ("<!-- VERILANTERN:BOOTSTRAP:START -->", "<!-- VERILANTERN:BOOTSTRAP:END -->"),
    ".gitignore": ("# >>> VERILANTERN:BOOTSTRAP:START >>>", "# <<< VERILANTERN:BOOTSTRAP:END <<<"),
}
MARKERS = {
    name: (start.replace("VERILANTERN:BOOTSTRAP:START", "ELANTIO:BOOTSTRAP:BEGIN"),
           end.replace("VERILANTERN:", "ELANTIO:"))
    for name, (start, end) in LEGACY_MARKERS.items()
}
LEGACY_BEGIN_MARKERS = {
    name: (start.replace(":START", ":BEGIN"), end)
    for name, (start, end) in LEGACY_MARKERS.items()
}

IGNORES = (".elantio/local/", ".elantio/runs/", ".elantio/config.local.*",
           ".elantio/managed/**/binding.json")
WORKSPACE_DIRS = ("config", "projects", "worktrees", "locks", "knowledge")
POLICY = {
    "schema_version": 1,
    "default_remote": "origin",
    "default_verification_tier": "l2",
    "default_verification_mode": "fast",
    "require_clean_source_on_verify": True,
}
COMMIT = re.compile(r"[0-9a-f]{40}", re.I)
PRIVATE = re.compile(r"[a-z]:[\\/]|/(?:Users|home|mnt)/|file://", re.I)
BASE_LOCAL_FIELDS = {"repo_fingerprint", "repo_root", "vl_source_root", "elantio_cli_executable",
                "vl_commit", "skills_root", "workspace_path", "installed_at"}
CLI_FIELDS = {"python_executable", "cli_entrypoint_kind", "cli_invocation"}
LOCAL_FIELDS = BASE_LOCAL_FIELDS | CLI_FIELDS


class _PathViolation(ValueError):
    pass


class _Problem(ValueError):
    def __init__(self, code: str, message: str, exit_code: int = 3):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def _absolute(value: Path | str) -> Path:
    path = Path(value).expanduser().absolute()
    # 检查归一化前的路径，防止 link/../b 隐藏重解析点。
    for part in (*reversed(path.parents), path):
        if storage._reparse(part):
            raise _PathViolation(f"禁止符号链接或重解析点: {part}")
    return path.resolve()


def _safe(root: Path, relative: str | Path) -> Path:
    try:
        return storage.safe_path(root, relative)
    except ValueError as exc:
        raise _PathViolation(str(exc)) from exc


def _origin(url: str) -> str | None:
    # 共享清单仅记录网络仓库标识。
    try:
        if "://" in url:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https", "ssh", "git"} or not parts.hostname:
                return None
            host = parts.hostname
            host = f"[{host}]" if ":" in host else host
            authority = f"{host}:{parts.port}" if parts.port else host
            path = parts.path.lstrip("/")
            result = f"{parts.scheme}://{authority}/{path}"
        else:
            match = re.fullmatch(r"(?:[^/@:]+@)?([a-zA-Z0-9.-]+):([^?#]+)(?:[?#].*)?", url)
            if not match:
                return None
            host, path = match.groups()
            result = f"{host.lower()}:{path}"
        if path and not path.startswith("/") and "@" not in path and "\\" not in path and not PRIVATE.search("/" + path):
            return result
    except ValueError:
        pass
    return None


def inspect_source(source_root=None) -> dict:
    root = _absolute(source_root if source_root is not None else Path(__file__).resolve().parents[3])
    missing = []
    for relative in REQUIRED:
        try:
            if not root.is_dir():
                raise FileNotFoundError(root)
            _safe(root, relative).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            missing.append(relative)
    rc, top = _git_run(root, "rev-parse", "--show-toplevel")
    checkout = rc == 0 and Path(top).resolve() == root
    commit = branch = origin = None
    clean = official = False
    if checkout:
        rc, head = _git_run(root, "rev-parse", "HEAD")
        commit = head.lower() if rc == 0 and COMMIT.fullmatch(head) else None
        rc, name = _git_run(root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = name if rc == 0 else None
        rc, url = _git_run(root, "config", "--get-all", "remote.origin.url")
        match = _ORIGIN_PATTERN.fullmatch(url) if rc == 0 else None
        if match:
            origin = next(repo for repo in _TRUSTED_REPOSITORIES
                          if repo.casefold() == match["repository"].casefold())
        rc, status = _git_run(root, "status", "--porcelain", "--untracked-files=all")
        clean = rc == 0 and not status
        if commit:
            rc, tree = _git_run(root, "ls-tree", "-r", "--name-only", "HEAD")
            tracked = set(tree.splitlines()) if rc == 0 else set()
            missing = [relative for relative in REQUIRED if relative in missing or relative not in tracked]
            rc, remote_head = _git_run(root, "rev-parse", "--verify", "refs/remotes/origin/main")
            official = origin is not None and rc == 0 and remote_head == commit
    try:
        package = version("elantio")
    except PackageNotFoundError:
        package = None
    return {
        "source_root": str(root), "skills_root": str(root / "skills"),
        "source_kind": "git_checkout" if checkout and not missing else "incomplete",
        "missing_files": missing, "commit": commit, "branch": branch, "repository": origin,
        "origin_kind": _origin_kind(origin),
        "source_clean": clean, "cli_colocated": Path(elantio.__file__).resolve().is_relative_to(root),
        "release_status": "official" if official else "candidate", "package_version": package,
    }


def _origin_kind(repository):
    if repository == OFFICIAL_REPOSITORY:
        return "canonical"
    if repository in LEGACY_OFFICIAL_REPOSITORIES:
        return "pre_rename_legacy"
    return None


def _source_problem(source: dict) -> str | None:
    if source["source_kind"] != "git_checkout" or not source["cli_colocated"]:
        return "incomplete_vl_source"
    if not source["commit"]:
        return "unknown_vl_commit"
    if source["repository"] not in _TRUSTED_REPOSITORIES:
        return "unofficial_vl_source"
    if not source["source_clean"]:
        return "dirty_vl_source"
    return None


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _doc(path: Path) -> dict | None:
    raw = _read(path)
    return storage.parse_doc_bytes(raw, path.suffix, str(path)) if raw is not None else None


def _encode(path: Path, data: dict) -> bytes:
    if path.suffix == ".json":
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return yaml.dump(data, Dumper=storage._DocumentDumper, allow_unicode=True, sort_keys=False).encode("utf-8")


def _agent_lines(commit: str, profile: str) -> tuple[str, ...]:
    return (
        f"Elantio commit: {commit}",
        "PowerShell: $r = Get-Content -Raw -Encoding UTF8 .elantio/local/install.json | ConvertFrom-Json; "
        "$exe, $rest = $r.cli_invocation; & $exe @rest install --check",
        "Linux/WSL (Bash): mapfile -t vl_argv < <(jq -r '.cli_invocation[]' "
        '.elantio/local/install.json); "${vl_argv[@]}" install --check',
        f"核对固定提交与 Skills 来源，再读取 {ENTRY}。",
        "没有 elantio_cli_executable 时使用记录的 Python 模块入口。",
        f"按任务读取领域 Skill: {', '.join(PROFILES[profile][0])}。",
        "沿用同一 cli_invocation 运行 status。执行和交付遵循仓库策略及会话授权。",
    )


def _block(name: str, raw: bytes, lines: tuple[str, ...]) -> bytes:
    start, end = (marker.encode("ascii") for marker in MARKERS[name])
    offset = 3 if raw.startswith(b"\xef\xbb\xbf") else 0
    content = raw[offset:]
    first_newline = re.search(rb"\r\n|\n|\r", content)
    newline = first_newline.group() if first_newline else b"\n"
    generated = newline.join((start, *(line.encode("utf-8") for line in lines), end))
    legacy_starts = [markers[name][0].encode("ascii") for markers in (LEGACY_MARKERS, LEGACY_BEGIN_MARKERS)]
    legacy_end = LEGACY_MARKERS[name][1].encode("ascii")
    if any(marker in content for marker in (*legacy_starts, legacy_end)):
        if start in content or end in content or sum(marker in content for marker in legacy_starts) > 1:
            raise _Problem("invalid_bootstrap_markers", f"??????: {name}", 1)
        start = next((marker for marker in legacy_starts if marker in content), legacy_starts[0])
        end = legacy_end
    elif start not in content and end not in content:
        separator = newline if content and not content.endswith((b"\n", b"\r")) else b""
        return raw + separator + generated + newline

    def marker_line(marker):
        return re.search(rb"(?:\A|(?<=[\r\n]))" + re.escape(marker) + rb"(?=\r\n|\n|\r|\Z)", content)

    first, last = marker_line(start), marker_line(end)
    if content.count(start) != 1 or content.count(end) != 1 or not first or not last or first.start() >= last.start():
        raise _Problem("invalid_bootstrap_markers", f"引导标记无效: {name}", 1)
    return raw[:offset + first.start()] + generated + raw[offset + last.end():]


def init_repository(repo) -> Path:
    """????????????????????"""
    repo = _absolute(repo)
    layout.require_writable(repo)
    agents = _safe(repo, "AGENTS.md")
    config = _safe(repo, layout.CONFIG_FILE)
    raw = _read(agents) or b""
    current = tuple(marker.encode("ascii") for marker in MARKERS["AGENTS.md"])
    bootstrap = _block("AGENTS.md", raw, (f"Run elantio status and read {ENTRY}.",)) if not all(
        marker in raw for marker in current
    ) else raw
    root = storage.init_managed(repo)
    if not config.exists():
        storage.write_text(config, layout.DEFAULT_CONFIG.decode("ascii"))
    if raw != bootstrap:
        storage.write_text(agents, bootstrap.decode("utf-8"))
    return root


def _agent_commits(raw: bytes) -> set[str]:
    # 同时识别同一行的版本和标题后紧接的版本声明。
    commits = set()
    lines = raw.splitlines()
    for index, line in enumerate(lines):
        if re.search(rb"elantio|verilantern", line, re.I):
            following = lines[index + 1] if index + 1 < len(lines) else b""
            if re.match(rb"\s*(?:[-*]\s*)?(?:commit|sha|revision|\xe6\x8f\x90\xe4\xba\xa4|\xe7\x89\x88\xe6\x9c\xac)\b", following, re.I):
                line += b" " + following
            commits.update(sha.decode("ascii").lower() for sha in
                           re.findall(rb"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", line, re.I))
    return commits


def _shared(source: dict, profile: str, project: str, adopted: bool) -> dict:
    skills, domains, note = PROFILES[profile]
    return {
        "schema_version": 1, "installer": "elantio-bootstrap",
        "source": {key: source[key] for key in ("repository", "commit", "release_status", "package_version", "origin_kind")},
        "profile": profile, "root_project": project, "adopted": adopted,
        "skills": {"entry": ENTRY, "domain_skills": list(skills)},
        "runtime_support": {"declared_domains": list(domains), "note": note},
        "managed_blocks": {name: {"start": start, "end": end} for name, (start, end) in MARKERS.items()},
    }


def _validate_shared(doc: dict) -> None:
    if type(doc.get("schema_version")) is int and doc["schema_version"] == 2:
        from .launcher import _identity

        _identity(doc)
        profile = doc.get("profile", "general")
        if not isinstance(profile, str) or profile not in PROFILES:
            raise ValueError("安装清单 profile 无效")
        if "root_project" in doc:
            storage._id(doc["root_project"])
        return
    storage._schema(doc, {"installer", "source", "profile", "root_project", "adopted", "skills",
                          "runtime_support", "managed_blocks"})
    profile, source = doc["profile"], doc["source"]
    if (not isinstance(profile, str) or profile not in PROFILES or type(doc["adopted"]) is not bool
            or not isinstance(source, dict) or set(source) != {"repository", "commit", "release_status", "package_version", "origin_kind"}):
        raise ValueError("安装清单 profile、adopted 或 source 无效")
    storage._id(doc["root_project"])
    origin, package = source["repository"], source["package_version"]
    if (not isinstance(source["commit"], str) or not COMMIT.fullmatch(source["commit"])
            or source["release_status"] not in ("candidate", "official")
            or origin not in _TRUSTED_REPOSITORIES
            or source["origin_kind"] != _origin_kind(origin)
            or (package is not None and (not isinstance(package, str) or not re.fullmatch(r"[\w.+!-]+", package)))
            or doc != _shared(source, profile, doc["root_project"], doc["adopted"])):
        raise ValueError("安装清单来源、版本或引导字段无效")


def _repo_paths(repo: Path) -> dict[str, Path]:
    names = (SHARED, LOCAL, MANAGED, layout.CONFIG_FILE, policy.CANDIDATE_POLICY_REL, policy.TRUSTED_POLICY_REL,
             f"{BASE}/managed/projects", f"{BASE}/agents.yaml", f"{BASE}/runs", *MARKERS)
    return {name: _safe(repo, name) for name in names}


def _managed_projects(repo: Path, path: Path) -> dict:
    doc = _doc(path)
    if doc is None:
        return {}
    storage._schema(doc, {"projects"} if "projects" in doc else set())
    projects = doc.get("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("托管清单 projects 必须是工程映射")
    roots = {}
    for key, relative in projects.items():
        storage._id(key)
        if not isinstance(relative, str) or not relative or Path(relative).anchor:
            raise _PathViolation("托管工程路径必须相对于 managed")
        project_path = _safe(repo, f"{BASE}/managed/{relative}")
        if project_path.name != "project.yaml":
            raise ValueError("托管清单必须指向工程定义文件")
        project = _doc(project_path)
        if (not project or type(project.get("schema_version")) is not int
                or project["schema_version"] != 1 or project.get("id") != key):
            raise ValueError(f"托管项目无效: {key}")
        if "parent_id" not in project:
            roots[key] = relative
    if (repo / BASE / "managed").is_dir():
        storage.managed_manifest(repo)
    return roots


def _workspace_paths(repo: Path, value: Path | str) -> dict[str, Path]:
    root = _absolute(value)
    if root.is_relative_to(repo):
        raise _PathViolation(f"工作区必须位于仓库外: {root}")
    anchor = next(path for path in (root, *root.parents) if path.exists())
    return {name: _safe(anchor, root.relative_to(anchor) / name)
            for name in ("workspace.yaml", "repo-binding.json", ".vl-init.lock", *WORKSPACE_DIRS)}


def _workspace_state(paths: dict[str, Path], fingerprint: str) -> tuple[dict | None, dict | None]:
    try:
        binding = _doc(paths["repo-binding.json"])
        if binding is not None:
            # 外部绑定继续使用原有协议，安装架构版本作为独立字段。
            binding_fields = {"repo_fingerprint", "repo_root"}
            validation = (binding if "install_schema_version" not in binding else
                          {key: binding.get(key) for key in {"schema_version", *binding_fields}})
            storage._schema(validation, binding_fields)
            if (not isinstance(binding["repo_fingerprint"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", binding["repo_fingerprint"])
                    or not isinstance(binding["repo_root"], str) or not binding["repo_root"]):
                raise ValueError("工作区绑定字段无效")
    except (OSError, ValueError):
        _require_empty_workspace(paths)
        raise
    if binding is None:
        _require_empty_workspace(paths)
    else:
        if binding["repo_fingerprint"] != fingerprint:
            raise _Problem("workspace_repo_mismatch", "工作区已绑定到其他 Git 仓库")
    manifest = _doc(paths["workspace.yaml"])
    if manifest is not None:
        storage._schema(manifest, set())
    return manifest, binding


def _require_empty_workspace(paths: dict[str, Path]) -> None:
    workspace_root = paths["workspace.yaml"].parent
    if workspace_root.exists() and (not workspace_root.is_dir() or next(workspace_root.iterdir(), None) is not None):
        raise _Problem("unowned_populated_workspace", "已有内容的工作区缺少有效的仓库绑定")


def resolve_installed_workspace(repo: Path) -> str | None:
    """验证本机安装记录和外部工作区归属，供只读发现和状态命令使用。"""
    try:
        repo = _absolute(repo)
        local = _doc(_safe(repo, layout.read_relative(repo, LOCAL)))
        if local is None:
            return None
        if layout.migration_notice(repo):
            if type(local.get("schema_version")) is not int or local["schema_version"] != 1:
                return None
        elif local.get("schema_version") == 2:
            from .launcher import resolve_project_kernel
            resolve_project_kernel(repo)
        else:
            storage._schema(local, LOCAL_FIELDS if CLI_FIELDS & local.keys() else BASE_LOCAL_FIELDS)
        fingerprint = policy.repo_identity_fingerprint(repo)["repo_fingerprint"]
        workspace = local.get("workspace_path")
        repo_root = local.get("repo_root")
        if (local.get("repo_fingerprint") != fingerprint
                or not isinstance(workspace, str) or not workspace or not Path(workspace).is_absolute()
                or not isinstance(repo_root, str) or not repo_root or not Path(repo_root).is_absolute()):
            return None
        if _absolute(repo_root) != repo:
            return None
        paths = _workspace_paths(repo, workspace)
        if _absolute(workspace) != paths["workspace.yaml"].parent:
            return None
        manifest, binding = _workspace_state(paths, fingerprint)
        if manifest is not None and binding is not None:
            return str(paths["workspace.yaml"].parent)
    except (OSError, ValueError):
        return None
    return None


def _validate_ignore_coverage(repo: Path) -> None:
    for relative in (LOCAL, f"{BASE}/runs/.vl-check"):
        if _git_run(repo, "check-ignore", "--quiet", "--", relative)[0] != 0:
            raise _Problem("gitignore_coverage_missing", f"Git 未忽略 {relative}", 1)


def _validate_local_index(repo: Path) -> None:
    rc, tracked = _git_run(repo, "ls-files", "--", f"{BASE}/local")
    if rc:
        raise _Problem("invalid_install_state", "无法检查 Git 索引中的本机安装记录", 1)
    if tracked:
        raise _Problem("local_metadata_tracked", "Git 索引已跟踪 .elantio/local 下的本机文件", 1)


def _validate_authoritative(repo: Path, managed: Path, *, exit_code: int) -> None:
    if managed.exists() or storage.managed_root(repo).exists():
        try:
            aggregate = aggregate_repository(repo, write=False)
        except (OSError, ValueError) as exc:
            raise _Problem("corrupted_managed_state", str(exc), exit_code) from exc
        errors = [issue["message"] for issue in aggregate["issues"] if issue["severity"] == "error"]
        if errors:
            raise _Problem("corrupted_managed_state", "；".join(errors), exit_code)
    registry = agent_identity.load_agent_registry(repo)
    if registry["present"] and not registry["healthy"]:
        raise _Problem("corrupted_agent_registry", str(registry["violations"]), exit_code)


def _project_default(repo: Path) -> str:
    name = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo.name).strip("-_").lower()[:96]
    try:
        return storage._id(name)
    except ValueError:
        return "project"


def _cli_record():
    python = Path(sys.executable).absolute()
    names = ("elantio.exe",) if os.name == "nt" else ("elantio",)
    candidates = (Path(sys.argv[0]).absolute(), *(python.parent / name for name in names))
    executable = next((str(path) for path in candidates
                       if path.parent == python.parent and path.name.lower() in names
                       and path.is_file() and os.access(path, os.X_OK)
                       and path.resolve().parent == python.parent.resolve()
                       and not path.samefile(python)), None)
    return {
        "elantio_cli_executable": executable,
        "python_executable": str(python),
        "cli_entrypoint_kind": "console_script" if executable else "python_module",
        "cli_invocation": [executable] if executable else [str(python), "-m", "elantio"],
    }


def _global_cli_record():
    from .launcher import launcher_home, shim_path

    shim = str(shim_path(launcher_home()))
    return {
        "elantio_cli_executable": shim,
        "cli_entrypoint_kind": "global_shim",
        "cli_invocation": [shim],
        "python_executable": str(Path(sys.executable).absolute()),
    }


def _local_record(repo, fingerprint, source, workspace, prior, kernel):
    record = {
        "schema_version": 1, "repo_fingerprint": fingerprint, "repo_root": str(repo),
        "vl_source_root": source["source_root"], "vl_commit": source["commit"],
        "skills_root": source["skills_root"], "workspace_path": str(workspace),
        **_cli_record(),
    }
    if kernel:
        _, directory = kernel
        record = {**(prior or {}), **record, **_global_cli_record(), "schema_version": 2,
                  "vl_source_root": str(directory), "skills_root": str(directory / "skills")}
        record.pop("installed_at", None)
    if prior and all(prior.get(key) == value for key, value in record.items()):
        record["installed_at"] = prior.get("installed_at")
    record["installed_at"] = record.get("installed_at") or datetime.now(timezone.utc).isoformat()
    return record


def _check_cli(local, result):
    details = {key: local.get(key) for key in sorted(CLI_FIELDS | {"elantio_cli_executable"})}
    result["cli_entrypoint"] = details
    python = details["python_executable"]
    executable = details["elantio_cli_executable"]
    kind = details["cli_entrypoint_kind"]
    recorded = details["cli_invocation"]
    active_python = Path(sys.executable).absolute()
    names = {"elantio.exe"} if os.name == "nt" else {"elantio"}
    issue = None
    if not isinstance(python, str) or Path(python) != active_python:
        issue = "python_executable_mismatch"
    elif not Path(python).is_file():
        issue = "python_executable_missing"
    elif kind == "console_script":
        if not isinstance(executable, str) or Path(executable).name.lower() not in names:
            issue = "invalid_console_script_name"
        elif Path(executable).parent != Path(python).parent:
            issue = "console_script_outside_pinned_environment"
        elif not Path(executable).is_file() or not os.access(executable, os.X_OK):
            issue = "console_script_missing_or_not_executable"
        elif (Path(executable).resolve().parent != active_python.parent.resolve()
              or Path(executable).samefile(active_python) or recorded != [executable]):
            issue = "console_script_invocation_mismatch"
    elif kind == "global_shim" and local.get("schema_version") == 2:
        shim = _global_cli_record()["elantio_cli_executable"]
        if executable != shim or recorded != [shim]:
            issue = "global_shim_invocation_mismatch"
        elif not Path(shim).is_file() or not os.access(shim, os.X_OK):
            issue = "global_shim_missing_or_not_executable"
    elif kind != "python_module" or executable is not None or recorded != [python, "-m", "elantio"]:
        issue = "python_module_invocation_mismatch"
    details.update(verified=issue is None, issue=issue)
    if issue:
        raise _Problem("cli_entrypoint_invalid", f"{issue}: refresh the pinned local install record", 1)


def _plan(repo, paths, workspace_paths, source, result, requested_project, adopt, kernel):
    fingerprint = result["target"]["repo_fingerprint"]
    workspace = workspace_paths["workspace.yaml"].parent
    profile = result["profile"]
    managed = paths[MANAGED]
    _validate_local_index(repo)
    prior_shared = _doc(paths[SHARED])
    if adopt and not managed.exists() and prior_shared is None:
        raise _Problem("nothing_to_adopt", "未找到 managed.yaml 或 install.yaml")
    if not adopt and prior_shared is None and managed.exists():
        raise _Problem("adoption_required", "仓库已有托管清单但缺少 install.yaml，请使用 --adopt 进行无损纳管")
    if prior_shared is not None:
        _validate_shared(prior_shared)
        if prior_shared.get("schema_version") == 2:
            from .launcher import pin_matches

            if not kernel or not pin_matches(prior_shared, kernel[0]):
                raise _Problem("version_conflict", "现有安装固定在另一 Elantio 内核")
        elif prior_shared["source"]["commit"].lower() != source["commit"]:
            raise _Problem("version_conflict", "现有安装固定在另一 Elantio 版本")
    prior_commits = _agent_commits(_read(paths["AGENTS.md"]) or b"")
    if adopt and prior_shared is None and not prior_commits:
        raise _Problem("unknown_prior_version", "AGENTS.md 缺少 40 位 Elantio 提交固定值")
    if prior_commits - {source["commit"]}:
        raise _Problem("version_conflict", "AGENTS.md 引用了另一 Elantio 版本")
    try:
        projects = _managed_projects(repo, managed)
    except _PathViolation:
        raise
    except (ValueError, OSError) as exc:
        raise _Problem("corrupted_managed_state", str(exc), 3 if adopt else 1) from exc
    _validate_authoritative(repo, managed, exit_code=3 if adopt else 1)
    if requested_project is None and len(projects) > 1:
        raise _Problem("ambiguous_root_project", f"请通过 --project 指定根工程：{', '.join(sorted(projects))}", 1)
    project = requested_project or (prior_shared or {}).get("root_project")
    if project is not None:
        storage._id(project)
    if project is None:
        project = next(iter(projects), _project_default(repo))
    result["root_project"] = project
    if projects and project not in projects:
        raise _Problem("root_project_conflict", f"托管清单中没有根工程 {project}", 1)
    project_file = None
    if not projects:
        project_file = _safe(repo, f"{BASE}/managed/projects/{project}/project.yaml")
        if project_file.parent.exists():
            raise _Problem("root_project_conflict", f"工程目录已存在: {project_file.parent}", 1)
    manifest, binding = _workspace_state(workspace_paths, fingerprint)
    prior_local = _doc(paths[LOCAL])
    adopted = adopt or bool((prior_shared or {}).get("adopted"))
    binding_path = workspace_paths["repo-binding.json"]
    policies = policy.resolve_effective_policy(repo)
    if not policies["healthy"] or policies["escalation_attempts"] or policies["effective_grants"]["force_push"]:
        raise _Problem("unhealthy_policy", "仓库策略存在违规或候选提权尝试", 1)

    # None 表示在真实执行时由现有存储初始化入口生成内容。
    files = {}

    def add(path, new, old):
        files[path] = (old, new)
        action = "unchanged" if old == new and new is not None else ("create" if old is None else "update")
        result["operations"].append({"path": str(path), "action": action})

    for name, lines in (("AGENTS.md", _agent_lines(source["commit"], profile)), (".gitignore", IGNORES)):
        path = paths[name]
        old = _read(path)
        add(path, _block(name, old or b"", lines), old)
    shared = _shared(source, profile, project, adopted)
    if kernel:
        from .launcher import FIELDS

        shared = {**(prior_shared or {}), **shared, "schema_version": 2,
                  **{key: kernel[0][key] for key in FIELDS}}
    for path, doc in (
        (paths[SHARED], shared),
        (paths[LOCAL], _local_record(repo, fingerprint, source, workspace, prior_local, kernel)),
        (binding_path, binding if binding is not None else {
            "schema_version": 1, "repo_fingerprint": fingerprint, "repo_root": str(repo),
        }),
        (paths[policy.CANDIDATE_POLICY_REL], POLICY),
    ):
        old = _read(path)
        keep = (path == binding_path or path == paths[policy.CANDIDATE_POLICY_REL]) and old is not None
        add(path, old if keep else _encode(path, doc), old)
    config = paths[layout.CONFIG_FILE]
    old = _read(config)
    add(config, layout.DEFAULT_CONFIG if old is None else old, old)
    old = _read(managed)
    add(managed, None if project_file else old, old)
    if project_file is not None:
        add(project_file, None, None)
        add(_safe(repo, f"{BASE}/managed/projects/{project}/status.json"), None, None)
    workspace_file = workspace_paths["workspace.yaml"]
    old = _read(workspace_file)
    add(workspace_file, None if manifest is None else old, old)
    return files, project_file, manifest is None


def _check(repo, paths, workspace_paths, source, result):
    fingerprint = result["target"]["repo_fingerprint"]
    manifest, binding = _workspace_state(workspace_paths, fingerprint)
    shared, local = _doc(paths[SHARED]), _doc(paths[LOCAL])
    if shared is None or local is None:
        raise _Problem("missing_install_metadata", "缺少共享安装清单或本机安装记录", 1)
    _validate_shared(shared)
    schema = shared["schema_version"]
    if type(local.get("schema_version")) is not int or local["schema_version"] != schema:
        raise _Problem("invalid_local_install", "共享和本机安装记录架构版本不一致", 1)
    if schema == 1:
        storage._schema(local, LOCAL_FIELDS)
        commit = shared["source"]["commit"].lower()
        source_root = Path(source["source_root"])
    else:
        from .launcher import resolve_project_kernel

        commit = shared["commit_sha"]
        source_root = resolve_project_kernel(repo)
        if local.get("cli_entrypoint_kind") != "global_shim":
            raise _Problem("cli_entrypoint_invalid", "共享内核需要全局启动器入口", 1)
    _check_cli(local, result)
    profile = shared.get("profile", "general")
    result["profile"] = profile
    if local.get("repo_fingerprint") != fingerprint:
        raise _Problem("repo_fingerprint_mismatch", "本机安装记录属于其他 Git 仓库", 1)
    fields = {"repo_root", "vl_source_root", "vl_commit", "skills_root"}
    if schema == 1 or "workspace_path" in local:
        fields.add("workspace_path")
    if schema == 1 or "installed_at" in local:
        fields.add("installed_at")
    if any(not isinstance(local.get(key), str) or not local[key] for key in fields):
        raise _Problem("invalid_local_install", "本机安装记录字段无效", 1)
    if "installed_at" in fields:
        timestamp = datetime.fromisoformat(local["installed_at"].replace("Z", "+00:00"))
        if timestamp.utcoffset() != timezone.utc.utcoffset(None):
            raise _Problem("invalid_local_install", "安装时间必须为 UTC", 1)
    if local["vl_commit"] != commit or source["commit"] != commit:
        raise _Problem("version_conflict", "运行中的 Elantio 与固定提交不一致", 1)
    if (_absolute(local["vl_source_root"]) != source_root
            or _absolute(local["skills_root"]) != source_root / "skills"):
        raise _Problem("source_location_mismatch", "运行中的 CLI 与本机记录的 Skill 来源不一致", 1)
    if (_absolute(local["repo_root"]) != repo
            or ("workspace_path" in fields
                and _absolute(local["workspace_path"]) != workspace_paths["workspace.yaml"].parent)):
        raise _Problem("local_binding_mismatch", "仓库或工作区路径与本机记录不一致", 1)
    if "workspace_path" in fields and (manifest is None or binding is None):
        raise _Problem("missing_workspace_binding", "缺少工作区清单或仓库绑定", 1)
    _validate_authoritative(repo, paths[MANAGED], exit_code=1)
    projects = _managed_projects(repo, paths[MANAGED])
    project = shared.get("root_project")
    result["root_project"] = project if project is not None else (next(iter(projects)) if len(projects) == 1 else None)
    if project is not None and project not in projects:
        raise _Problem("corrupted_managed_state", "托管清单中缺少根工程", 1)
    for name, lines in (("AGENTS.md", _agent_lines(commit, profile)), (".gitignore", IGNORES)):
        raw = _read(paths[name])
        if schema == 2 and raw is not None:
            start, end = (marker.encode("ascii") for marker in MARKERS[name])
            block = raw.partition(start)[2].partition(end)[0]
            existing_lines = tuple(block.decode("utf-8").splitlines()[1:])
            if name == "AGENTS.md":
                previous_lines = (
                    f"Elantio commit: {commit}",
                    "Run elantio version to verify the pinned kernel.",
                    "Use the shared kernel's skills/elantio/SKILL.md for project work.",
                )
                valid = existing_lines in (lines, previous_lines)
            else:
                valid = set(lines).issubset(existing_lines)
            lines = existing_lines
        else:
            valid = raw is not None
        if not valid or _block(name, raw, lines) != raw:
            raise _Problem("bootstrap_block_mismatch", f"引导块缺失或内容不一致: {name}", 1)
    _validate_ignore_coverage(repo)
    resolved = policy.resolve_effective_policy(repo)
    if not resolved["healthy"] or resolved["effective_grants"]["force_push"] or resolved["escalation_attempts"]:
        raise _Problem("unhealthy_policy", "仓库策略存在违规或候选提权尝试", 1)


def migration_lock_path(repo: Path) -> Path:
    code, git_dir = _git_run(repo, "rev-parse", "--absolute-git-dir")
    if code or not git_dir:
        raise ValueError("Cannot locate Git worktree metadata")
    return _safe(_absolute(git_dir), "verilantern-bootstrap.lock")


@contextmanager
def _lock(path: Path):
    _absolute(path)
    with ExitStack() as stack:
        try:
            stack.enter_context(storage.file_lock_retry(path))
        except BlockingIOError as exc:
            raise _Problem("lock_contention", f"安装锁已被占用: {path}") from exc
        yield


class _Transaction:
    def __init__(self, fault_hook):
        self.hook = fault_hook
        self.files = {}
        self.directories = []

    def mkdir(self, path: Path):
        _absolute(path)
        pending = []
        while not path.is_dir():
            pending.append(path)
            path = path.parent
        for directory in reversed(pending):
            try:
                directory.mkdir()
            except FileExistsError:
                _absolute(directory)
                if not directory.is_dir():
                    raise
            else:
                self.directories.append(directory)

    def write(self, path: Path, old: bytes | None, new: bytes):
        _absolute(path)
        # 直接比较计划中的原始字节，回滚时核对本次写入的摘要。
        if _read(path) != old:
            raise _Problem("concurrent_edit", f"安装期间文件已改变: {path}", 1)
        if old == new:
            return
        self.mkdir(path.parent)
        self.files[path] = (old, hashlib.sha256(new).digest())
        _write_bytes_atomic(path, new)
        if self.hook is not None:
            self.hook("after_write", path)

    def rollback(self) -> list[str]:
        errors = []
        for path, (old, digest) in reversed(self.files.items()):
            try:
                _absolute(path)
                current = _read(path)
                if current is None or hashlib.sha256(current).digest() != digest:
                    continue
                if old is None:
                    path.unlink()
                else:
                    _write_bytes_atomic(path, old)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        return errors

    def remove_empty_directories(self):
        for path in reversed(self.directories):
            try:
                _absolute(path)
                path.rmdir()
            except (OSError, ValueError):
                pass


def _materialize(repo, project, project_file, workspace_paths, new_workspace):
    # 在隔离目录复用既有初始化器。它们的临时锁和中间写入不进入目标仓库。
    generated = {}
    if project_file is None and not new_workspace:
        return generated
    with tempfile.TemporaryDirectory(prefix="vl-bootstrap-") as staging:
        staging = Path(staging)
        if project_file is not None:
            seed = staging / "repo"
            (seed / ".git").mkdir(parents=True)
            storage.init_managed(seed)
            created = storage.create_managed_project(seed, project, title=repo.name)
            aggregate_repository(seed, write=True)
            manifest = repo / MANAGED
            generated[manifest] = (seed / MANAGED).read_bytes()
            generated[project_file] = (created / "project.yaml").read_bytes()
            generated[project_file.parent / "status.json"] = (created / "status.json").read_bytes()
        if new_workspace:
            seed_workspace = storage.init_workspace(staging / "workspace")
            generated[workspace_paths["workspace.yaml"]] = (seed_workspace / "workspace.yaml").read_bytes()
    return generated


def run_install(repo=None, *, profile="general", workspace=None, project=None, dry_run=False,
                adopt=False, check=False, source_root=None,
                _fault_hook: Callable[[str, Path], None] | None = None) -> dict:
    """计算引导计划、检查安装或提交变更。exit_code 由 CLI 直接使用。"""
    result = {
        "mode": "check" if check else "dry-run" if dry_run else "adopt" if adopt else "install",
        "target": None, "source": None, "workspace": None, "profile": profile, "root_project": project,
        "operations": [], "conflicts": [], "preconditions": {}, "ready": False, "exit_code": 0,
    }
    if check:
        result["healthy"] = False
    try:
        if check and (dry_run or adopt):
            raise _Problem("invalid_arguments", "--check 不能和 --dry-run 或 --adopt 一起使用", 2)
        if profile not in PROFILES:
            raise _Problem("invalid_arguments", f"无效安装 profile: {profile}", 2)
        if project is not None:
            try:
                storage._id(project)
            except ValueError as exc:
                raise _Problem("invalid_arguments", str(exc), 2) from exc
        repo = _absolute(Path.cwd() if repo is None else repo)
        rc, top = _git_run(repo, "rev-parse", "--show-toplevel")
        if rc or Path(top).resolve() != repo:
            detected = f"，检测到仓库根目录 {top}" if rc == 0 else ""
            raise _Problem("not_git_root", f"需要 Git 工作树根目录: {repo}{detected}", 2)
        if notice := layout.migration_notice(repo):
            raise _Problem("legacy_metadata_requires_migration", notice, 1 if check else 3)
        _absolute(repo / ".git")
        identity = policy.repo_identity_fingerprint(repo)
        origin = identity.get("origin_url")
        result["target"] = {**identity, "origin_url": _origin(origin) if origin else None}
        _, common = _git_run(repo, "rev-parse", "--git-common-dir")
        git_dir = _absolute(repo / common)
        paths = _repo_paths(repo)
        result["preconditions"]["git_root"] = True
        from .launcher import pool_source

        source = inspect_source(source_root)
        reason = _source_problem(source)
        kernel = pool_source(Path(source["source_root"]), source if reason is None else None)
        if kernel and Path(source["source_root"]) == kernel[1]:
            release, root = kernel
            repository = _origin(release["source_origin"])
            source.update(source_kind="verified_pool", commit=release["commit_sha"],
                          repository=repository, origin_kind=_origin_kind(repository),
                          source_clean=True, release_status=release["release_status"],
                          package_version=release["software_version"],
                          missing_files=[], skills_root=str(root / "skills"))
            if source["cli_colocated"]:
                reason = None
        result["source"] = source
        _validate_local_index(repo)
        local = _doc(paths[LOCAL])
        default_workspace = repo.parent / f"{repo.name}-elantio-workspace"
        recorded = (local or {}).get("workspace_path")
        if workspace is None and isinstance(recorded, str) and recorded:
            workspace = recorded
        workspace_paths = _workspace_paths(repo, workspace if workspace is not None else default_workspace)
        workspace = workspace_paths["workspace.yaml"].parent
        result["workspace"] = str(workspace)
        result["root_project"] = project or _project_default(repo)
        result["preconditions"].update({
            "complete_vl_checkout": source["source_kind"] == "git_checkout",
            "known_vl_commit": bool(source["commit"]),
            "clean_vl_source": source["source_clean"],
            "cli_colocated": source["cli_colocated"],
            "external_workspace": True,
        })
        if reason:
            if reason == "unofficial_vl_source":
                raise _Problem(reason, f"Elantio 源码的 origin 必须指向 {OFFICIAL_REPOSITORY}", 1 if check else 3)
            raise _Problem(reason, f"需要完整、干净且与运行 CLI 同源的 Git 检出: {source['source_root']}", 1 if check else 3)
        if check:
            _check(repo, paths, workspace_paths, source, result)
            result["healthy"] = True
        else:
            repo_lock = _safe(git_dir, "verilantern-bootstrap.lock")
            lock_id = hashlib.sha256(workspace.name.casefold().encode("utf-8")).hexdigest()[:24]
            workspace_lock = _absolute(workspace.parent / f".vl-bootstrap-{lock_id}.lock")
            _plan(repo, paths, workspace_paths, source, result, project, adopt, kernel)
            if not dry_run:
                tx = _Transaction(_fault_hook)
                try:
                    with _lock(repo_lock):
                        tx.mkdir(workspace.parent)
                        with _lock(workspace_lock):
                            try:
                                result["operations"].clear()
                                paths = _repo_paths(repo)
                                workspace_paths = _workspace_paths(repo, workspace)
                                files, project_file, new_workspace = _plan(
                                    repo, paths, workspace_paths, source, result, project, adopt, kernel)
                                generated = _materialize(
                                    repo, result["root_project"], project_file, workspace_paths, new_workspace)
                                for name in WORKSPACE_DIRS:
                                    tx.mkdir(workspace_paths[name])
                                for path, (old, new) in files.items():
                                    if path == paths[LOCAL]:
                                        _validate_local_index(repo)
                                        _validate_ignore_coverage(repo)
                                    tx.write(path, old, generated[path] if new is None else new)
                            except BaseException:
                                errors = tx.rollback()
                                if errors:
                                    result["rollback_errors"] = errors
                                tx.remove_empty_directories()
                                raise
                except BaseException:
                    tx.remove_empty_directories()
                    raise
        result["ready"] = True
    except _PathViolation as exc:
        result["exit_code"] = 2
        result["conflicts"].append({"code": "unsafe_path", "message": str(exc)})
    except _Problem as exc:
        result["exit_code"] = 1 if check and exc.exit_code == 3 else exc.exit_code
        result["conflicts"].append({"code": exc.code, "message": str(exc)})
    except (OSError, ValueError) as exc:
        result["exit_code"] = 1
        result["conflicts"].append({"code": "invalid_install_state", "message": str(exc)})
    return result


def format_install_text(result: dict) -> str:
    status = "就绪" if result["ready"] else "失败"
    lines = [f"Elantio {result['mode']} · {status}"]
    if result["target"]:
        lines.append(f"仓库 {result['target']['repo_root']}")
    if result["source"]:
        lines.append(f"源码 {result['source']['source_root']} @ {result['source']['commit']}")
        lines.append(f"Skills {result['source']['skills_root']}")
    if result["workspace"]:
        lines.append(f"工作区 {result['workspace']}")
    lines.append(f"Profile {result['profile']} · 工程 {result['root_project']}")
    lines.extend(f"{op['action']} {op['path']}" for op in result["operations"])
    lines.extend(f"{item['code']} {item['message']}" for item in result["conflicts"])
    lines.extend(f"rollback_error {error}" for error in result.get("rollback_errors", []))
    return "\n".join(lines)

