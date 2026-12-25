"""构建脱敏反馈草稿，并在用户确认后投递到官方仓库。"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from . import policy, storage

OFFICIAL_REPO = "Elespeed/Elantio"
LEGACY_REPO = "Elespeed/VeriLantern"
CATEGORIES = ("bug", "feature", "ux")
SCHEMA_VERSION = 1
_in_feedback = ContextVar("elantio_in_feedback", default=False)
_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_ISSUE_URL = re.compile(r"https://github\.com/Elespeed/(?:Elantio|VeriLantern)/issues/([1-9][0-9]*)", re.I)
_REDACTIONS = (
    (r"-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)", "[密钥已移除]"),
    (r"(?im)^\s*(?:```|~~~)[^\n]*\n[\s\S]*?(?:^\s*(?:```|~~~)[^\n]*|\Z)", "[代码或日志已移除]"),
    (r"""(?m)^[ \t]*Traceback \(most recent call last\):[^\n]*"""
     r"""(?:\n[ \t]+[^\n]*)*(?:\n[\w.]+:[^\n]*(?:\n(?![ \t]*$|[ \t]*File ["']|[ \t]*\[?\d{4}-\d{2}-\d{2}[T ])[^\n]*)*)?""",
     "[堆栈已移除]"),
    (r"""(?m)^[ \t]*File ["'][^\n]+?["'], line \d+[^\n]*(?:\n[ \t]+[^\n]*)*""", "[堆栈已移除]"),
    (r"(?im)^[ \t]*\[?\d{4}-\d{2}-\d{2}[T ][^\n]*?"
     r"\b(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\b[^\n]*", "[日志已移除]"),
    (r"(?i)\b(?:bearer|basic)\s+[\w./+=-]+", "[凭据已移除]"),
    (r"""(?ix)["']?\b[\w-]*(?:token|secret|password|passwd|api[_-]?key|authorization|credential|pwd|access[_-]?key)["']?\s*[:=]\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s,;<>]+)""", "[凭据已移除]"),
    (r"\b(?:gh[pousr]_[\w]+|github_pat_[\w]+|sk-[\w-]+|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b", "[凭据已移除]"),
    (r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "[邮箱已移除]"),
    (r"""(?i)(?:\b[a-z][a-z0-9+.-]*://[^\s<>"'`]+|(?<![\w/\\])(?:[a-z]:[\\/]|\\\\|//|~/|/(?!\s|$))[^\n<>"'`\[\](),;|]+)""", "[链接或路径已移除]"),
)


def sanitize_feedback_text(text, *, repo_root=None):
    """过滤常见凭据、邮箱、链接、绝对路径、代码块和原始日志。"""
    if not isinstance(text, str):
        raise ValueError("反馈内容必须是文本")
    text = "".join(char for char in text if char.isprintable() or char in "\n\t")
    if repo_root is not None:
        root = str(Path(repo_root).absolute())
        for spelling in {root, root.replace("\\", "/")}:
            text = re.sub(re.escape(spelling), "[项目路径已移除]", text, flags=re.I)
    for pattern, replacement in _REDACTIONS:
        text = re.sub(pattern, replacement, text)
    return text.strip()


def _run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=20, **kwargs)


def collect_feedback_context(repo_root=None):
    """只读取预定义的版本与执行平台字段。"""
    system = platform.system().lower()
    release = platform.release()
    host = "windows" if system == "windows" else "linux"
    if system == "linux" and "microsoft" in release.lower():
        host = "wsl"
    try:
        package_version = version("elantio")
    except PackageNotFoundError:
        package_version = None
    commit = None
    source_root = Path(__file__).resolve().parents[3]
    if (source_root / ".git").exists() and (repo_root is None or Path(repo_root).resolve() == source_root):
        try:
            result = _run(["git", "rev-parse", "HEAD"], cwd=source_root)
            if result.returncode == 0 and _SHA.fullmatch(result.stdout.strip()):
                commit = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return {"os": system, "platform": platform.machine(), "python_version": platform.python_version(),
            "elantio_version": package_version, "commit_sha": commit,
            "schema_version": SCHEMA_VERSION, "execution_host": host}


def _trusted_target(target):
    for repo in (OFFICIAL_REPO, LEGACY_REPO):
        if isinstance(target, str) and target.lower() == repo.lower():
            return repo
    raise ValueError("反馈目标必须是官方仓库")


def _gh(args, runner=None, *, stdin=None):
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com",
           "ELANTIO_IN_FEEDBACK": "1"}
    return (runner or _run)(["gh", *args], env=env, input=stdin)


