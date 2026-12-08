"""登记任务资源、只读预演空间回收，并保存终止的 Python 尝试。"""

from __future__ import annotations

import ast
import errno
import hashlib
import os
import stat
from collections import Counter
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from . import git_manager as git
from .storage import _id, _reparse, read_doc, repo_lock, safe_path, task_lock, write_doc


RESOURCE_KINDS = ("build", "simulation", "cache", "test", "log", "waveform", "evidence")
_FAILED_REF = "refs/heads/failed-candidate"


def _allocation(path, info):
    if os.name != "nt":
        blocks = getattr(info, "st_blocks", None)
        return None if blocks is None else blocks * 512

    import msvcrt

    query, info_class, ctypes = _windows_query()
    result = info_class()
    with path.open("rb") as stream:
        if not query(msvcrt.get_osfhandle(stream.fileno()), 1, ctypes.byref(result), ctypes.sizeof(result)):
            raise ctypes.WinError(ctypes.get_last_error())
    return result.allocation_size


@lru_cache(maxsize=1)
def _windows_query():
    import ctypes
    from ctypes import wintypes

    class FileStandardInfo(ctypes.Structure):
        _fields_ = [("allocation_size", ctypes.c_longlong), ("end_of_file", ctypes.c_longlong),
                    ("number_of_links", wintypes.DWORD), ("delete_pending", ctypes.c_ubyte),
                    ("directory", ctypes.c_ubyte)]

    query = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    query.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    query.restype = wintypes.BOOL
    return query, FileStandardInfo, ctypes


def measure(path, *, exclude=()):
    """测量普通文件的数据流。按文件身份去重，目录元数据和共享硬链接不计入释放量。"""
    root = Path(os.path.abspath(path))
    excluded = {Path(os.path.abspath(item)) for item in exclude}
    pending = [root]
    links = Counter()
    files = {}
    logical = 0
    count = 0
    errors = []
    while pending:
        item = pending.pop()
        if item in excluded:
            continue
        try:
            access_path = _allocation_path(item)
            info = access_path.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                errors.append(f"跳过链接或重解析点：{item}")
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.extend(item / child.name for child in access_path.iterdir())
                continue
            if not stat.S_ISREG(info.st_mode):
                errors.append(f"跳过特殊文件：{item}")
                continue
            logical += info.st_size
            count += 1
            key = (info.st_dev, info.st_ino) if info.st_ino else item
            links[key] += 1
            if key not in files:
                allocated = _allocation(access_path, info)
                if allocated is None:
                    errors.append(f"无法获取分配大小：{item}")
                files[key] = (allocated or 0, info.st_nlink)
        except OSError as error:
            errors.append(f"{item}: {error.strerror}")

    return {"files": count, "logical_bytes": logical,
            "allocated_bytes": sum(size for size, _ in files.values()) if not errors else None,
            "reclaimable_bytes": sum(size for key, (size, total) in files.items()
                                     if links[key] == total) if not errors else None,
            "measurement_errors": errors}


