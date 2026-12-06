"""为受管任务隔离 Git 工作树并提交授权变更。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .storage import _id, read_doc, safe_path, write_doc


_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_MAX_FILE_BYTES = 10 * 1024 * 1024


def _git_bytes(root: Path, *argv: str, env_overrides=None) -> bytes:
    # 外部 Git 环境可以绕过 -C、重定向索引或改变 pathspec 解释。
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_LITERAL_PATHSPECS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    env.update(env_overrides or {})
    command = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null",
               "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false", *argv]
    try:
        result = subprocess.run(
            command, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Git 操作失败（{argv[0]}）: {error}") from error
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"Git 操作失败（{argv[0]}）: {detail or result.returncode}")
    return result.stdout


def _git(root: Path, *argv: str, env_overrides=None) -> str:
    return _git_bytes(root, *argv, env_overrides=env_overrides).decode("utf-8", errors="strict").strip()


def _common_dir(root: Path) -> Path:
    return (root / _git(root, "rev-parse", "--git-common-dir")).resolve(strict=True)


def _registered_base(project: dict) -> tuple[Path, Path, str]:
    repo = project["repository"]
    path = Path(repo["path"])
    common = _common_dir(path)
    if Path(repo["common_dir"]) != common:
        raise ValueError("Git common-dir 与 Project 注册信息不一致")
    commit = repo["base_commit"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("Project 必须注册完整的基线提交 SHA")
    return path, common, commit


def _filter_overrides(root: Path) -> list[str]:
    # 默认安装可能注册 LFS。仅在匹配文件实际依赖外部过滤器时让 Git 报错。
    drivers = set()
    for record in _git_bytes(root, "config", "--null", "--list").split(b"\0"):
        key = record.partition(b"\n")[0].decode("utf-8")
        driver, _, option = key.rpartition(".")
        if driver.startswith("filter.") and option in {"process", "clean", "smudge"}:
            drivers.add(driver)
    return [part for driver in sorted(drivers) for setting in
            ("process=", "clean=", "smudge=", "required=true")
            for part in ("-c", f"{driver}.{setting}")]


def create_integration(workspace: Path, project: dict, task_id: str) -> Path:
    """在持有仓库写锁和任务锁的调用端复用或创建隔离工作树。"""
    repo, common, base = _registered_base(project)
    project_id, task_id = _id(project["id"]), _id(task_id)
    branch = f"vl/{project_id}/{task_id}/integration"
    _git(repo, "check-ref-format", f"refs/heads/{branch}")
    root = safe_path(workspace, f"worktrees/{project_id}/{task_id}/integration")
    if root.exists():
        if (_common_dir(root) != common
                or Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root
                or _git(root, "symbolic-ref", "HEAD") != f"refs/heads/{branch}"):
            raise ValueError("工作树与任务分支绑定不一致")
        _git(root, "merge-base", "--is-ancestor", base, "HEAD")
        return root
    root.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, *_filter_overrides(repo), "worktree", "add", "-b", branch, str(root), base)
    return root


def revision(worktree: Path) -> dict:
    """读取同一提交对象的提交及 tree SHA。"""
    commit, tree = _git(worktree, "show", "--no-patch", "--format=%H%n%T", "HEAD").splitlines()
    return {"commit": commit, "tree": tree}


def assert_clean(worktree: Path) -> None:
    _assert_complete_index(worktree)
    if _git_bytes(worktree, *_filter_overrides(worktree), "status", "--porcelain=v1", "-z",
                  "--untracked-files=all", "--ignored=matching"):
        raise ValueError("任务工作树包含未提交的改动")


def _assert_complete_index(root: Path) -> None:
    flags = _git_bytes(root, "ls-files", "-v", "-z").split(b"\0")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in flags):
        raise ValueError("工作树索引含跳过检查或假定未修改的路径")


def _paths(raw: bytes) -> set[str]:
    return {item.decode("utf-8", errors="strict") for item in raw.split(b"\0") if item}


def _relative_paths(root: Path, names) -> set[str]:
    if isinstance(names, (str, bytes)):
        raise ValueError("Git 路径清单必须是路径序列")
    return {safe_path(root, name).relative_to(root).as_posix() for name in names}


def _within(path: str, prefixes: set[str]) -> bool:
    return any(prefix == "." or prefix == path or path.startswith(f"{prefix}/") for prefix in prefixes)


def _validated_changes(root: Path, project: dict, allowed_paths: set[str],
                       frozen: set[str], filter_overrides: list[str]) -> set[str]:
    _assert_complete_index(root)
    if _git_bytes(root, "diff", "--cached", "--name-only", "-z", "--no-renames"):
        raise ValueError("工作树存在外部暂存的变更")
    paths = _paths(_git_bytes(root, *filter_overrides, "diff", "--name-only",
                              "-z", "--no-renames", "HEAD"))
    paths |= _paths(_git_bytes(root, "ls-files", "--others", "-z"))
    scope = _relative_paths(root, project["scope"]["write"])
    if not paths:
        raise ValueError("候选没有可提交的改动")
    if paths != allowed_paths:
        raise ValueError("候选改动与明确授权的路径清单不一致")
    for name in sorted(paths):
        path = safe_path(root, name)
        if not _within(name, scope) or _within(name, frozen):
            raise ValueError(f"候选路径超出写范围或已冻结: {name}")
        if path.exists():
            attrs = path.lstat()
            if not stat.S_ISREG(attrs.st_mode) or attrs.st_size > _MAX_FILE_BYTES:
                raise ValueError(f"候选仅可提交不超过 10 MiB 的普通文件: {name}")
    return paths


def _git_dir(root: Path) -> Path:
    return Path(_git(root, "rev-parse", "--absolute-git-dir")).resolve(strict=True)


def _commit_ref(root: Path, project: dict) -> str:
    _, common, _ = _registered_base(project)
    ref = _git(root, "symbolic-ref", "HEAD")
    prefix = f"refs/heads/vl/{_id(project['id'])}/"
    if (_common_dir(root) != common or _git_dir(root) == common
            or Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root
            or not ref.startswith(prefix)
            or not re.fullmatch(r"[A-Za-z0-9_-]+/integration", ref.removeprefix(prefix))):
        raise ValueError("候选提交需要受管的任务工作树")
    return ref


def _check_tree(root: Path, tree: str, expected: str, selected: set[str]) -> None:
    changed = _paths(_git_bytes(root, "diff-tree", "-r", "--no-commit-id", "--name-only",
                               "--no-renames", "-z", expected, tree))
    if changed != selected:
        raise ValueError("候选 tree 与授权的路径清单不一致")
    entries = _git_bytes(root, "ls-tree", "-z", tree, "--", *sorted(selected))
    if any(not item.startswith((b"100644 blob ", b"100755 blob "))
           for item in entries.split(b"\0") if item):
        raise ValueError("候选 tree 中存在非普通文件")


def _reconcile(root: Path, intent: Path, ref: str, request: str) -> str | None:
    if not intent.exists():
        return None
    pending = read_doc(intent)
    old, new = pending.get("old_commit"), pending.get("new_commit")
    if (pending.get("schema_version") != 1 or pending.get("ref") != ref
            or not all(isinstance(sha, str) and _COMMIT.fullmatch(sha) for sha in (old, new))):
        raise ValueError("候选提交的 Git intent 无效")
    current = revision(root)["commit"]
    if current not in (old, new):
        raise ValueError("Git 分支与待完成提交的 intent 不一致")
    if current == new:
        # 更新索引时不写工作区；任何之后产生的修改仍留给后续检查。
        _git(root, "read-tree", new)
    intent.unlink()
    if current == new and pending.get("request_sha256") == request:
        return current
    return None


def commit_candidate(worktree: Path, project: dict, allowed_paths, message: str, *,
                     expected_head: str, frozen_paths=()) -> str:
    """在调用者持有任务锁及仓库锁时提交唯一一组授权改动。"""
    root = Path(worktree).resolve(strict=True)
    ref = _commit_ref(root, project)
    if (not isinstance(expected_head, str) or not _COMMIT.fullmatch(expected_head)
            or not isinstance(message, str) or not message.strip()):
        raise ValueError("候选提交需要完整的预期 SHA 和提交消息")
    allowed_paths = _relative_paths(root, allowed_paths)
    frozen_paths = _relative_paths(root, frozen_paths)
    request = hashlib.sha256(json.dumps({
        "expected_head": expected_head, "paths": sorted(allowed_paths),
        "frozen_paths": sorted(frozen_paths), "message": message,
        "project_scope": project["scope"],
    }, sort_keys=True).encode()).hexdigest()
    intent_path = safe_path(_git_dir(root), "verilantern-commit-intent.json")
    recovered = _reconcile(root, intent_path, ref, request)
    if recovered is not None:
        return recovered
    if revision(root)["commit"] != expected_head:
        raise ValueError("当前提交与预期的候选基线不一致")
    filter_overrides = _filter_overrides(root)
    selected = _validated_changes(root, project, allowed_paths, frozen_paths, filter_overrides)
    with TemporaryDirectory(prefix="vl-index-", dir=_git_dir(root)) as scratch:
        git_env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _git(root, "read-tree", expected_head, env_overrides=git_env)
        _git(root, *filter_overrides, "add", "-A", "--", *sorted(selected), env_overrides=git_env)
        tree = _git(root, "write-tree", env_overrides=git_env)
        _check_tree(root, tree, expected_head, selected)
    # 先持久化将要移动的 ref，再以 compare-and-swap 更新该任务分支。
    candidate = _git(root, "-c", "commit.gpgSign=false", "commit-tree", tree,
                     "-p", expected_head, "-m", message)
    write_doc(intent_path, {"schema_version": 1, "ref": ref, "old_commit": expected_head,
                            "new_commit": candidate, "request_sha256": request})
    _git(root, "update-ref", ref, candidate, expected_head)
    _reconcile(root, intent_path, ref, request)
    return candidate