def resolve_feedback_target(repo_root=None, *, gh_runner=None, verify=True):
    """默认使用官方新名称，仅在确认旧仓库仍存在时回退。"""
    if not verify:
        return OFFICIAL_REPO
    for repo in (OFFICIAL_REPO, LEGACY_REPO):
        try:
            result = _gh(["repo", "view", f"github.com/{repo}", "--json", "nameWithOwner"], gh_runner)
            if result.returncode == 0:
                return _trusted_target(json.loads(result.stdout)["nameWithOwner"])
            if repo == OFFICIAL_REPO and not re.search(
                r"could not resolve|not found|http 404", result.stderr or "", re.I
            ):
                break
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            break
    return OFFICIAL_REPO


def _issue_number(url):
    match = _ISSUE_URL.fullmatch(url) if isinstance(url, str) else None
    return int(match[1]) if match else None


def find_duplicate_issues(title, keywords, *, target_repo, gh_runner=None):
    """读取官方仓库的近期开放 Issue，在本地比较关键词。"""
    repo = _trusted_target(target_repo)
    if isinstance(keywords, str):
        keywords = [keywords]
    terms = [sanitize_feedback_text(term).casefold() for term in keywords]
    terms = [term for term in terms if len(term) >= 2 and "[" not in term]
    clean_title = sanitize_feedback_text(title).casefold()
    try:
        result = _gh(["issue", "list", "--repo", f"github.com/{repo}", "--state", "open",
                      "--limit", "50", "--json", "number,title,url"], gh_runner)
        if result.returncode != 0:
            raise ValueError("查询失败")
        records = json.loads(result.stdout)
        if not isinstance(records, list):
            raise ValueError("响应格式无效")
        candidates = []
        for record in records:
            number = _issue_number(record["url"])
            if number is None or number != record["number"]:
                continue
            heading = sanitize_feedback_text(record["title"])
            normalized = heading.casefold()
            if normalized == clean_title or any(term in normalized for term in terms):
                candidates.append({"number": number, "title": heading, "url": record["url"]})
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {"status": "unavailable", "candidates": [], "warning": "无法查重，请手动检查开放 Issue。"}
    return {"status": "checked", "candidates": candidates,
            "warning": "发现可能重复的 Issue，建议引用现有 Issue 或评论。" if candidates else None}


def build_feedback_draft(title, category, description, *, repo_root=None, target_repo=None,
                         duplicate_result=None):
    """离线预览。调用方可单独查询并传入查重结果。"""
    if category not in CATEGORIES:
        raise ValueError("反馈类别必须是 bug、feature 或 ux")
    clean_title = " ".join(sanitize_feedback_text(title, repo_root=repo_root).split())
    clean_description = sanitize_feedback_text(description, repo_root=repo_root)
    if not clean_title or not clean_description:
        raise ValueError("反馈标题与描述不能为空")
    target = _trusted_target(OFFICIAL_REPO if target_repo is None else target_repo)
    context = collect_feedback_context(repo_root)
    candidates = []
    duplicate_result = duplicate_result or {}
    for item in duplicate_result.get("candidates", []):
        number = _issue_number(item.get("url"))
        if number is not None and number == item.get("number"):
            candidates.append({"number": number, "url": item["url"],
                               "title": sanitize_feedback_text(item["title"], repo_root=repo_root)})
    warning = sanitize_feedback_text(duplicate_result.get("warning") or "", repo_root=repo_root)
    body = (f"## 反馈类别\n\n{category}\n\n## 反馈描述\n\n{clean_description}\n\n"
            f"## 运行环境\n\n```json\n{json.dumps(context, indent=2)}\n```\n")
    canonical = json.dumps([target, clean_title, body], ensure_ascii=False, separators=(",", ":"))
    draft_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {"draft_digest": draft_digest, "title": clean_title, "category": category, "description": clean_description,
            "body": body, "context": context, "target_repo": target, "duplicate_candidates": candidates,
            "duplicate_status": duplicate_result.get("status", "not_checked")
            if duplicate_result.get("status") in {"checked", "unavailable"} else "not_checked",
            "duplicate_warning": warning or None, "privacy_checked": True, "submitted": False}


