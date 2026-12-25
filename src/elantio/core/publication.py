"""发布经过检查的候选分支，并保存可重试的发布回执。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import paths as layout
from . import policy, storage
from .context_builder import _SECRET_PATTERNS, SENSITIVE_ENV_NAMES, redact_sensitive
from .lifecycle import (
    _detect_hidden_index_flags,
    _is_ephemeral_engine_path,
    _parse_porcelain_detailed,
    is_allowed_delivery_record_path,
)

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
# 复用凭据字段列表，同时支持 JSON 引号，并排除 lease_token 等非凭据字段。
_ASSIGNMENT_FIELDS = _SECRET_PATTERNS[-1].pattern.removeprefix("(?i)(").split(r"\s*", 1)[0]
_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w-])(?:" + _ASSIGNMENT_FIELDS + "|" + "|".join(map(re.escape, SENSITIVE_ENV_NAMES)) + ")"
    + r"""['"]?\s*(?::(?!:)|=(?!=))\s*(?:'([^']{6,})'|"([^"]{6,})"|([^\s'",;}{]{6,}))"""
)
_PLACEHOLDER = re.compile(
    r"(?i)(?:redacted|\[redacted\]|changeme|placeholder|your[-_][a-z_-]+|\$\S+|<[^>]+>|"
    r"none|nullptr|undefined|false|\*+)"
)
_CODE_EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".c", ".cpp", ".h", ".java"}


class _GitFailure(Exception):
    """表示 Git 检查未能完成。"""


def _env() -> dict[str, str]:
    env = {key: val for key, val in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
    return env


def _command(repo: Path, *args: str) -> list[str]:
    return ["git", "--no-replace-objects", "-C", str(repo), *args]


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(_command(repo, *args), capture_output=True, env=_env(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise _GitFailure from None


def _output(repo: Path, *args: str) -> str:
    result = _git(repo, *args)
    if result.returncode:
        raise _GitFailure
    return result.stdout.decode("utf-8", errors="replace")


def _commit(repo: Path, ref: str) -> str | None:
    result = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    sha = result.stdout.decode("ascii", errors="replace").strip()
    return sha if result.returncode == 0 and _SHA.fullmatch(sha) else None


def _current_branch(repo: Path) -> str | None:
    result = _git(repo, "symbolic-ref", "--quiet", "HEAD")
    ref = result.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
    return ref.removeprefix("refs/heads/") if result.returncode == 0 and ref.startswith("refs/heads/") else None


def _engine_local(path: str) -> bool:
    parts = path.casefold().split("/")
    return len(parts) > 1 and parts[0] in {layout.METADATA_DIR, layout.LEGACY_METADATA_DIR} and parts[1] == "local"


def _redact(text: str) -> str:
    return _PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", redact_sensitive(text))


def _secret_line(line: str, *, source_code: bool, env_secrets: tuple[str, ...]) -> bool:
    if any(secret in line for secret in env_secrets):
        return True
    if _PRIVATE_KEY.search(line) or any(pattern.search(line) for pattern in _SECRET_PATTERNS[1:-1]):
        return True
    for match in _ASSIGNMENT.finditer(line):
        value = next(value for value in match.groups() if value is not None)
        if _PLACEHOLDER.fullmatch(value):
            continue
        # 源码中的未加引号值通常是变量或表达式。配置文件中的同类值按字面量检查。
        if source_code and match.group(3) is not None:
            continue
        return True
    return False


def _scan(repo: Path, head: str, base: str | None, limit: int | None) -> dict:
    revision = f"{base}..{head}" if base else head
    result = {
        "local_sha": head, "base_sha": base, "commit_range": revision,
        "changed_files_count": 0, "sensitive_findings": [],
    }
    if _output(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        return dict(result, status="blocked", reason="shallow_publication_history")
    # 比较每个提交与第一父提交，覆盖合并结果和随后删除的文件。
    paths: set[str] = set()
    blobs: set[tuple[str, str]] = set()
    local_state = False
    secret_paths: set[str] = set()
    env_secrets = tuple(value for name in SENSITIVE_ENV_NAMES if len(value := os.getenv(name, "")) >= 6)
    for entry in _output(repo, "rev-list", "--parents", revision).splitlines():
        commit, *parents = entry.split()
        trees = (parents[0], commit) if parents else (commit,)
        raw = _output(repo, "diff-tree", "--root", "-r", "--no-renames", "--no-commit-id", "-z", *trees)
        fields = raw.split("\0")
        if fields[-1] or (len(fields) - 1) % 2:
            raise _GitFailure
        for header, path in zip(fields[:-1:2], fields[1::2]):
            _, new_mode, old_sha, new_sha, change = header.split()
            paths.add(path)
            if change != "D":
                local_state |= _engine_local(path)
                if new_mode != "160000" and new_sha != old_sha:
                    blobs.add((new_sha, path))
                if _secret_line(path, source_code=False, env_secrets=env_secrets):
                    secret_paths.add(path)
    result["changed_files_count"] = len(paths)
    if local_state:
        return dict(result, status="blocked", reason="engine_local_state_detected")
    if limit is not None and len(paths) > limit:
        return dict(result, status="blocked", reason="publish_scope_limit_exceeded")

    findings: set[tuple[str, int]] = set()
    if secret_paths:
        findings.add(("[REDACTED]", 0))
    for blob, path in sorted(blobs):
        source_code = Path(path).suffix.lower() in _CODE_EXTENSIONS
        data = _git(repo, "cat-file", "blob", blob)
        if data.returncode:
            raise _GitFailure
        encoding = "utf-16" if data.stdout.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        for number, line in enumerate(data.stdout.decode(encoding, errors="replace").splitlines(), 1):
            if _secret_line(line, source_code=source_code, env_secrets=env_secrets):
                # 文件名也可能含凭据，且回执永远不包含原文片段。
                safe_name = "[REDACTED]" if path in secret_paths else _redact(path)
                findings.add((safe_name, number))
    if findings:
        return dict(result, status="blocked", reason="sensitive_content_detected",
                    sensitive_findings=[{"path": path, "line": line} for path, line in sorted(findings)])
    return dict(result, status="ok", reason=None)


def scan_working_artifacts(repo, paths: list[Path | str] | tuple[Path | str, ...] | None = None) -> dict:
    """预检工作树中未提交的证据/JUnit 等产物文件，复用同一敏感信息规则且不放宽真实密钥拦截（不可读时 fail-closed）。"""
    repo_path = Path(repo).expanduser().resolve(strict=True)
    env_secrets = tuple(value for name in SENSITIVE_ENV_NAMES if len(value := os.getenv(name, "")) >= 6)
    targets: list[Path] = []
    unreadable: list[str] = []
    if paths is not None:
        for item in paths:
            p = Path(item)
            resolved = (repo_path / p).resolve() if not p.is_absolute() else p.resolve()
            if not resolved.is_file():
                raw_item = str(item)
                if _secret_line(raw_item, source_code=False, env_secrets=env_secrets):
                    unreadable.append("[REDACTED]")
                else:
                    unreadable.append(_redact(raw_item))
            else:
                targets.append(resolved)
    else:
        status_ok, changed, _ = _parse_porcelain_detailed(repo_path)
        if not status_ok:
            return {"status": "blocked", "reason": "git_status_failed", "scanned_files": 0, "sensitive_findings": []}
        for rel in changed:
            norm = rel.replace("\\", "/")
            lower = norm.lower()
            if (
                lower.startswith("evidence/")
                or "/evidence/" in lower
                or lower.endswith((".xml", ".json", ".log", ".txt"))
            ):
                candidate = repo_path / norm
                if candidate.is_file():
                    targets.append(candidate)

    findings: set[tuple[str, int]] = set()
    scanned_count = 0
    for target in sorted(set(targets)):
        try:
            rel = target.relative_to(repo_path).as_posix()
        except ValueError:
            rel = target.name
        if _secret_line(rel, source_code=False, env_secrets=env_secrets):
            findings.add(("[REDACTED]", 0))
            safe_name = "[REDACTED]"
        else:
            safe_name = _redact(rel)
        source_code = target.suffix.lower() in _CODE_EXTENSIONS
        try:
            raw = target.read_bytes()
        except OSError:
            unreadable.append(safe_name)
            continue
        scanned_count += 1
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        for number, line in enumerate(raw.decode(encoding, errors="replace").splitlines(), 1):
            if _secret_line(line, source_code=source_code, env_secrets=env_secrets):
                findings.add((safe_name, number))

    if unreadable:
        return {
            "status": "blocked",
            "reason": "artifact_read_failed",
            "scanned_files": scanned_count,
            "unreadable_files": sorted(set(unreadable)),
            "sensitive_findings": [{"path": path, "line": line} for path, line in sorted(findings)],
        }
    if findings:
        return {
            "status": "blocked",
            "reason": "sensitive_content_detected",
            "scanned_files": scanned_count,
            "sensitive_findings": [{"path": path, "line": line} for path, line in sorted(findings)],
        }
    return {
        "status": "ok",
        "reason": None,
        "scanned_files": scanned_count,
        "sensitive_findings": [],
    }


def scan_publication_range(repo, *, branch=None, base_sha=None) -> dict:
    """检查分支的待发布历史，不修改仓库或访问远端。"""
    repo = Path(repo).resolve()
    try:
        branch = branch if branch is not None else _current_branch(repo)
        ref = f"refs/heads/{branch.removeprefix('refs/heads/')}" if branch else None
        head = _commit(repo, ref) if ref else None
        if head is None:
            return {"status": "blocked", "reason": "local_branch_not_found"}
        base = _commit(repo, base_sha) if base_sha is not None else None
        if base_sha is not None and base is None:
            return {"status": "blocked", "reason": "base_commit_not_found"}
        limit = policy.resolve_effective_policy(repo)["defaults"]["max_publish_files"]
        return _scan(repo, head, base, limit)
    except _GitFailure:
        return {"status": "blocked", "reason": "publication_scan_failed"}


def _journal_path(repo: Path, project_id: str | None) -> Path:
    name = storage._id(project_id) if project_id is not None else "_repo"
    return storage.safe_path(repo, f".elantio/local/publications/{name}.json")


def _read_journal(repo: Path, journal: Path) -> dict:
    policy._check_untracked(repo, journal.relative_to(repo).as_posix())
    return storage.read_doc(journal) if journal.is_file() else {}


def _evidence_path(repo: Path, project_id: str, task_id: str | None) -> Path:
    project = storage.managed_project_dir(repo, project_id)
    if task_id is not None:
        project = storage.safe_path(project, f"tasks/{storage._id(task_id)}")
        if not (project / "task.yaml").is_file():
            raise ValueError("发布回执要求已有托管任务")
    return storage.safe_path(project, "evidence/publication.json")


def load_publication_receipt(repo, *, project_id=None, task_id=None) -> dict | None:
    """读取指定范围的证据回执，缺失时读取本地发布日志。"""
    repo = Path(repo).resolve()
    journal = _journal_path(repo, project_id)
    if task_id is not None:
        storage._id(task_id)
        if project_id is None:
            raise ValueError("任务回执需要项目 ID")
    if project_id is not None:
        try:
            evidence = _evidence_path(repo, project_id, task_id)
        except ValueError:
            evidence = None
        if evidence is not None and evidence.is_file():
            return storage.read_doc(evidence)
    local = _read_journal(repo, journal)
    local.pop("remote_url", None)
    if isinstance(local.get("attempts"), list):
        for attempt in local["attempts"]:
            if isinstance(attempt, dict):
                attempt.pop("remote_url", None)
    return local or None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save_attempt(journal: Path, previous: dict, result: dict) -> None:
    attempts = [*previous.get("attempts", []), result.copy()]
    storage.write_doc(journal, dict(result, schema_version=1, attempts=attempts))


def _remote_sha(repo: Path, remote: str, ref: str) -> str | None:
    result = _git(repo, "ls-remote", "--heads", "--", remote, ref)
    if result.returncode:
        raise _GitFailure
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    if not lines:
        return None
    fields = lines[0].split("\t")
    if len(lines) != 1 or len(fields) != 2 or fields[1] != ref or not _SHA.fullmatch(fields[0]):
        raise _GitFailure
    return fields[0]


def _remote_base(repo: Path, remote: str, head: str) -> str | None:
    advertised = set()
    for line in _output(repo, "ls-remote", "--heads", "--", remote).splitlines():
        sha, separator, ref = line.partition("\t")
        if not separator or not ref.startswith("refs/heads/") or not _SHA.fullmatch(sha):
            raise _GitFailure
        advertised.add(sha)
    if not advertised:
        return None
    # 按拓扑顺序找出本地祖先中最近的已公布提交。
    return next((sha for sha in _output(repo, "rev-list", "--topo-order", head).splitlines()
                 if sha in advertised), None)


def _remote_urls(repo: Path, remote: str) -> tuple[bytes, list[bytes]] | None:
    if not remote or remote.startswith("-") or any(char in remote for char in "\r\n\0"):
        return None
    fetch = _git(repo, "remote", "get-url", "--", remote)
    if fetch.returncode:
        return None
    push = _git(repo, "remote", "get-url", "--push", "--all", "--", remote)
    if push.returncode:
        raise _GitFailure
    return fetch.stdout.rstrip(b"\r\n"), push.stdout.splitlines()


def _check_clean(repo: Path, allow_dirty_delivery: bool) -> bool:
    status_ok, paths, untracked = _parse_porcelain_detailed(repo)
    flags_ok, flagged = _detect_hidden_index_flags(repo)
    return status_ok and flags_ok and not flagged and all(
        (path in untracked and _is_ephemeral_engine_path(path))
        or (allow_dirty_delivery and is_allowed_delivery_record_path(path))
        for path in paths
    )


@contextmanager
def _lock_candidate(repo: Path, ref: str, head: str):
    """在普通推送期间锁定已扫描的分支引用，避免推送并发写入的新提交。"""
    try:
        proc = subprocess.Popen(
            _command(repo, "-c", "core.filesRefLockTimeout=1000", "update-ref", "--stdin"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_env(),
        )
    except OSError:
        raise _GitFailure from None
    with proc:
        try:
            proc.stdin.write(f"start\nverify {ref} {head}\nprepare\n".encode("utf-8"))
            proc.stdin.flush()
            prepared = proc.stdout.readline().rstrip() == b"start: ok"
            prepared = prepared and proc.stdout.readline().rstrip() == b"prepare: ok"
            yield prepared
        except OSError:
            raise _GitFailure from None
        finally:
            # 关闭输入会撤销只读事务并释放引用锁。
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _publish(repo: Path, result: dict, *, authorized, expected_commit, force, allow_dirty_delivery,
             record_pending, retry_from) -> dict:
    branch, remote = result["branch"], result["remote"]
    explicit_remote = remote is not None

    def outcome(status, reason=None, *, retryable=False):
        return dict(result, status=status, last_status=status, reason=reason, retryable=retryable)

    if force or (branch and (branch.startswith("+") or branch.startswith("--force"))) or (
        remote and (remote.startswith("+") or remote.startswith("--force"))
    ):
        return outcome("blocked", "force_push_forbidden")
    try:
        current = _current_branch(repo)
        branch = branch.removeprefix("refs/heads/") if branch is not None else current
        result["branch"] = branch
        effective = policy.resolve_effective_policy(repo)
        trusted = effective["trusted_policy"]
        constraints = trusted["policy_constraints"]
        if branch in effective["protected_branches"]:
            return outcome("blocked", "protected_branch_publication_forbidden")
        prefixes = constraints.get("allowed_branch_prefixes", [])
        if branch and prefixes and not branch.startswith(tuple(prefixes)):
            return outcome("blocked", "branch_prefix_not_allowed")
        if (authorized is not False and not (authorized is True and explicit_remote and retry_from is None)
                and any(item.get("origin_changed") for item in trusted["violations"])):
            return outcome("blocked", "remote_destination_mismatch")
        allowed, reason = policy.is_action_authorized(repo, "branch_publication", explicit_override=authorized)
        if not allowed:
            return outcome("blocked", reason)
        if current is None:
            return outcome("blocked", "detached_head")
        ref = f"refs/heads/{branch}"
        if _git(repo, "check-ref-format", ref).returncode:
            return outcome("blocked", "invalid_branch")
        head = _commit(repo, ref)
        if head is None:
            return outcome("blocked", "local_branch_not_found")
        result["local_sha"] = head
        if branch != current or _commit(repo, "HEAD") != head:
            return outcome("blocked", "branch_not_checked_out")
        if expected_commit is not None and expected_commit != head:
            return outcome("blocked", "expected_commit_mismatch")
        defaults = effective["defaults"]
        # 禁止候选 policy.yaml 的 default_remote 重定向推送目的地；未显式指定时固定默认受信任 origin
        remote = remote if remote is not None else "origin"
        result["remote"] = remote
        if remote.startswith(("+", "--force")):
            return outcome("blocked", "force_push_forbidden")
        trusted_urls = constraints.get("trusted_remote_urls", {})
        trusted_url = trusted.get("origin_url") if remote == "origin" else trusted_urls.get(remote)
        session_destination = authorized is True and explicit_remote and retry_from is None
        if retry_from is None and not session_destination and remote != "origin" and trusted_url is None:
            return outcome("blocked", "untrusted_publication_remote")
        urls = _remote_urls(repo, remote)
        if urls is None:
            return outcome("blocked", "remote_not_found")
        if urls[1] != [urls[0]]:
            return outcome("blocked", "remote_push_destination_mismatch")
        live_url = urls[0].decode("utf-8")
        live_identity = policy._normalized_origin(repo, live_url)
        trusted_match = trusted_url is not None and live_identity == policy._normalized_origin(repo, trusted_url)
        if retry_from is not None:
            prior_url = retry_from.get("remote_url")
            if not isinstance(prior_url, str) or policy._normalized_origin(repo, prior_url) != live_identity:
                return outcome("blocked", "remote_destination_mismatch")
        if authorized is not True and not trusted_match:
            return outcome("blocked", "remote_destination_mismatch")
        if retry_from is None and not session_destination and trusted_url is not None and not trusted_match:
            return outcome("blocked", "remote_destination_mismatch")
        result["remote_url"] = live_url
        result["remote_url_sha256"] = hashlib.sha256(live_identity.encode("utf-8")).hexdigest()
    except (_GitFailure, UnicodeError):
        return outcome("blocked", "git_preflight_failed")

    try:
        remote_sha = _remote_sha(repo, remote, ref)
        base = remote_sha if remote_sha is not None else _remote_base(repo, remote, head)
    except _GitFailure:
        return outcome("network_failed", "remote_probe_failed", retryable=True)
    result["remote_sha"] = remote_sha
    if remote_sha == head:
        try:
            if _remote_urls(repo, remote) != urls:
                return outcome("blocked", "remote_destination_mismatch")
        except _GitFailure:
            return outcome("blocked", "git_preflight_failed")
        result.update(publication_verified=True, published_at=_now(), commit_range=f"{head}..{head}")
        return outcome("already_published")

    try:
        if not _check_clean(repo, allow_dirty_delivery):
            return outcome("blocked", "dirty_worktree")
        if remote_sha is not None:
            ancestor = _git(repo, "merge-base", "--is-ancestor", remote_sha, head)
            if ancestor.returncode:
                return outcome("conflict", "remote_branch_diverged", retryable=True)
        scan = _scan(repo, head, base, defaults["max_publish_files"])
        result.update({key: scan[key] for key in ("commit_range", "changed_files_count", "sensitive_findings")})
        if scan["status"] != "ok":
            return outcome("blocked", scan["reason"])
    except _GitFailure:
        return outcome("blocked", "publication_scan_failed")

    if result["dry_run"]:
        return outcome("dry_run")

    try:
        with _lock_candidate(repo, ref, head) as locked:
            if not locked or _current_branch(repo) != branch or _commit(repo, "HEAD") != head:
                return outcome("blocked", "local_branch_changed")
            if not _check_clean(repo, allow_dirty_delivery):
                return outcome("blocked", "dirty_worktree")
            record_pending(outcome("push_pending", "publication_attempt_interrupted", retryable=True))
            if _remote_urls(repo, remote) != urls:
                return outcome("blocked", "remote_push_destination_mismatch")
            push = _git(repo, "-c", "push.followTags=false", "-c", "push.recurseSubmodules=no",
                        "push", "--porcelain", "--", remote, f"{ref}:{ref}", timeout=60)
    except _GitFailure:
        return outcome("network_failed", "push_failed", retryable=True)
    if push.returncode:
        rejections = (b"[rejected]", b"[remote rejected]")
        if any(line.startswith(b"!\t") and line.rsplit(b"\t", 1)[-1].startswith(rejections)
               for line in push.stdout.splitlines()):
            return outcome("conflict", "remote_push_rejected", retryable=True)
        return outcome("network_failed", "push_failed", retryable=True)

    result["pushed"] = True
    try:
        if _remote_urls(repo, remote) != urls:
            result["remote_sha"] = None
            return outcome("verification_failed", "remote_destination_mismatch", retryable=True)
        verified_sha = _remote_sha(repo, remote, ref)
        if _remote_urls(repo, remote) != urls:
            result["remote_sha"] = None
            return outcome("verification_failed", "remote_destination_mismatch", retryable=True)
    except _GitFailure:
        result["remote_sha"] = None
        return outcome("verification_failed", "post_push_probe_failed", retryable=True)
    result["remote_sha"] = verified_sha
    if verified_sha != head:
        return outcome("verification_failed", "remote_commit_mismatch", retryable=True)
    result.update(publication_verified=True, published_at=_now())
    return outcome("published")


def _attempt(repo: Path, journal: Path, previous: dict, *, project_id, task_id, branch, remote,
             expected_commit, frozen_source_commit, authorized, dry_run, write_evidence,
             idempotency_key, actor, force, allow_dirty_delivery, retry_from=None) -> dict:
    evidence = _evidence_path(repo, project_id, task_id) if write_evidence and project_id and not dry_run else None
    result = {
        "project_id": project_id, "task_id": task_id, "branch": branch, "remote": remote, "remote_url": None,
        "frozen_source_commit": frozen_source_commit, "local_sha": None, "remote_sha": None,
        "actor": actor, "attempted_at": _now(), "dry_run": dry_run, "pushed": False,
        "publication_verified": False, "published_at": None, "retryable": False,
        "commit_range": None, "changed_files_count": 0, "sensitive_findings": [],
        "attempt_count": previous.get("attempt_count", 0) + (not dry_run),
        "write_evidence": write_evidence, "allow_dirty_delivery": allow_dirty_delivery,
    }
    def receipt(attempt: dict) -> dict:
        # 散列键绑定发布目标和提交；同一目标的重试使用相同键。
        identity = [project_id, task_id, attempt["branch"], attempt["remote"], attempt["local_sha"]]
        attempt["idempotency_key"] = idempotency_key or hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        for key in ("branch", "remote", "actor", "idempotency_key", "frozen_source_commit"):
            if isinstance(attempt[key], str):
                attempt[key] = _redact(attempt[key])
        return attempt

    def record_pending(attempt: dict) -> None:
        # 先保存可重试的尝试，进程在推送期间退出时仍能按原提交核实远端。
        _save_attempt(journal, previous, receipt(attempt))

    result = receipt(_publish(repo, result, authorized=authorized, expected_commit=expected_commit,
                              force=force, allow_dirty_delivery=allow_dirty_delivery,
                              record_pending=record_pending, retry_from=retry_from))
    if not dry_run:
        _save_attempt(journal, previous, result)
    # URL 可能带有凭据，只保存在本地发布日志中。
    result.pop("remote_url")
    if evidence is not None and result["publication_verified"]:
        evidence.parent.mkdir(exist_ok=True)
        storage.write_doc(evidence, dict(result, schema_version=1))
    return result


def publish_candidate_branch(
    repo, *, project_id=None, task_id=None, branch=None, remote=None, expected_commit=None,
    frozen_source_commit=None, authorized=None, dry_run=False, write_evidence=False,
    idempotency_key=None, actor="engine", force=False, allow_dirty_delivery=False,
) -> dict:
    """验证并发布当前候选分支，记录远端实际确认的提交。"""
    repo = Path(repo).resolve()
    journal = _journal_path(repo, project_id)
    if task_id is not None:
        storage._id(task_id)
        if project_id is None:
            raise ValueError("任务发布需要项目 ID")
    fields = dict(project_id=project_id, task_id=task_id, branch=branch, remote=remote,
                  expected_commit=expected_commit, frozen_source_commit=frozen_source_commit,
                  authorized=authorized, dry_run=dry_run, write_evidence=write_evidence,
                  idempotency_key=idempotency_key, actor=actor, force=force,
                  allow_dirty_delivery=allow_dirty_delivery)
    if dry_run:
        previous = _read_journal(repo, journal)
        return _attempt(repo, journal, previous, **fields)
    journal.parent.mkdir(parents=True, exist_ok=True)
    with storage.file_lock_retry(journal.with_suffix(".lock"), timeout=180):
        previous = _read_journal(repo, journal)
        return _attempt(repo, journal, previous, **fields)


def retry_publication(repo, *, project_id=None, authorized=None, actor="engine") -> dict:
    """使用原尝试的目标和完整提交重试，并重新核对当前授权。"""
    repo = Path(repo).resolve()
    journal = _journal_path(repo, project_id)
    if not journal.is_file():
        return {"status": "blocked", "reason": "no_retryable_publication", "retryable": False}
    with storage.file_lock_retry(journal.with_suffix(".lock"), timeout=180):
        previous = _read_journal(repo, journal)
        if (not previous.get("retryable") or not _SHA.fullmatch(previous.get("local_sha") or "")
                or not isinstance(previous.get("remote"), str)):
            return {"status": "blocked", "reason": "no_retryable_publication", "retryable": False}
        return _attempt(
            repo, journal, previous, project_id=project_id, task_id=previous["task_id"],
            branch=previous["branch"], remote=previous["remote"], expected_commit=previous["local_sha"],
            frozen_source_commit=previous["frozen_source_commit"], authorized=authorized,
            dry_run=False, write_evidence=previous["write_evidence"], idempotency_key=previous["idempotency_key"],
            actor=actor, force=False, allow_dirty_delivery=previous["allow_dirty_delivery"],
            retry_from=previous,
        )


def format_publication_text(result: dict) -> str:
    """返回简洁且脱敏的发布结果。"""
    fields = ("status", "reason", "branch", "remote", "local_sha", "remote_sha",
              "retryable", "publication_verified", "attempt_count")
    lines = [f"{key}={result[key]}" for key in fields if result.get(key) is not None]
    lines.extend(f"{finding['path']}:{finding['line']}" for finding in result.get("sensitive_findings", []))
    return _redact("\n".join(lines))

