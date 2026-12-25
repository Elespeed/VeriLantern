"""仓库元数据迁移、事务日志与条件回滚。"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import sys
import time
import uuid

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import installer, launcher, policy, storage
from .lifecycle import _git_run
from .state_aggregator import _write_bytes_atomic

SCHEMA_VERSION = 2
LEGACY = ".verilantern"
CURRENT = ".elantio"
PIN = f"{CURRENT}/install.yaml"
BACKUPS = f"{CURRENT}/local/migration-backups"
ID = re.compile(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}")
ROOT_FILES = {"AGENTS.md", ".gitignore", "elantio.toml"}
PRIVATE_KEYS = re.compile(
    r"(?:^|_)(?:authorization|credentials?|tokens?|password|passwd|secret|api_key|private_key|"
    r"access_key|workspace_path|repo_root|source_root|skills_root|cli_invocation|executable|hostname)(?:$|_)", re.I
)


def _root(repo: Path) -> tuple[Path, str, Path]:
    repo = installer._absolute(repo)
    fingerprint = policy.repo_identity_fingerprint(repo)["repo_fingerprint"]
    return repo, fingerprint, installer.migration_lock_path(repo).parent


def _files(root: Path):
    if not root.exists():
        return
    if not root.is_dir():
        raise ValueError(f"Expected a directory: {root}")
    for path in sorted(root.iterdir()):
        safe = installer._safe(root, path.name)
        if safe.is_dir():
            yield from _files(safe)
        elif safe.is_file():
            yield safe
        else:
            raise ValueError(f"Unexpected metadata entry: {safe}")


def _select(version: str | None, commit: str | None, current: dict) -> dict:
    installed = launcher.versions()
    candidates = [item for item in installed if item["verified"]]
    if version is not None:
        candidates = [item for item in candidates if item["software_version"] == version]
    elif commit is not None:
        candidates = [item for item in candidates if item["commit_sha"] == commit.lower()]
    else:
        exact = [item for item in candidates if launcher.pin_matches(current, item)]
        if exact:
            candidates = exact
    if len(candidates) != 1:
        raise ValueError("Select one verified kernel by exact --to-commit or unambiguous --to-version. "
                         "Run elantio versions or elantio update.")
    return candidates[0]


def _private_value(value) -> bool:
    return isinstance(value, str) and bool(re.search(
        r"^(?:[A-Za-z]:[\\/]|/[^/]|\\\\|~[/\\]|file:)|://[^/\s]+@", value
    ))


def _public_install(doc: dict) -> tuple[dict, bool]:
    public = {}
    changed = False
    for key, value in doc.items():
        normalized_key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key) if isinstance(key, str) else ""
        if not normalized_key or PRIVATE_KEYS.search(normalized_key.replace("-", "_")) or _private_value(value):
            changed = True
            continue
        if isinstance(value, dict):
            value, redacted = _public_install(value)
            changed |= redacted
        elif isinstance(value, list):
            # 列表位置可能有语义，含本机数据时整个字段保存在本地。
            if _public_install({str(i): item for i, item in enumerate(value)})[1]:
                changed = True
                continue
        public[key] = value
    return public, changed


def _workspace(repo: Path, fingerprint: str, local: dict) -> tuple[Path | None, dict | None]:
    root_value = local.get("repo_root")
    if ((root_value is not None and (not Path(root_value).is_absolute() or installer._absolute(root_value) != repo))
            or local.get("repo_fingerprint", fingerprint) != fingerprint):
        raise ValueError("Local installation belongs to another host or Git worktree")
    value = local.get("workspace_path") or os.environ.get("ELANTIO_WORKSPACE") or os.environ.get("VERILANTERN_WORKSPACE")
    if not value:
        return None, None
    if not Path(value).is_absolute():
        raise ValueError("External workspace path must be absolute")
    paths = installer._workspace_paths(repo, value)
    root = paths["workspace.yaml"].parent
    if not paths["workspace.yaml"].is_file():
        raise ValueError("External workspace is unavailable on this host")
    binding = installer._doc(paths["repo-binding.json"])
    if binding is not None and (
        binding.get("repo_fingerprint") != fingerprint
        or not isinstance(binding.get("repo_root"), str)
        or installer._absolute(binding["repo_root"]) != repo
    ):
        raise ValueError("External workspace belongs to another Git worktree")
    if binding is None and not (root_value and local.get("repo_fingerprint") == fingerprint):
        raise ValueError("External workspace has no trusted repository binding")
    return root, binding


def _check_leases(repo: Path, workspace: Path | None) -> None:
    roots = [installer._safe(repo, f"{base}/local/{kind}")
             for base in (LEGACY, CURRENT) for kind in ("claims", "handoff")]
    if workspace is not None:
        roots.append(installer._safe(workspace, "locks"))
    now = time.time()
    for root in roots:
        for path in _files(root):
            if path.suffix != ".json":
                continue
            doc = installer._doc(path)
            expiry = doc.get("expires_at_epoch")
            if ("claims" in path.parts and expiry is None and doc.get("released") is not True):
                raise ValueError(f"Cannot validate task lease at {path}")
            if expiry is not None and doc.get("released") is not True and float(expiry) > now:
                raise ValueError(f"Active task lease at {path}. Release it before migrating.")
            for tx in doc.get("transactions", {}).values():
                if tx.get("state") in {"claimed", "in_progress"}:
                    expires = datetime.fromisoformat(tx["lease_expires_at"].replace("Z", "+00:00"))
                    if expires.timestamp() > now:
                        raise ValueError(f"Active handoff lease at {path}. Resolve it before migrating.")


def _validate_legacy_local(repo: Path) -> None:
    relative = f"{LEGACY}/local"
    code, head = _git_run(repo, "rev-parse", "--verify", "--quiet", "HEAD")
    if code not in (0, 1):
        raise ValueError("Cannot verify Git HEAD for legacy local metadata")
    code, tracked = _git_run(repo, "ls-files", "--", f":(icase,literal){relative}")
    if code or tracked:
        raise ValueError("Cannot verify legacy local metadata is untracked in the Git index")
    if head:
        policy_code, _ = _git_run(repo, "cat-file", "-e", f"HEAD:{relative}/policy.json")
        code, tracked = _git_run(repo, "ls-files", f"--with-tree={head}", "--", f":(icase,literal){relative}")
        if policy_code == 0 or code or tracked:
            raise ValueError("Cannot verify legacy local metadata is untracked in Git HEAD")
    resolved = policy.resolve_effective_policy(repo)
    if not resolved["healthy"] or resolved["escalation_attempts"]:
        raise ValueError("Cannot verify provenance of legacy local authorization")


def _migrate_v1(repo: Path, source: Path, legacy: bool, add) -> None:
    if not legacy:
        return
    for path in _files(source):
        relative = path.relative_to(source).as_posix()
        if relative in {"install.yaml", "local/install.json"}:
            continue
        label = f"{CURRENT}/{relative}"
        add(label, installer._safe(repo, label), path.read_bytes(), create_only=True)
    config = installer._read(installer._safe(repo, "verilantern.toml"))
    if config is not None:
        config_doc = tomllib.loads(config.decode("utf-8-sig"))
        if _public_install(config_doc)[1]:
            raise ValueError("Legacy TOML contains machine-local settings. Move them to local configuration before migrating.")
        add("elantio.toml", installer._safe(repo, "elantio.toml"), config, create_only=True)


MIGRATIONS = {1: _migrate_v1}


def _plan(repo: Path, fingerprint: str, *, version: str | None, commit: str | None):
    current_root = installer._safe(repo, CURRENT)
    legacy_root = installer._safe(repo, LEGACY)
    current_pin = installer._doc(installer._safe(repo, PIN))
    legacy = current_pin is None and legacy_root.is_dir()
    source = legacy_root if legacy else current_root
    if not source.is_dir():
        raise ValueError("No managed project installation found")
    prior_pin = installer._doc(installer._safe(source, "install.yaml")) or {}
    schema = prior_pin.get("schema_version", 1)
    if type(schema) is not int or not 1 <= schema <= SCHEMA_VERSION:
        raise ValueError(f"Unsupported installation schema: {schema!r}")
    if legacy and (schema != 1 or current_root.exists()):
        raise ValueError("Conflicting legacy and current metadata directories")
    if legacy or current_pin is None:
        managed = installer._doc(installer._safe(source, "managed.yaml"))
        if managed is None or not isinstance(managed.get("projects", {}), dict):
            raise ValueError("Invalid managed project manifest")
        for project_id, relative in managed.get("projects", {}).items():
            storage._id(project_id)
            if not isinstance(relative, str) or not relative:
                raise ValueError(f"Invalid managed project path: {project_id}")
            project = installer._safe(installer._safe(source, "managed"), relative)
            if project.name != "project.yaml" or (installer._doc(project) or {}).get("id") != project_id:
                raise ValueError(f"Invalid managed project reference: {project_id}")
    if legacy:
        _validate_legacy_local(repo)
    local = installer._doc(installer._safe(source, "local/install.json")) or {}
    legacy_tools = {field: local.get(field) for field in
                    ("vl_source_root", "elantio_cli_executable", "python_executable")}
    workspace, binding = _workspace(repo, fingerprint, local)
    _check_leases(repo, workspace)
    selected = _select(version, commit, prior_pin)
    kernel_fields = {field: selected[field] for field in launcher.FIELDS}
    writes = {}

    def add(label, path, data, *, create_only=False):
        old = installer._read(path)
        if create_only and old is not None and old != data:
            raise ValueError(f"Migration destination conflicts with an existing file: {path}")
        if data != old:
            writes[label] = (path, old, data)

    for step in range(schema, SCHEMA_VERSION):
        MIGRATIONS[step](repo, source, legacy, add)

    if schema != SCHEMA_VERSION or not launcher.pin_matches(prior_pin, selected):
        installer._validate_local_index(repo)
        public, protected = _public_install(prior_pin)
        if protected:
            snapshots = local.setdefault("migration_private_install_history", [])
            snapshots.append(prior_pin)
        local.update(schema_version=SCHEMA_VERSION, repo_root=str(repo), repo_fingerprint=fingerprint,
                     vl_commit=selected["commit_sha"])
        home = launcher.launcher_home()
        pool = launcher._verify(home, selected)
        local.update(vl_source_root=str(pool), skills_root=str(pool / "skills"),
                     **installer._global_cli_record())
        if workspace is not None:
            local["workspace_path"] = str(workspace)
            new_binding = dict(binding or {})
            # 外部绑定沿用原有绑定文档协议，安装架构版本另存。
            new_binding.update(schema_version=1, repo_root=str(repo), repo_fingerprint=fingerprint,
                               install_schema_version=SCHEMA_VERSION)
            add("@workspace", installer._safe(workspace, "repo-binding.json"),
                installer._encode(Path("repo-binding.json"), new_binding))
        install_local = f"{CURRENT}/local/install.json"
        add(install_local, installer._safe(repo, install_local), installer._encode(Path(install_local), local))
        profile = public.get("profile", "general")
        if not isinstance(profile, str) or profile not in installer.PROFILES:
            raise ValueError("Invalid installation profile")
        for name, lines in (
            ("AGENTS.md", installer._agent_lines(selected["commit_sha"], profile)),
            (".gitignore", (*installer.IGNORES, ".verilantern/local/")),
        ):
            path = installer._safe(repo, name)
            raw = installer._read(path) or b""
            if name == ".gitignore":
                raw = re.sub(rb"(?m)^([^\r\n]*VERILANTERN:)IGNORE(:[^\r\n]*)",
                             rb"\g<1>BOOTSTRAP\g<2>", raw)
                raw = raw.replace(b"# >>> VERILANTERN:IGNORE >>>",
                                  b"# >>> VERILANTERN:BOOTSTRAP:START >>>")
                raw = raw.replace(b"# <<< VERILANTERN:IGNORE <<<",
                                  b"# <<< VERILANTERN:BOOTSTRAP:END <<<")
                markers = (installer.MARKERS[name], installer.LEGACY_MARKERS[name],
                           installer.LEGACY_BEGIN_MARKERS[name])
                old_lines = raw.decode("utf-8-sig").splitlines()
                for start, end in markers:
                    if start in old_lines and end in old_lines:
                        rules = old_lines[old_lines.index(start) + 1:old_lines.index(end)]
                        lines = tuple(dict.fromkeys((*rules, *lines)))
                        break
            add(name, path, installer._block(name, raw, lines))
        public.update(schema_version=SCHEMA_VERSION, **kernel_fields)
        add(PIN, installer._safe(repo, PIN), installer._encode(Path(PIN), public))

    diagnostics = []
    for field, value in legacy_tools.items():
        if value and not Path(value).exists():
            diagnostics.append(f"Legacy {field} is unavailable on this host")
    return writes, legacy, workspace, kernel_fields, diagnostics


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _journal_paths(repo: Path, doc: dict, workspace: Path | None):
    for label, entry in doc["files"].items():
        if label == "@workspace" and workspace is not None:
            path = installer._safe(workspace, "repo-binding.json")
        elif label in ROOT_FILES or (label.startswith(f"{CURRENT}/") and not label.startswith(BACKUPS)):
            path = installer._safe(repo, label)
        else:
            raise ValueError("Unsafe migration journal path")
        old = None if entry["before"] is None else base64.b64decode(entry["before"], validate=True)
        if _digest(old) != entry["before_sha256"]:
            raise ValueError(f"Corrupt migration backup: {label}")
        yield label, path, old, entry["after_sha256"]


def _restore(repo: Path, journal: Path, doc: dict, workspace: Path | None, *, dry_run=False):
    planned = list(_journal_paths(repo, doc, workspace))
    if _digest(installer._read(installer._safe(repo, f"{LEGACY}/install.yaml"))) != doc["legacy_pin_sha256"]:
        raise ValueError("Legacy kernel pin changed after migration")
    preserved = []
    for label, path, old, after in reversed(planned):
        current = _digest(installer._read(path))
        if current == _digest(old):
            continue
        if current != after:
            if label == PIN:
                raise ValueError("The kernel pin changed after migration. Roll back the latest upgrade first.")
            preserved.append(label)
        elif not dry_run:
            if old is None:
                path.unlink()
            else:
                _write_bytes_atomic(path, old)
    if not dry_run:
        local = installer._safe(repo, f"{CURRENT}/local")
        if doc["legacy"] and local.is_dir() and any(
            path.is_file() or path.is_symlink() for path in local.rglob("*")
            if path.relative_to(local).parts[0] != "migration-backups"
        ):
            probe = f"{CURRENT}/local/"
            if _git_run(repo, "check-ignore", "--quiet", "--no-index", "--", probe)[0] != 0:
                ignore = installer._safe(repo, ".gitignore")
                raw = installer._read(ignore) or b""
                newline = b"\r\n" if b"\r\n" in raw else b"\n"
                separator = newline if raw and not raw.endswith((b"\r", b"\n")) else b""
                _write_bytes_atomic(ignore, raw + separator + b"/.elantio/local/" + newline)
        doc["state"] = "rolled_back"
        launcher._json_write(journal, doc)
    return preserved


def _cleanup(repo: Path, journal: Path, git_dir: Path, doc: dict):
    archive = installer._safe(git_dir, "elantio-migration-backups")
    archive.mkdir(exist_ok=True)
    journal.parent.rename(installer._safe(archive, journal.parent.name))
    for relative in sorted(doc["created_directories"], key=lambda path: path.count("/"), reverse=True):
        if relative != CURRENT and not relative.startswith(f"{CURRENT}/"):
            raise ValueError("Unsafe migration directory in backup")
        directory = installer._safe(repo, relative)
        try:
            directory.rmdir()
        except OSError:
            pass


def _journals(repo: Path):
    root = installer._safe(repo, BACKUPS)
    if not root.exists():
        return []
    result = []
    for directory in sorted(root.iterdir(), reverse=True):
        if not ID.fullmatch(directory.name):
            continue
        path = installer._safe(root, f"{directory.name}/journal.json")
        doc = installer._doc(path)
        if doc is not None:
            result.append((path, doc))
    return result


def upgrade(repo: Path, *, version=None, commit=None, dry_run=False, confirm=False, fault_hook=None) -> dict:
    repo, fingerprint, git_dir = _root(repo)
    if not dry_run and not confirm:
        raise ValueError("Project upgrades require --confirm")
    lock = nullcontext() if dry_run else installer._lock(installer._safe(git_dir, "verilantern-bootstrap.lock"))
    with lock:
        if any(doc["state"] != "complete" for _, doc in _journals(repo)):
            raise ValueError("Interrupted migration found. Run elantio rollback --confirm to recover it.")
        writes, legacy, workspace, kernel, diagnostics = _plan(repo, fingerprint, version=version, commit=commit)
        result = {"status": "planned" if dry_run else "upgraded", "schema_version": SCHEMA_VERSION,
                  "kernel": kernel, "operations": list(writes), "diagnostics": diagnostics}
        if not writes:
            return {**result, "status": "unchanged"}
        if dry_run:
            return result

        migration_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex[:12]
        journal = installer._safe(repo, f"{BACKUPS}/{migration_id}/journal.json")
        dirs = {parent.relative_to(repo).as_posix()
                for path in (*(entry[0] for entry in writes.values()), journal)
                if path.is_relative_to(repo) for parent in path.parents
                if parent != journal.parent and parent.is_relative_to(repo) and not parent.exists()}
        doc = {"state": "pending", "fingerprint": fingerprint, "legacy": legacy,
               "created_directories": sorted(dirs), "workspace": str(workspace) if workspace else None,
               "legacy_pin_sha256": _digest(installer._read(installer._safe(repo, f"{LEGACY}/install.yaml"))),
               "files": {label: {
                   "before": base64.b64encode(old).decode() if old is not None else None,
                   "before_sha256": _digest(old), "after_sha256": _digest(new),
               } for label, (_, old, new) in writes.items()}}
        journal.parent.mkdir(parents=True)
        launcher._json_write(journal, doc)
        try:
            transaction = installer._Transaction(fault_hook)
            order = sorted(writes, key=lambda label: (label != ".gitignore", label == PIN))
            for label in order:
                transaction.write(*writes[label])
            for path, _, new in writes.values():
                if installer._read(path) != new:
                    raise ValueError(f"Post-upgrade integrity check failed: {path}")
            installer._validate_ignore_coverage(repo)
            launcher.resolve_project_kernel(repo)
            doc["state"] = "complete"
            launcher._json_write(journal, doc)
        except BaseException:
            _restore(repo, journal, doc, workspace)
            _cleanup(repo, journal, git_dir, doc)
            raise
        return {**result, "migration_id": migration_id}


def rollback(repo: Path, *, migration_id=None, dry_run=False, confirm=False) -> dict:
    repo, fingerprint, git_dir = _root(repo)
    if not dry_run and not confirm:
        raise ValueError("Project rollback requires --confirm")
    if migration_id is not None and not ID.fullmatch(migration_id):
        raise ValueError("Invalid migration ID")
    lock = nullcontext() if dry_run else installer._lock(installer._safe(git_dir, "verilantern-bootstrap.lock"))
    with lock:
        journals = _journals(repo)
        if not journals:
            raise ValueError("No project migration backup is available")
        journal, doc = journals[0]
        if migration_id is not None and migration_id != journal.parent.name:
            raise ValueError("Roll back the latest migration first")
        if doc["fingerprint"] != fingerprint:
            raise ValueError("Migration backup belongs to another host or Git worktree")
        local = installer._doc(installer._safe(repo, f"{CURRENT}/local/install.json"))
        if local is None and doc["legacy"]:
            local = installer._doc(installer._safe(repo, f"{LEGACY}/local/install.json"))
        local = local or {}
        if doc["workspace"]:
            local = {**local, "workspace_path": doc["workspace"]}
        workspace, _ = _workspace(repo, fingerprint, local)
        _check_leases(repo, workspace)
        preserved = _restore(repo, journal, doc, workspace, dry_run=dry_run)
        if not dry_run:
            _cleanup(repo, journal, git_dir, doc)
        return {"status": "planned" if dry_run else "rolled_back",
                "migration_id": journal.parent.name, "preserved_modified_files": preserved,
                "remaining_current_metadata": bool(not dry_run and doc["legacy"] and (repo / CURRENT).exists())}