def _allocation_path(path):
    if os.name != "nt" or str(path).startswith(("\\\\?\\", "\\\\.\\")):
        return path
    name = str(path)
    return Path("\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name)


def _ownership(workspace, project, task):
    project_id, task_id = _id(project["id"]), _id(task.name)
    expected = safe_path(workspace, f"projects/{project_id}/tasks/{task_id}")
    if task.resolve(strict=True) != expected:
        raise ValueError("任务不属于指定的 Workspace 和 Project")
    return f"{project_id}/{task_id}"


def _registry(task):
    path = safe_path(task, "resources.json")
    return read_doc(path) if path.exists() else {"schema_version": 1, "paths": {}}


def register_path(workspace, project, task, path, kind, *, dependencies=()):
    """登记任务独占目录下的可再生文件或受保留的证据。依赖为资源路径。"""
    owner = _ownership(workspace, project, task)
    if kind not in RESOURCE_KINDS:
        raise ValueError("未知资源类型")
    workspace = Path(workspace).resolve(strict=True)
    path = Path(path)
    if path.is_absolute():
        path = path.relative_to(workspace)
    path = safe_path(workspace, path).relative_to(workspace).as_posix()
    if not path.startswith(f"resources/{owner}/"):
        raise ValueError(f"资源必须位于任务独占目录 resources/{owner}/")
    with task_lock(task):
        registry = _registry(task)
        records = registry["paths"]
        requirements = sorted(set(dependencies))
        if path in requirements or any(item not in records for item in requirements):
            raise ValueError("资源依赖必须是已经登记的其他同任务资源")
        if any(Path(path).is_relative_to(other) or Path(other).is_relative_to(path)
               for other in records if other != path):
            raise ValueError("资源路径重叠")
        record = {"kind": kind, "dependencies": requirements}
        if path in records and records[path] != record:
            raise ValueError("资源已经登记且记录不同")
        records[path] = record
        write_doc(safe_path(task, "resources.json"), registry)
        return {"path": path, "owner": owner, **record}


def _hash(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def _failed_inputs(task, saved_result=None):
    from ..domains.software import _read_result, read_python_result

    if saved_result is None:
        latest = safe_path(task, "software/latest.json")
        if not latest.exists() or read_doc(latest).get("status") != "blocked":
            return None
        result = read_python_result(task)
    else:
        result = _read_result(task, saved_result)
    if result is None or result["status"] != "blocked":
        return None
    archive = safe_path(task, result["archive"])
    checkpoint = safe_path(archive, result.get("checkpoint", "receipt.json"))
    state = read_doc(checkpoint)
    leaf = git._role_branch("python", state["attempt_id"])
    candidate = (git._commit_sha(read_doc(safe_path(archive, "candidate.json"))["commit"])
                 if "candidate.json" in state["files"] else None)
    return {"attempt_archive": result["archive"], "checkpoint_sha256": _hash(checkpoint),
            "reason": result["reason"], "candidate_commit": candidate, "leaf": leaf}


def failed_archive(task):
    """校验当前失败尝试的终止回执。旧尝试的回执不会使新尝试可回收。"""
    path = safe_path(task, "resources/failed.json")
    if not path.exists():
        return None
    record = read_doc(path)
    current = _failed_inputs(task)
    if current is None or current["attempt_archive"] != record.get("attempt_archive"):
        return None
    return _validate_failed_archive(task, current, record)


def _validate_failed_archive(task, current, record):
    if any(record.get(key) != value for key, value in current.items()) or record.get("schema_version") != 1:
        raise ValueError("失败归档回执和检查点不一致")
    if record["mode"] == "full":
        if (record.get("archive_ref") != _FAILED_REF or not current["candidate_commit"]
                or _hash(safe_path(task, record["bundle"])) != record["bundle_sha256"]):
            raise ValueError("失败候选的完整归档校验失败")
    elif record["mode"] != "minimal":
        raise ValueError("未知的失败归档保留模式")
    return record


def archive_failed(workspace, project, task, *, full=False):
    """显式终止一次已阻塞的尝试。默认保留已有证据，完整模式另保存可独立恢复的源码。"""
    _ownership(workspace, project, task)
    with task_lock(task), repo_lock(project):
        current = _failed_inputs(task)
        if current is None:
            raise ValueError("没有带可验证检查点的失败尝试")
        previous = failed_archive(task)
        if previous and (not full or previous["mode"] == "full"):
            return previous
        marker = safe_path(task, "resources/failed.json")
        marker.parent.mkdir(exist_ok=True)
        record = {"schema_version": 1, **current, "mode": "full" if full else "minimal"}
        if full:
            commit = current["candidate_commit"]
            if commit is None:
                raise ValueError("失败尝试尚无可归档的候选提交")
            repo, _, _ = git._registered_base(project)
            with TemporaryDirectory(dir=marker.parent) as tmp:
                temp = Path(tmp)
                bare = temp / "source"
                git._git(temp, "init", "--bare", f"--object-format={git._git(repo, 'rev-parse', '--show-object-format')}",
                         str(bare))
                git._git(bare, "fetch", "--no-tags", str(repo), f"{commit}:{_FAILED_REF}")
                if git._git(bare, "rev-parse", _FAILED_REF) != commit:
                    raise ValueError("完整归档候选版本不一致")
                bundle = temp / "candidate.bundle"
                git._git(bare, "bundle", "create", str(bundle), _FAILED_REF)
                git._git(bare, "bundle", "verify", str(bundle))
                digest = _hash(bundle)
                bundle_ref = f"resources/failed-{digest}.bundle"
                with bundle.open("r+b") as stream:
                    os.fsync(stream.fileno())
                os.replace(bundle, safe_path(task, bundle_ref))
            record.update(bundle=bundle_ref, bundle_sha256=digest, archive_ref=_FAILED_REF)
        # 保存原始运行回执的副本，新运行接管 latest 后仍可恢复旧候选。
        history = f"resources/failed-{Path(current['attempt_archive']).name}.json"
        write_doc(safe_path(task, history), {"archive": record,
                                            "result": read_doc(safe_path(task, "software/latest.json"))})
        write_doc(marker, record)
        return record


def _failed_revision(task, revision):
    if revision is None:
        return failed_archive(task)
    if type(revision) is not int or revision < 1:
        raise ValueError("失败运行版本必须为正整数")
    path = safe_path(task, "resources")
    candidates = list(path.glob(f"failed-r{revision:04d}-*.json"))
    if len(candidates) != 1:
        raise ValueError("找不到唯一的失败归档运行版本")
    version = read_doc(safe_path(task, candidates[0].relative_to(task)))
    record = version["archive"]
    current = _failed_inputs(task, version["result"])
    if current is None or candidates[0].name != f"failed-{Path(current['attempt_archive']).name}.json":
        raise ValueError("历史失败归档版本不一致")
    return _validate_failed_archive(task, current, record)


def restore_failed(workspace, project, task, destination, *, revision=None):
    """在新的目录中从完整归档恢复源码，校验提交后再发布。"""
    _ownership(workspace, project, task)
    target = Path(os.path.abspath(destination))
    if any(_reparse(part) for part in target.parents):
        raise ValueError("恢复目录的上级路径包含链接或重解析点")
    if target.exists() or target.is_symlink():
        raise ValueError("恢复目录必须不存在")
    with task_lock(task):
        record = _failed_revision(task, revision)
        if record is None or record["mode"] != "full":
            raise ValueError("当前失败尝试没有完整归档")
        bundle = safe_path(task, record["bundle"])
        with TemporaryDirectory(dir=target.parent) as tmp:
            parent = Path(tmp)
            checkout = parent / "restored"
            git._git(parent, "clone", "--branch", "failed-candidate", "--", str(bundle), str(checkout))
            git._git(checkout, "fsck", "--full", "--no-dangling")
            if git.revision(checkout)["commit"] != record["candidate_commit"]:
                raise ValueError("恢复后的候选提交不一致")
            if os.name == "nt":
                checkout.rename(target)
            else:
                # 独占保留空目标，防止覆盖调用期间创建的同名目录。
                target.mkdir()
                try:
                    checkout.rename(target)
                except OSError:
                    target.rmdir()
                    raise
    return {"path": str(target), "candidate_commit": record["candidate_commit"]}


def _delivery_pin(repo, task, owner, status):
    from ..domains.software import read_python_result

    delivery = status.get("integration", {})
    archive_ref = delivery.get("archive_ref")
    verified = delivery.get("verified_commit")
    accepted = (status.get("execution", {}).get("status") == "completed"
                and status.get("acceptance", {}).get("verdict") == "pass"
                and delivery.get("status") == "merged"
                and isinstance(archive_ref, str) and archive_ref.startswith(f"refs/verilantern/archive/{owner}/")
                and isinstance(verified, str))
    if accepted:
        try:
            if (git._git(repo, "rev-parse", "--verify", archive_ref) == git._commit_sha(verified)
                    and git._git(repo, "rev-parse", f"{verified}^{{tree}}") == delivery.get("verified_tree")):
                result = read_python_result(task)
                if not result or result.get("integration") != delivery:
                    return None
                receipt = read_doc(safe_path(safe_path(task, result["archive"]), "receipt.json"))
                integration_leaf = receipt.get("integration_leaf", "integration")
                candidate_leaf = result["candidate_branch"].removeprefix(f"vl/{owner}/")
                return archive_ref, verified, {integration_leaf, candidate_leaf}
        except ValueError:
            pass
    return None


def git_worktrees(repo):
    try:
        listing = git._git_bytes(repo, "worktree", "list", "--porcelain", "-z", env_overrides={"LC_ALL": "C"})
        blocks, separator = listing.split(b"\0\0"), b"\0"
    except ValueError as error:
        if "unknown switch `z'" not in str(error):
            raise
        # Git 2.34 的 porcelain 使用换行分隔字段，对特殊路径使用 C 转义。
        listing = git._git_bytes(repo, "-c", "core.quotePath=true", "worktree", "list", "--porcelain")
        blocks, separator = listing.split(b"\n\n"), b"\n"
    rows = []
    for block in blocks:
        fields = {}
        for entry in filter(None, block.split(separator)):
            key, _, value = entry.partition(b" ")
            if separator == b"\n" and key == b"worktree" and value.startswith(b'"'):
                value = ast.literal_eval("b" + value.decode("ascii"))
            fields[key.decode("ascii")] = os.fsdecode(value)
        if fields:
            rows.append(fields)
    return rows


def _git_inventory(workspace, repo, owner, delivery, failure, busy):
    prefix = f"refs/heads/vl/{owner}/"
    worktrees = {}
    for fields in git_worktrees(repo):
        if fields.get("branch", "").startswith(prefix):
            worktrees[fields["branch"]] = fields
    refs = git._git(repo, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    for line in refs.splitlines():
        ref, commit = line.split()
        leaf = ref.removeprefix(prefix)
        if "/" in leaf:
            continue
        root = safe_path(workspace, f"worktrees/{owner}/{leaf}")
        checkout = worktrees.get(ref)
        exact = (checkout is not None and Path(checkout["worktree"]) == root and checkout.get("HEAD") == commit)
        preserve = "尚无验证通过的集成归档或终止回执"
        archived = None
        if (delivery and leaf in delivery[2] and git._contains(repo, delivery[1], commit)):
            archived = delivery[0]
            preserve = None
        if failure and failure["leaf"] == leaf and failure["candidate_commit"] == commit:
            archived = failure.get("bundle", failure["attempt_archive"])
            preserve = None
        if busy:
            preserve = "观察时任务锁或仓库锁已被占用"
        if checkout is not None:
            if not exact or "locked" in checkout:
                preserve = "工作树绑定不一致或 Git 工作树已锁定"
            else:
                try:
                    git.assert_clean(root)
                except ValueError as error:
                    preserve = str(error)
            yield _decision("git-worktree", str(root), owner, [], archived, preserve, measure(root),
                            required_by=[ref])
        elif root.exists():
            preserve = "路径存在但未绑定为任务 Git 工作树"
        yield _decision("git-branch", ref, owner, [str(root)] if checkout else [], archived, preserve)


def _decision(kind, name, owner, dependencies, archive, preserve, sizes=None, *, required_by=()):
    result = {"kind": kind, "path": name, "owner": owner, "requires": dependencies, "required_by": list(required_by),
              "archive": archive, "reclaimable": preserve is None, "retain_reason": preserve}
    if sizes:
        result.update(sizes)
    result["estimated_release_bytes"] = result.get("reclaimable_bytes", 0) if preserve is None else 0
    return result


def _observed_lock(path):
    """只探测已经存在的锁文件。预演不会创建锁或更新 Git 索引。"""
    try:
        with path.open("rb") as stream:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return "missing"
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN) or getattr(error, "winerror", None) == 33:
            return "busy"
        return "unknown"
    return "available"


def preview(workspace, project, task, status):
    """只读预演。只有经过验证的终止回执允许将独占资源列为可回收。"""
    owner = _ownership(workspace, project, task)
    failure = failed_archive(task)
    repo, common, _ = git._registered_base(project)
    locks = {"task": _observed_lock(safe_path(task, ".vl-task.lock")),
             "repository": _observed_lock(safe_path(common, "verilantern-writer.lock"))}
    busy = any(value in {"busy", "unknown"} for value in locks.values())
    delivery = _delivery_pin(repo, task, owner, status)
    settled = failure is not None or delivery is not None
    inventory = list(_git_inventory(workspace, repo, owner, delivery, failure, busy))
    for name in ("software", "delivery", "reports", "resources", "resources.json", "state.json", "prompt.md"):
        path = safe_path(task, name)
        if path.exists():
            inventory.append(_decision("evidence", str(path), owner, [], str(path),
                                       "任务检查点、验收证据或恢复归档必须保留", measure(path)))
    records = _registry(task)["paths"]
    required_by = {path: sorted(other for other, item in records.items()
                                if path in item["dependencies"]) for path in records}
    for name, record in sorted(records.items()):
        root = safe_path(workspace, name)
        if not name.startswith(f"resources/{owner}/"):
            raise ValueError("已登记路径不属于当前任务")
        preserve = None
        if record["kind"] == "evidence":
            preserve = "验收证据必须保留"
        elif required_by[name]:
            preserve = "其他登记资源仍依赖此项"
        elif busy:
            preserve = "观察时任务锁或仓库锁已被占用"
        elif not settled:
            preserve = "任务可能继续执行或交付"
        if not root.exists():
            preserve = "已登记资源当前不存在"
        sizes = measure(root) if root.exists() else None
        inventory.append(_decision(record["kind"], str(root), owner, record["dependencies"], None, preserve, sizes,
                                   required_by=required_by[name]))
    return {"owner": owner, "locks": locks, "resources": inventory}
