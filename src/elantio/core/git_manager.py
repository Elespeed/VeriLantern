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
_ROLE_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}-a[0-9]{3,}")
_MAX_FILE_BYTES = 10 * 1024 * 1024


def _git_bytes(root: Path, *argv: str, env_overrides=None, input_data=None) -> bytes:
    # 外部 Git 环境可以绕过 -C、重定向索引或改变 pathspec 解释。
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_LITERAL_PATHSPECS="1", GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    env.update(env_overrides or {})
    command = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null",
               "-c", "core.fsmonitor=false", "-c", "core.longpaths=true",
               "-c", "submodule.recurse=false", *argv]
    try:
        stdin = {"stdin": subprocess.DEVNULL} if input_data is None else {"input": input_data}
        result = subprocess.run(
            command, env=env, capture_output=True, timeout=60, **stdin,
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


def _worktree(workspace, repo, common, project_id, task_id, leaf, base, *, archived_commit=None):
    branch = f"vl/{project_id}/{task_id}/{leaf}"
    _git(repo, "check-ref-format", f"refs/heads/{branch}")
    root = safe_path(workspace, f"worktrees/{project_id}/{task_id}/{leaf}")
    if root.exists():
        if (_common_dir(root) != common
                or Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root
                or _git(root, "symbolic-ref", "HEAD") != f"refs/heads/{branch}"):
            raise ValueError("工作树与任务分支绑定不一致")
        _git(root, "merge-base", "--is-ancestor", base, "HEAD")
        return root
    root.parent.mkdir(parents=True, exist_ok=True)
    ref = f"refs/heads/{branch}"
    branch_tip = next((line.split()[1] for line in
                       _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", ref).splitlines()
                       if line.split()[0] == ref), None)
    tip = archived_commit or base
    if archived_commit is not None:
        _git(repo, "merge-base", "--is-ancestor", base, archived_commit)
    if branch_tip is None:
        _git(repo, *_filter_overrides(repo), "worktree", "add", "-b", branch, str(root), tip)
    elif branch_tip == tip:
        # 工作树创建中断可能仅留下新分支，重试时保留并复用该引用。
        _git(repo, *_filter_overrides(repo), "worktree", "add", str(root), branch)
    else:
        raise ValueError("已存在的任务分支偏离预期快照")
    return root


def create_integration(workspace: Path, project: dict, task_id: str, *, leaf="integration") -> Path:
    """在持有仓库写锁和任务锁的调用端复用或创建隔离工作树。"""
    repo, common, base = _registered_base(project)
    return _worktree(workspace, repo, common, _id(project["id"]), _id(task_id), _id(leaf), base)


def _role_branch(role, attempt_id):
    if not isinstance(attempt_id, str) or not re.fullmatch(r"a[0-9]{3,}", attempt_id):
        raise ValueError("角色 worktree 的 attempt_id 必须采用 aNNN")
    return f"{_id(role)}-{attempt_id}"


def _commit_sha(commit):
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("需要完整的提交 SHA")
    return commit


def create_role_worktree(workspace: Path, project: dict, task_id: str, role: str,
                         attempt_id: str, *, base_commit: str, integration_leaf="integration",
                         archived_commit=None) -> Path:
    """从已记录的任务集成快照建立独立角色工作树。"""
    repo, common, registered = _registered_base(project)
    project_id, task_id = _id(project["id"]), _id(task_id)
    leaf = _role_branch(role, attempt_id)
    base_commit = _commit_sha(base_commit)
    _git(repo, "merge-base", "--is-ancestor", registered, base_commit)
    _git(repo, "merge-base", "--is-ancestor", base_commit,
         f"refs/heads/vl/{project_id}/{task_id}/{_id(integration_leaf)}")
    if archived_commit is not None:
        archived_commit = _commit_sha(archived_commit)
    root = _worktree(workspace, repo, common, project_id, task_id, leaf, base_commit,
                     archived_commit=archived_commit)
    manifest = safe_path(_git_dir(root), "verilantern-role.json")
    expected = {"schema_version": 1, "project_id": project_id, "task_id": task_id,
                "role": role, "attempt_id": attempt_id, "base_commit": base_commit}
    if manifest.exists():
        if read_doc(manifest) != expected:
            raise ValueError("角色工作树已绑定到其他尝试或快照")
    else:
        if revision(root)["commit"] != (archived_commit or base_commit):
            raise ValueError("无法确认已有角色工作树的起始快照")
        write_doc(manifest, expected)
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
    task, _, leaf = ref.removeprefix(prefix).partition("/")
    if (_common_dir(root) != common or _git_dir(root) == common
            or Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root
            or not ref.startswith(prefix)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", task)
            or (leaf != "integration" and not _ROLE_BRANCH.fullmatch(leaf))):
        raise ValueError("候选提交需要受管的任务工作树")
    if leaf != "integration":
        metadata = read_doc(safe_path(_git_dir(root), "verilantern-role.json"))
        if (metadata.get("project_id") != project["id"] or metadata.get("task_id") != task
                or _role_branch(metadata.get("role"), metadata.get("attempt_id")) != leaf):
            raise ValueError("角色分支与受管工作树记录不符")
    return ref


def _check_tree(root: Path, tree: str, expected: str, selected: set[str]) -> None:
    changed = _changed(root, expected, tree)
    if changed != selected:
        raise ValueError("候选 tree 与授权的路径清单不一致")
    entries = _git_bytes(root, "ls-tree", "-z", tree, "--", *sorted(selected))
    if any(not item.startswith((b"100644 blob ", b"100755 blob "))
           for item in entries.split(b"\0") if item):
        raise ValueError("候选 tree 中存在非普通文件")


def _changed(root, before, after) -> set[str]:
    return _paths(_git_bytes(root, "diff-tree", "-r", "--no-commit-id", "--name-only",
                             "--no-renames", "-z", before, after))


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


def _candidate(root, project, task_id, base, record):
    if not isinstance(record, dict) or not {"role", "attempt_id", "commit", "allowed_paths"} <= set(record):
        raise ValueError("候选记录缺少角色、尝试、提交或路径")
    commit = _commit_sha(record["commit"])
    leaf = _role_branch(record["role"], record["attempt_id"])
    ref = f"refs/heads/vl/{project['id']}/{task_id}/{leaf}"
    if _git(root, "rev-parse", "--verify", ref) != commit:
        raise ValueError(f"候选提交缺少匹配的角色分支: {leaf}")
    if _git(root, "rev-list", "--parents", "--max-count=1", commit).split() != [commit, base]:
        raise ValueError(f"角色候选必须是共同快照的直接子提交: {leaf}")
    selected = _relative_paths(root, record["allowed_paths"])
    frozen = _relative_paths(root, record.get("frozen_paths", ()))
    scope = _relative_paths(root, project["scope"]["write"])
    if not selected or any(not _within(name, scope) or _within(name, frozen) for name in selected):
        raise ValueError(f"角色候选超出授权范围或涉及冻结路径: {leaf}")
    _check_tree(root, commit, base, selected)
    entries = _git_bytes(root, "ls-tree", "-z", commit, "--", *sorted(selected))
    present = set()
    for line in filter(None, entries.split(b"\0")):
        metadata, name = line.split(b"\t", 1)
        blob = metadata.split()[2].decode("ascii")
        if int(_git(root, "cat-file", "-s", blob)) > _MAX_FILE_BYTES:
            raise ValueError(f"角色候选文件超过 10 MiB: {name.decode('utf-8')}")
        present.add(name.decode("utf-8"))
    deletions = sorted(selected - present)
    removed = b"".join(f"0 {'0' * len(base)}\t{name}\0".encode() for name in deletions)
    return ref, commit, leaf, selected, removed + entries


def _path_conflicts(left, right):
    left_parts, right_parts = left.split("/"), right.split("/")
    for a, b in zip(left_parts, right_parts):
        if a.casefold() != b.casefold():
            return False
        if a != b:
            return True
    return True


def _prefixes(path):
    parts = path.split("/")
    return ["/".join(parts[:count]) for count in range(1, len(parts) + 1)]


def _case_conflicts(root, head, candidates):
    tracked = _paths(_git_bytes(root, "ls-tree", "-r", "--name-only", "-z", head))
    spelling = {}
    for name in tracked:
        for prefix in _prefixes(name):
            spelling.setdefault(prefix.casefold(), set()).add(prefix)
    return {name for name in candidates if any(
        spelling.get(prefix.casefold(), {prefix}) != {prefix} for prefix in _prefixes(name)
    )}


def _finish_integration(root, ref, intent, receipt):
    record = read_doc(intent)
    old, new = (_commit_sha(record[key]) for key in ("old_commit", "new_commit"))
    if record["ref"] != ref:
        raise ValueError("集成意图绑定了其他分支")
    current = revision(root)["commit"]
    if current not in {old, new}:
        raise ValueError("集成恢复发现分支变动，需核对工作树")
    if current == old:
        old_tree = _git(root, "rev-parse", f"{old}^{{tree}}")
        checkout_tree = _git(root, "write-tree")
        if checkout_tree == old_tree:
            assert_clean(root)
            _git(root, *_filter_overrides(root), "read-tree", "-m", "-u", old, new)
        elif checkout_tree != record["result"]["tree"]:
            raise ValueError("集成恢复发现索引与旧版及新版本均不符")
        _assert_complete_index(root)
        if (_git_bytes(root, *_filter_overrides(root), "diff-files", "--name-only", "-z")
                or _git_bytes(root, "ls-files", "--others", "-z")):
            raise ValueError("集成工作树含待核对的未提交文件")
        _git(root, "update-ref", ref, new, old)
    assert_clean(root)
    write_doc(receipt, record["result"])
    intent.unlink()
    return record["result"]


def integrate_candidates(integration: Path, project: dict, task_id: str, candidates: list[dict], *,
                         base_commit: str, expected_head: str) -> dict:
    """按给定顺序集成明确授权的角色产物，调用者须持有仓库锁和任务锁。"""
    root = Path(integration).resolve(strict=True)
    ref = _commit_ref(root, project)
    task_id = _id(task_id)
    if ref != f"refs/heads/vl/{project['id']}/{task_id}/integration":
        raise ValueError("集成操作必须指向该任务的 integration 工作树")
    base, head = _commit_sha(base_commit), _commit_sha(expected_head)
    if not candidates:
        raise ValueError("集成需要至少一个候选")
    request_data = {"base": base, "head": head, "candidates": candidates, "scope": project["scope"]}
    request = hashlib.sha256(json.dumps(request_data, sort_keys=True).encode()).hexdigest()
    git_dir = _git_dir(root)
    intent = safe_path(git_dir, "verilantern-integration-intent.json")
    receipt = safe_path(git_dir, f"verilantern-integration-{request}.json")
    if intent.exists():
        if read_doc(intent).get("request_sha256") != request:
            raise ValueError("存在尚未核对的集成操作")
        return _finish_integration(root, ref, intent, receipt)
    current = revision(root)
    if receipt.exists():
        completed = read_doc(receipt)
        if current["commit"] != completed["commit"]:
            raise ValueError("集成记录已落后于当前分支")
        assert_clean(root)
        return completed
    if current["commit"] != head:
        raise ValueError("集成分支已变化，需重新核对预期提交")
    _git(root, "merge-base", "--is-ancestor", base, head)
    assert_clean(root)
    prepared = [_candidate(root, project, task_id, base, record) for record in candidates]
    if len({item[0] for item in prepared}) != len(prepared):
        raise ValueError("集成请求包含重复的角色候选")
    changed = _changed(root, base, head)
    conflicts = _case_conflicts(root, head, set().union(*(item[3] for item in prepared)))
    for _, _, _, paths, _ in prepared:
        conflicts.update(name for name in paths if any(_path_conflicts(name, item) for item in changed))
        changed.update(paths)
    if conflicts:
        result = {"schema_version": 1, "status": "conflict", **current,
                  "conflicts": sorted(conflicts), "applied": [],
                  "candidates": [{"ref": item[0], "candidate_commit": item[1]} for item in prepared]}
        write_doc(receipt, result)
        return result
    with TemporaryDirectory(prefix="vl-integration-", dir=git_dir) as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _git(root, "read-tree", head, env_overrides=env)
        tip = head
        applied = []
        for role_ref, commit, leaf, selected, updates in prepared:
            # 只在临时索引复制审核过的 blob，避免调用仓库配置的合并驱动。
            _git_bytes(root, "update-index", "-z", "--index-info", env_overrides=env, input_data=updates)
            tree = _git(root, "write-tree", env_overrides=env)
            _check_tree(root, tree, tip, selected)
            message = f"chore(integration): apply {leaf}\n\nCandidate-Commit: {commit}"
            tip = _git(root, "-c", "commit.gpgSign=false", "commit-tree", tree,
                       "-p", tip, "-m", message)
            applied.append({"ref": role_ref, "candidate_commit": commit, "integration_commit": tip})
    for item in applied:
        if _git(root, "rev-parse", "--verify", item["ref"]) != item["candidate_commit"]:
            raise ValueError("集成准备期间的角色分支已变化")
    result = {"schema_version": 1, "status": "integrated", "commit": tip, "tree": tree,
              "conflicts": [], "applied": applied}
    write_doc(intent, {"schema_version": 1, "ref": ref, "old_commit": head, "new_commit": tip,
                       "request_sha256": request, "result": result})
    return _finish_integration(root, ref, intent, receipt)


def _registered_target(repo: Path, base_ref: str) -> str:
    if (not isinstance(base_ref, str) or base_ref == "HEAD"
            or _COMMIT.fullmatch(base_ref) or base_ref.startswith("-")):
        raise ValueError("交付目标必须是工程注册的本地分支")
    ref = base_ref if base_ref.startswith("refs/") else f"refs/heads/{base_ref}"
    if not ref.startswith("refs/heads/") or ref.startswith("refs/heads/vl/"):
        raise ValueError("交付目标必须是工程注册的非临时本地分支")
    _git(repo, "check-ref-format", ref)
    return ref


def _target_commit(repo: Path, ref: str) -> str:
    entries = _git(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref)
    for entry in entries.splitlines():
        name, commit, symbolic = entry.split("\0")
        if name == ref:
            if symbolic:
                raise ValueError("交付目标不能是符号引用")
            return _commit_sha(commit)
    raise ValueError("工程注册的交付分支已不存在")


def _contains(repo: Path, tip: str, ancestor: str) -> bool:
    return not _git(repo, "rev-list", "--max-count=1", ancestor, f"^{tip}")


def project_target(project: dict, *, workspace=None) -> tuple[Path, str]:
    from .storage import project_target_override

    repo, _, _ = _registered_base(project)
    metadata = project["repository"]
    override = project_target_override(workspace, project) if workspace is not None else None
    return repo, _registered_target(repo, metadata.get("target_ref") or override or metadata["base_ref"])


def archive_candidate(project: dict, task_id: str, attempt_id: str, commit: str) -> str:
    """保存不可变候选引用。调用者持有仓库写锁。"""
    repo, _, _ = _registered_base(project)
    ref = f"refs/verilantern/archive/{_id(project['id'])}/{_id(task_id)}/{_id(attempt_id)}"
    commit = _commit_sha(commit)
    existing = _git(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref)
    if existing == f"{ref}\0{commit}\0":
        return ref
    if existing:
        raise ValueError("长期归档引用已指向其他版本")
    _git(repo, "update-ref", "--no-deref", ref, commit, "0" * len(commit))
    return ref


def fast_forward_project(project: dict, *, verified_commit: str, verified_tree: str,
                         expected_target: str, workspace=None) -> dict:
    """显式集成交付版本；调用者负责门禁并持有仓库写锁。"""
    repo, _, base = _registered_base(project)
    verified_commit = _commit_sha(verified_commit)
    verified_tree = _commit_sha(verified_tree)
    expected_target = _commit_sha(expected_target)
    if (_git(repo, "cat-file", "-t", verified_commit) != "commit"
            or _git(repo, "rev-parse", f"{verified_commit}^{{tree}}") != verified_tree):
        raise ValueError("已验证提交与已验证 tree 不匹配")
    if not _contains(repo, verified_commit, base):
        raise ValueError("已验证提交不包含工程注册的基线")
    _, ref = project_target(project, workspace=workspace)
    current = _target_commit(repo, ref)
    record = {"schema_version": 1, "target_ref": ref, "actual_target": current,
              "expected_target": expected_target, "verified_commit": verified_commit,
              "verified_tree": verified_tree}
    if _contains(repo, current, verified_commit):
        return {**record, "status": "merged", "merged_commit": verified_commit,
                "reason": "already_contains_verified"}
    if current != expected_target:
        return {**record, "status": "conflict", "reason": "target_changed"}
    if not _contains(repo, verified_commit, current):
        return {**record, "status": "conflict", "reason": "not_fast_forward"}
    # 受管命令共用仓库写锁；目标引用本身另外由 Git 比较旧 SHA 后更新。
    checked_out = _git_bytes(repo, "worktree", "list", "--porcelain").splitlines()
    if f"branch {ref}".encode() in checked_out:
        return {**record, "status": "conflict", "reason": "target_checked_out"}
    try:
        _git(repo, "update-ref", "--no-deref", ref, verified_commit, current)
    except ValueError:
        actual = _target_commit(repo, ref)
        if actual != current:
            return {**record, "status": "conflict", "reason": "target_changed", "actual_target": actual}
        raise
    return {**record, "status": "merged", "merged_commit": verified_commit,
            "actual_target": verified_commit, "previous_commit": current,
            "reason": "fast_forward"}