def submit_feedback_draft(draft, *, repo_root, confirmed=False, expected_digest=None, gh_runner=None, authorized=None):
    """要求单次确认及独立授权，成功后记录由 GitHub 返回的 Issue。"""
    if _in_feedback.get() or os.environ.get("ELANTIO_IN_FEEDBACK"):
        return {"submitted": False, "error": "feedback_loop_blocked"}
    if confirmed is not True:
        return {"submitted": False, "error": "confirmation_required"}
    if not expected_digest:
        return {"submitted": False, "error": "preview_digest_required"}
    guard = _in_feedback.set(True)
    try:
        return _submit(draft, Path(repo_root).resolve(), expected_digest, gh_runner, authorized)
    finally:
        _in_feedback.reset(guard)


def _submit(draft, repo, expected_digest, gh_runner, authorized):
    try:
        target = _trusted_target(draft["target_repo"])
        if draft.get("submitted") is not False:
            raise ValueError("反馈草稿状态无效")
        clean = build_feedback_draft(draft["title"], draft["category"], draft["description"],
                                     repo_root=repo, target_repo=target)
        if (expected_digest != draft.get("draft_digest") or expected_digest != clean["draft_digest"]
                or any(clean[key] != draft[key] for key in ("target_repo", "title", "body"))):
            return {"submitted": False, "error": "draft_digest_mismatch"}
        allowed, _ = policy.is_action_authorized(
            repo, "issue_delivery", explicit_override=True if authorized is True else None
        )
        if not allowed or authorized is False:
            return {"submitted": False, "error": "issue_delivery_not_authorized"}
    except (KeyError, TypeError, ValueError, OSError):
        return {"submitted": False, "error": "invalid_draft_or_policy"}

    relative = ".elantio/local/feedback-history.json"
    history = repo / relative
    try:
        if history.resolve() != history or any(storage._reparse(path) for path in
                (history.parent.parent, history.parent, history, history.with_suffix(".lock"))):
            return {"submitted": False, "error": "unsafe_history_path"}
        if (_run(["git", "check-ignore", "--", relative], cwd=repo).returncode != 0
                or _run(["git", "ls-files", "--", relative], cwd=repo).stdout.strip()):
            return {"submitted": False, "error": "history_must_be_ignored"}
        history.parent.mkdir(parents=True, exist_ok=True)
        with storage.file_lock_retry(history.with_suffix(".lock")):
            journal = storage.read_doc(history) if history.exists() else {"schema_version": 1, "issues": []}
            if journal.get("schema_version") != 1 or not isinstance(journal.get("issues"), list):
                return {"submitted": False, "error": "invalid_history"}
            result = _gh(["issue", "create", "--repo", f"github.com/{target}",
                          f"--title={clean['title']}", "--body-file", "-"], gh_runner, stdin=clean["body"])
            if result.returncode != 0:
                return {"submitted": False, "error": "github_issue_create_failed"}
            url = result.stdout.strip()
            number = _issue_number(url)
            if number is None:
                return {"submitted": False, "error": "github_issue_creation_unverified"}
            receipt = {"number": number, "url": url}
            journal["issues"].append(receipt)
            try:
                storage.write_doc(history, journal)
            except (OSError, ValueError):
                return {"submitted": True, **receipt, "history_recorded": False,
                        "error": "history_write_failed"}
            return {"submitted": True, **receipt, "history_recorded": True}
    except subprocess.TimeoutExpired:
        return {"submitted": False, "error": "operation_timed_out_check_github_before_retry"}
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return {"submitted": False, "error": "submission_unavailable"}
