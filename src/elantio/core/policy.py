"""读取候选配置并管理按 Git 仓库隔离的本地授权。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import paths as layout
from .storage import _id, file_lock_retry, read_doc, safe_path, write_doc

CANDIDATE_POLICY_REL = ".elantio/policy.yaml"
TRUSTED_POLICY_REL = ".elantio/local/policy.json"
POLICY_ACTIONS = (
    "execution", "branch_publication", "issue_delivery", "main_integration", "branch_delete", "force_push",
)
FORBIDDEN_ACTIONS = frozenset({"force_push"})
BUILTIN_PROTECTED_BRANCHES = frozenset({"main", "master"})
VERIFICATION_MODES = ("fast", "balanced", "strict")

# ?????????????????????????
def verification_requires_full(mode: str, *, require_full_regression: bool = False) -> bool:
    return mode == "strict" or require_full_regression


_LOCK_REL = ".elantio/local/policy.lock"
_DEFAULTS = {
    "default_remote": "origin",
    "default_verification_tier": "l2",
    "default_verification_mode": "fast",
    "issue_title_prefix": "[VL][DELIVERY]",
    "require_clean_source_on_verify": True,
    "max_publish_files": None,
}
_ESCALATION_KEYS = frozenset({
    "grants", "trusted_grants", "authorizations", "allow_execution", "allow_branch_publication",
    "allow_branch_push", "allow_issue_delivery", "allow_issue_publish", "allow_main_integration",
    "allow_branch_delete", "allow_force_push", "force_push", "auto_merge", "auto_merge_main",
    "skip_review", "bypass_gates",
})
_TRUST_ERRORS = frozenset({"repo_isolation_mismatch", "corrupted_trusted_policy"})


def _path_identity(path: Path) -> str:
    norm = Path(os.path.normcase(str(path.resolve(strict=True)))).as_posix()
    # 统一 Windows 盘符路径与 WSL /mnt/<drive>/... 挂载路径，保证同一物理仓库在双环境下身份一致而不同克隆严格隔离。
    wsl_match = re.fullmatch(r"/mnt/([a-zA-Z])(?:/(.*))?", norm)
    if wsl_match:
        drive, rest = wsl_match.group(1).lower(), wsl_match.group(2) or ""
        return f"{drive}:/{rest}".lower()
    if re.match(r"^[a-zA-Z]:/", norm):
        return norm.lower()
    return norm


def _normalized_origin(repo: Path, url: str) -> str:
    # Git 的 URL 主机名不区分大小写，且剥离 userinfo 凭据段，避免凭据轮换改变同一目的地的身份摘要。
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", url):
        scheme, rest = url.split("://", 1)
        authority, slash, path = rest.partition("/")
        _, _, host = authority.rpartition("@")
        return f"{scheme.lower()}://{host.lower()}{slash}{path}"
    if not Path(url).drive and (match := re.fullmatch(r"([^/@]+@)?([^/:]+):(.+)", url)):
        _, host, path = match.groups()
        return f"{host.lower()}:{path}"
    return Path(os.path.normcase(str((repo / url).resolve()))).as_posix()


def repo_identity_fingerprint(repo: Path | str) -> dict:
    """将授权绑定到规范化的仓库根目录、Git common-dir 和 origin。"""
    from .lifecycle import _git_run

    root = Path(repo).expanduser().resolve(strict=True)
    code, top = _git_run(root, "rev-parse", "--show-toplevel")
    if code or Path(top).resolve() != root:
        raise ValueError(f"需要 Git 工作树根目录: {root}")
    code, common = _git_run(root, "rev-parse", "--git-common-dir")
    if code or not common:
        raise ValueError(f"无法读取 Git common-dir: {root}")
    code, remotes = _git_run(root, "remote")
    if code:
        raise ValueError(f"无法读取 Git 远端: {root}")
    origin = None
    if "origin" in remotes.splitlines():
        code, url = _git_run(root, "remote", "get-url", "origin")
        if code or not url:
            raise ValueError(f"无法读取 origin URL: {root}")
        origin = _normalized_origin(root, url)
    identity = {
        "git_common_dir": _path_identity(root / common),
        "origin_url": origin,
        "repo_root": _path_identity(root),
    }
    canonical = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return {**identity, "repo_fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def _violation(code: str, source: str, **details) -> dict:
    return {"code": code, "source": source, **details}


def _check_schema(doc: dict):
    if type(doc.get("schema_version")) is not int or doc["schema_version"] != 1:
        raise ValueError("策略 schema_version 必须为 1")


def _nonempty_string(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _string_list(value) -> bool:
    return isinstance(value, list) and all(_nonempty_string(item) for item in value)


def _branch_name(branch: str) -> str:
    return branch.removeprefix("refs/heads/")


def _candidate_escalations(value, parents: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, child in value.items():
            path = (*parents, key)
            if key in _ESCALATION_KEYS or (key in {"policy", "permissions"} and isinstance(child, dict)):
                yield _violation("candidate_privilege_escalation", CANDIDATE_POLICY_REL, key=key, path=".".join(path))
            yield from _candidate_escalations(child, path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _candidate_escalations(child, (*parents, str(index)))


def load_candidate_policy(repo: Path | str) -> dict:
    """只返回候选文件中通过校验的默认值，并记录越权字段。"""
    result = {"schema_version": 1, "present": False, "escalation_attempts": [], "violations": []}
    try:
        root = Path(repo).expanduser()
        path = safe_path(root, layout.read_relative(root, CANDIDATE_POLICY_REL))
        if not path.exists():
            return result
        result["present"] = True
        doc = read_doc(path)
        attempts = list(_candidate_escalations(doc))
        result["escalation_attempts"] = attempts
        result["violations"].extend(attempts)
        _check_schema(doc)
        validators = {
            "default_remote": lambda value: _nonempty_string(value) and not value.startswith("-")
            and not any(char.isspace() for char in value),
            "default_verification_tier": lambda value: value in ("l1", "l2", "l3"),
            "default_verification_mode": lambda value: value in VERIFICATION_MODES,
            "issue_title_prefix": lambda value: isinstance(value, str),
            "require_clean_source_on_verify": lambda value: type(value) is bool,
            "max_publish_files": lambda value: value is None or (type(value) is int and value > 0),
            "protected_branches": _string_list,
        }
        defaults = {key: doc[key] for key in validators if key in doc}
        for key, value in defaults.items():
            if not validators[key](value):
                raise ValueError(f"无效的候选策略字段: {key}")
        result.update(defaults)
    except (OSError, ValueError, RecursionError) as exc:
        result["violations"].append(_violation("corrupted_candidate_policy", CANDIDATE_POLICY_REL, message=str(exc)))
    return result


def _validate_action(action: str):
    if _id(action) not in POLICY_ACTIONS:
        raise ValueError(f"未知授权操作: {action}")


def _validate_grants(grants: dict):
    if not isinstance(grants, dict):
        raise ValueError("grants 必须为对象")
    for action, allowed in grants.items():
        _validate_action(action)
        if type(allowed) is not bool:
            raise ValueError(f"授权值必须为布尔值: {action}")
        if allowed and action in FORBIDDEN_ACTIONS:
            raise ValueError(f"action_permanently_forbidden:{action}")


def _validate_constraints(constraints: dict):
    if not isinstance(constraints, dict):
        raise ValueError("policy_constraints 必须为对象")
    for key in ("allowed_branch_prefixes", "protected_branches"):
        if key in constraints and not _string_list(constraints[key]):
            raise ValueError(f"无效的本地策略约束: {key}")
    destinations = constraints.get("trusted_remote_urls", {})
    if not isinstance(destinations, dict) or any(
        not _nonempty_string(name) or name.startswith("-") or any(char.isspace() for char in name)
        or not _nonempty_string(url) for name, url in destinations.items()
    ):
        raise ValueError("trusted_remote_urls 必须是远程名称到 URL 的映射")
    for key in ("allow_issue_comments_as_auth", "require_clean_source_on_verify"):
        if key in constraints and type(constraints[key]) is not bool:
            raise ValueError(f"本地策略约束必须为布尔值: {key}")
    if constraints.get("allow_issue_comments_as_auth") is True:
        raise ValueError("Issue 评论不得作为授权来源")


def _check_untracked(repo: Path, relative: str = TRUSTED_POLICY_REL):
    from .lifecycle import _git_run

    # 检查索引及 HEAD，覆盖强制添加和已暂存删除但仍留在工作树的文件。
    head_code, _ = _git_run(repo, "rev-parse", "--verify", "--quiet", "HEAD")
    if head_code not in (0, 1):
        raise ValueError("无法读取 Git HEAD")
    tree = ("--with-tree=HEAD",) if head_code == 0 else ()
    code, entries = _git_run(repo, "ls-files", *tree, "--", f":(icase,literal){relative}")
    if code or entries:
        raise ValueError("无法确认本地授权文件未被 Git 跟踪")


def _empty_trusted_policy() -> dict:
    return {
        "schema_version": 1,
        "grants": dict.fromkeys(POLICY_ACTIONS, False),
        "policy_constraints": {"allow_issue_comments_as_auth": False},
        "audit_history": [],
    }


def _load_trusted_policy(repo: Path, identity: dict, *, for_update: bool = False) -> dict:
    result = {**_empty_trusted_policy(), "present": False, "violations": []}
    try:
        relative = layout.read_relative(repo, TRUSTED_POLICY_REL)
        path = safe_path(repo, relative)
        result["present"] = path.exists()
        if result["present"] or for_update:
            _check_untracked(repo, relative)
        if not result["present"]:
            return result
        doc = read_doc(path)
        _check_schema(doc)
        for key in ("repo_fingerprint", "git_common_dir", "repo_root"):
            if not _nonempty_string(doc.get(key)):
                raise ValueError(f"缺少或无效的仓库身份字段: {key}")
        if "origin_url" not in doc or (doc["origin_url"] is not None and not _nonempty_string(doc["origin_url"])):
            raise ValueError("缺少或无效的 origin_url 字段")
        constraints = doc.get("policy_constraints", {})
        _validate_constraints(constraints)
        if any(doc[key] != value for key, value in identity.items()):
            origin_changed = doc["origin_url"] != identity["origin_url"] and all(
                doc[key] == identity[key] for key in ("repo_root", "git_common_dir")
            )
            result["violations"].append(_violation(
                "repo_isolation_mismatch", TRUSTED_POLICY_REL, origin_changed=origin_changed,
            ))
            if origin_changed:
                # 远程身份变化会使授权失效，原仓库的分支限制仍然有效。
                result["policy_constraints"].update({
                    key: constraints[key] for key in ("allowed_branch_prefixes", "protected_branches")
                    if key in constraints
                })
            return result
        _validate_grants(doc.get("grants"))
        history = doc.get("audit_history", [])
        if not isinstance(history, list) or any(not isinstance(entry, dict) for entry in history):
            raise ValueError("audit_history 必须为对象列表")
        result.update(identity)
        result["grants"].update(doc["grants"])
        result["policy_constraints"].update(constraints, allow_issue_comments_as_auth=False)
        result["audit_history"] = history
    except (OSError, ValueError, RecursionError) as exc:
        result["violations"].append(_violation("corrupted_trusted_policy", TRUSTED_POLICY_REL, message=str(exc)))
    return result


def _trusted_snapshot(repo: Path) -> tuple[dict, dict]:
    try:
        identity = repo_identity_fingerprint(repo)
    except (OSError, ValueError, RuntimeError) as exc:
        trusted = {**_empty_trusted_policy(), "present": False, "violations": [
            _violation("corrupted_trusted_policy", TRUSTED_POLICY_REL, message=str(exc)),
        ]}
        return {}, trusted
    return identity, _load_trusted_policy(repo, identity)


def load_trusted_policy(repo: Path | str) -> dict:
    """读取当前仓库的授权，身份或文件校验失败时禁用全部授权。"""
    _, trusted = _trusted_snapshot(Path(repo).expanduser())
    return trusted


def resolve_effective_policy(repo: Path | str) -> dict:
    """合并默认值和保护分支，并公开两个策略层的诊断结果。"""
    root = Path(repo).expanduser().resolve()
    candidate = load_candidate_policy(root)
    identity, trusted = _trusted_snapshot(root)
    constraints = trusted["policy_constraints"]
    defaults = {key: candidate.get(key, value) for key, value in _DEFAULTS.items()}
    if constraints.get("require_clean_source_on_verify") is True:
        defaults["require_clean_source_on_verify"] = True
    branches = BUILTIN_PROTECTED_BRANCHES.union(
        map(_branch_name, candidate.get("protected_branches", [])),
        map(_branch_name, constraints.get("protected_branches", [])),
    )
    violations = [*candidate["violations"], *trusted["violations"]]
    return {
        "schema_version": 1,
        "repository": str(root),
        "repo_fingerprint": identity.get("repo_fingerprint"),
        "healthy": not violations,
        "effective_grants": trusted["grants"].copy(),
        "defaults": defaults,
        "protected_branches": sorted(branches),
        "migration_notice": layout.migration_notice(root),
        "candidate_policy": candidate,
        "trusted_policy": trusted,
        "escalation_attempts": candidate["escalation_attempts"],
        "violations": violations,
        "source_summary": {
            "candidate_policy": layout.read_relative(root, CANDIDATE_POLICY_REL) if candidate["present"] else None,
            "trusted_policy": layout.read_relative(root, TRUSTED_POLICY_REL) if trusted["present"] else None,
        },
    }


def _update_trusted_policy(repo, operation, grants, actor, reason, constraint_updates=None) -> dict:
    if not _nonempty_string(actor) or not isinstance(reason, str):
        raise ValueError("需要有效的 actor 和字符串 reason")
    root = Path(repo).expanduser().resolve(strict=True)
    layout.require_writable(root)
    lock = safe_path(root, _LOCK_REL)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock_retry(lock):
        identity = repo_identity_fingerprint(root)
        current = _load_trusted_policy(root, identity, for_update=True)
        if current["violations"]:
            violation = current["violations"][0]
            raise ValueError(f"{violation['code']} {violation.get('message', '')}".rstrip())
        constraints = current["policy_constraints"]
        event = {
            "operation": operation,
            "actor": actor,
            "reason": reason,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "grants": {action: {"before": current["grants"][action], "after": value}
                       for action, value in grants.items()},
        }
        for key, value in (constraint_updates or {}).items():
            event[key] = {"before": constraints.get(key, type(value)()), "after": value}
            constraints[key] = value
        document = {
            "schema_version": 1, **identity,
            "grants": {**current["grants"], **grants},
            "policy_constraints": constraints,
            "audit_history": [*current["audit_history"], event],
        }
        write_doc(safe_path(root, TRUSTED_POLICY_REL), document)
    return document


def grant_trusted_policy(
    repo: Path | str, *, grants: dict[str, bool], actor: str, reason: str = "",
    protected_branches: list[str] | tuple[str, ...] | None = None,
    allowed_branch_prefixes: list[str] | tuple[str, ...] | None = None,
    trusted_remote_urls: dict[str, str] | None = None,
) -> dict:
    """在锁内更新本地授权并记录审计事件。"""
    _validate_grants(grants)
    updates = {}
    for key, values in (("protected_branches", protected_branches),
                        ("allowed_branch_prefixes", allowed_branch_prefixes)):
        if values is not None:
            if not isinstance(values, (list, tuple)) or not _string_list(list(values)):
                raise ValueError(f"{key} 必须是非空字符串的列表")
            updates[key] = sorted({_branch_name(value) for value in values})
    if trusted_remote_urls is not None:
        updates["trusted_remote_urls"] = trusted_remote_urls
    _validate_constraints(updates)
    return _update_trusted_policy(repo, "grant", grants, actor, reason, updates)


def revoke_trusted_policy(
    repo: Path | str, *, actions: list[str] | tuple[str, ...] | None = None, actor: str, reason: str = "",
) -> dict:
    """撤销指定授权，省略 actions 时撤销全部授权。"""
    if actions is not None and not isinstance(actions, (list, tuple)):
        raise ValueError("actions 必须为操作名列表")
    selected = POLICY_ACTIONS if actions is None else actions
    for action in selected:
        _validate_action(action)
    return _update_trusted_policy(repo, "revoke", dict.fromkeys(selected, False), actor, reason)


def is_action_authorized(repo: Path | str, action: str, *, explicit_override: bool | None = None) -> tuple[bool, str]:
    """依次检查永久禁令、会话决定和受信任的仓库授权。"""
    _validate_action(action)
    if action in FORBIDDEN_ACTIONS:
        return False, f"action_permanently_forbidden:{action}"
    if layout.migration_notice(Path(repo).expanduser()):
        return False, "legacy_metadata_requires_migration"
    if explicit_override is True:
        return True, "explicit_session_authorization"
    if explicit_override is False:
        return False, "explicitly_denied"
    policy = resolve_effective_policy(repo)
    for violation in policy["trusted_policy"]["violations"]:
        if violation["code"] in _TRUST_ERRORS:
            return False, violation["code"]
    if policy["effective_grants"][action]:
        return True, "trusted_repo_policy"
    return False, f"{action}_not_authorized"


def is_branch_protected(repo: Path | str, branch: str) -> bool:
    """检查短分支名或完整本地分支引用是否受保护。"""
    return _branch_name(branch) in resolve_effective_policy(repo)["protected_branches"]


def format_policy_text(resolved: dict) -> str:
    """将生效授权、保护分支和违规位置整理为简明文本。"""
    grants = ", ".join(action for action, allowed in resolved["effective_grants"].items() if allowed)
    lines = [
        f"策略状态 {'正常' if resolved['healthy'] else '异常'}",
        f"仓库 {resolved['repository']}",
        f"已授权操作 {grants or '无'}",
        f"保护分支 {', '.join(resolved['protected_branches'])}",
    ]
    lines.extend(f"{item['code']} {item['source']} {item.get('path', item.get('message', ''))}".rstrip()
                 for item in resolved["violations"])
    return "\n".join(lines)
