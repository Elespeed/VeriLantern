"""本地工作区、工程注册、任务目录与进程锁。"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Iterator

from . import paths as layout

import yaml


def _mapping(pairs):
    mapping = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in mapping:
            raise ValueError(f"配置键重复或不是字符串: {key!r}")
        mapping[key] = value
    return mapping


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("配置不支持 YAML 别名")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return _mapping(self.construct_pairs(node, deep=deep))


class _DocumentDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _validate_value(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError(f"配置键必须是字符串: {key!r}")
            _validate_value(child)
    elif isinstance(value, list):
        for child in value:
            _validate_value(child)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("配置数值必须有限")
    elif value is not None and not isinstance(value, (bool, int, str)):
        raise ValueError(f"不支持的配置类型: {type(value).__name__}")


def _invalid_number(value):
    raise ValueError(f"无效 JSON 数值: {value}")


def parse_doc_bytes(raw: bytes, suffix: str, label: str = "<bytes>") -> dict:
    """从单次读取的字节缓冲区严格解析 JSON/YAML，避免哈希与解析读到不同版本。"""
    try:
        text = raw.decode("utf-8")
        if suffix == ".json":
            data = json.loads(text, object_pairs_hook=_mapping, parse_constant=_invalid_number)
        else:
            data = yaml.load(text, Loader=_StrictLoader)
    except (UnicodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValueError(f"无法读取 {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"配置必须是对象: {label}")
    _validate_value(data)
    return data


def read_doc(path) -> dict:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取 {path}: {exc}") from exc
    return parse_doc_bytes(raw, path.suffix, str(path))


def _sync_dir(path: Path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_text(path: Path, contents: str):
    layout.reject_legacy_write(Path(path))
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".vl-atomic-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def write_doc(path, data: dict):
    path = Path(path)
    if not isinstance(data, dict):
        raise ValueError("配置必须是对象")
    _validate_value(data)
    if path.suffix == ".json":
        contents = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    else:
        contents = yaml.dump(data, Dumper=_DocumentDumper, allow_unicode=True, sort_keys=False)
    write_text(path, contents)


def _reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _reserved(component: str) -> bool:
    return bool(re.fullmatch(r"CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", component.split(".")[0].rstrip(" "), re.I))


def safe_path(root, relative) -> Path:
    if _reparse(Path(root)):
        raise ValueError(f"禁止符号链接或重解析点: {root}")
    root = Path(root).resolve(strict=True)
    value = relative.as_posix() if isinstance(relative, Path) else os.fspath(relative)
    windows = PureWindowsPath(value)
    if not value or windows.anchor or "\x00" in value or "\\" in value:
        raise ValueError(f"需要工作区相对路径: {value!r}")
    current = root
    for part in Path(value).parts:
        if (part in ("..", "/") or part.casefold() == ".git" or ":" in part
                or part.endswith((" ", ".")) or _reserved(part) or re.search(r'[<>"|?*\x00-\x1f]', part)):
            raise ValueError(f"路径超出范围或使用保留名称: {value!r}")
        current = current / part
        if _reparse(current):
            raise ValueError(f"禁止符号链接或重解析点: {current}")
    return current


def _id(value: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", value)
            or _reserved(value)):
        raise ValueError(f"无效标识符: {value!r}")
    return value


@contextmanager
def _file_lock(path: Path):
    layout.reject_legacy_write(path)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN) or getattr(exc, "winerror", None) == 33:
                raise BlockingIOError(f"锁已被占用: {path}") from exc
            raise
        # 关闭最后一个句柄释放锁；保留同一文件以免竞争者锁住不同 inode。
        yield


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(Path(os.path.abspath(path)))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def file_lock_retry(path: Path, *, timeout: float = 10.0, poll: float = 0.02):
    """带重试与线程互斥的文件锁，仅重试获取阶段，拒绝符号链接/重解析点且绝不吞掉锁内异常。"""
    path = Path(path)
    layout.reject_legacy_write(path)
    if _reparse(path) or any(_reparse(parent) for parent in path.parents):
        raise ValueError(f"锁路径包含符号链接或重解析点: {path}")
    deadline = time.monotonic() + timeout
    tlock = _thread_lock_for(path)
    if not tlock.acquire(timeout=timeout):
        raise BlockingIOError(f"等待线程锁超时: {path}")
    stream = None
    try:
        while True:
            handle = path.open("a+b")
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                stream = handle
                break
            except OSError as exc:
                handle.close()
                if exc.errno in (errno.EACCES, errno.EAGAIN) or getattr(exc, "winerror", None) == 33:
                    if time.monotonic() >= deadline:
                        raise BlockingIOError(f"锁已被占用: {path}") from exc
                    time.sleep(poll)
                    continue
                raise
        yield
    finally:
        if stream is not None:
            stream.close()
        tlock.release()


def task_lock(task_dir):
    return _file_lock(safe_path(task_dir, ".vl-task.lock"))


def repo_lock(project: dict):
    repo = project["repository"]
    actual = _common_dir(Path(repo["path"]))
    if actual != Path(repo["common_dir"]):
        raise ValueError("Git common-dir 与注册信息不匹配")
    return _file_lock(safe_path(actual, "verilantern-writer.lock"))


@contextmanager
def _new_directory(parent: Path, name: str) -> Iterator[Path]:
    dest = safe_path(parent, _id(name))
    layout.reject_legacy_write(parent)
    with _file_lock(safe_path(parent, f".vl-create-{name}.lock")):
        if dest.exists():
            raise ValueError(f"目录已存在: {dest}")
        staging = Path(tempfile.mkdtemp(prefix=".vl-new-", dir=parent))
        try:
            yield staging
            staging.rename(dest)
            _sync_dir(parent)
        finally:
            if staging.exists():
                shutil.rmtree(staging)


def _schema(doc, fields):
    if (type(doc.get("schema_version")) is not int or doc.get("schema_version") != 1
            or set(doc) != {"schema_version", *fields}):
        raise ValueError("不支持的字段或 schema_version")


def init_workspace(path) -> Path:
    root = Path(path).expanduser().resolve()
    root.mkdir(exist_ok=True, parents=True)
    manifest = safe_path(root, "workspace.yaml")
    with _file_lock(safe_path(root, ".vl-init.lock")):
        if manifest.exists():
            raise ValueError(f"工作区已存在: {root}")
        for directory in ("config", "projects", "worktrees", "locks", "knowledge"):
            safe_path(root, directory).mkdir(exist_ok=True)
        write_doc(manifest, {"schema_version": 1})
    return root


def managed_root(repo) -> Path:
    """返回仓库内独立于运行时工作区的托管资料根目录。"""
    repo = Path(repo).expanduser().resolve(strict=True)
    if not (repo / ".git").exists():
        raise ValueError("托管资料必须位于 Git 仓库中")
    return safe_path(repo, layout.read_relative(repo, ".elantio/managed"))


def managed_manifest(repo) -> dict:
    root = managed_root(repo)
    doc = read_doc(safe_path(root.parent, "managed.yaml"))
    if root.parent.name == layout.LEGACY_METADATA_DIR:
        _schema(doc, doc.keys() - {"schema_version"})
    else:
        _schema(doc, {"projects"} if "projects" in doc else set())
    projects = doc.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("托管清单 projects 必须是工程映射")
    for project_id, path in projects.items():
        _id(project_id)
        if safe_path(root, path).name != "project.yaml":
            raise ValueError("托管清单必须指向工程定义文件")
    return doc


def init_managed(repo) -> Path:
    """初始化仓库托管区；managed.yaml 不会被运行时 workspace.yaml 识别。"""
    root = managed_root(repo)
    layout.require_writable(root.parent.parent)
    manifest = root.parent / "managed.yaml"
    root.mkdir(parents=True, exist_ok=True)
    with _file_lock(safe_path(root.parent, ".vl-managed-init.lock")):
        if manifest.exists():
            managed_manifest(repo)
        else:
            write_doc(manifest, {"schema_version": 1, "projects": {}})
    return root


def managed_project_dir(repo, project_id) -> Path:
    root = managed_root(repo)
    project_id = _id(project_id)
    relative = managed_manifest(repo)["projects"].get(project_id)
    if relative:
        return safe_path(root, relative).parent
    for path in (f"projects/{project_id}", f"projects/verilantern/projects/{project_id}"):
        candidate = safe_path(root, path)
        if candidate.is_dir():
            return candidate
    raise ValueError(f"托管项目不存在: {project_id}")


def create_managed_project(repo, project_id, *, title=None, parent_id=None, scope=None) -> Path:
    """在仓库内登记一个托管工程；支持在父项目下建立多层级子项目。"""
    root = init_managed(repo)
    project_id = _id(project_id)
    title = project_id if title is None else title
    if not isinstance(title, str) or not title.strip():
        raise ValueError("工程标题必须是非空文本")
    if scope is not None and (not isinstance(scope, str) or not scope.strip()):
        raise ValueError("工程范围必须是非空文本")
    with _file_lock(safe_path(root.parent, ".vl-managed-init.lock")):
        manifest = managed_manifest(repo)
        if project_id in manifest["projects"]:
            raise ValueError(f"托管项目已存在: {project_id}")
        parent_dir = None
        parent_manifest_path = None
        parent_doc = None
        if parent_id is not None:
            parent_id = _id(parent_id)
            if parent_id == project_id:
                raise ValueError("父项目不能指向自身")
            parent_dir = managed_project_dir(repo, parent_id)
            # 在发布子目录前先读取并校验父清单，避免失败时留下孤立目录。
            parent_manifest_path = safe_path(parent_dir, "project.yaml")
            parent_doc = read_doc(parent_manifest_path)
            if parent_doc.get("id") != parent_id:
                raise ValueError(f"父项目 project.yaml 的 id 与 {parent_id!r} 不一致")
            if "projects" in parent_doc:
                if not isinstance(parent_doc["projects"], list) or any(
                    not isinstance(item, str) or not item.strip() for item in parent_doc["projects"]
                ):
                    raise ValueError("父项目 projects 字段必须是字符串路径列表")
            projects = safe_path(parent_dir, "projects")
        else:
            projects = safe_path(root, "projects")
        projects.mkdir(exist_ok=True)
        project_doc = {
            "schema_version": 1,
            "kind": "documentation-project",
            "id": project_id,
            "title": title,
        }
        if parent_id is not None:
            project_doc["parent_id"] = parent_id
        if scope is not None:
            project_doc["scope"] = scope
        with _new_directory(projects, project_id) as directory:
            write_doc(directory / "project.yaml", project_doc)
        created = safe_path(projects, project_id)
        rel_from_managed = (created / "project.yaml").relative_to(root).as_posix()
        manifest["projects"][project_id] = rel_from_managed
        if parent_dir is not None and parent_manifest_path is not None and parent_doc is not None:
            child_rel = (created / "project.yaml").relative_to(parent_dir).as_posix()
            children = parent_doc.setdefault("projects", [])
            if child_rel not in children:
                children.append(child_rel)
                write_doc(parent_manifest_path, parent_doc)
        write_doc(safe_path(root.parent, "managed.yaml"), manifest)
    return created


DRAFT_PROMPT = "# 任务目标\n\n请填写目标、约束与验收条件。\n"


def create_managed_task(repo, project_id, task_id, *, title, prompt=None, depends_on=(), objectives=(), exit_criteria=()):
    """建立托管任务草稿，保留原始提示词并生成定义、初始状态，同时在所属项目登记。"""
    root = managed_root(repo)
    layout.require_writable(root.parent.parent)
    project = managed_project_dir(repo, project_id)
    _id(task_id)
    prompt = DRAFT_PROMPT if prompt is None else prompt
    for value in (title, prompt):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("title 和 prompt 必须是非空文本")
    deps = [_id(value) for value in depends_on]
    if len(set(deps)) != len(deps) or task_id in deps:
        raise ValueError("depends_on 不得重复或引用自身")
    objectives = list(objectives)
    exit_criteria = list(exit_criteria)
    if not all(isinstance(x, str) and x.strip() for x in objectives + exit_criteria):
        raise ValueError("目标和验收条件必须是非空文本")
    parent = safe_path(project, "tasks")
    parent.mkdir(exist_ok=True)
    with _new_directory(parent, task_id) as directory:
        write_text(directory / "prompt.md", prompt)
        write_doc(directory / "task.yaml", {"schema_version": 1, "kind": "documentation-task", "id": task_id,
            "project_id": project_id, "title": title, "depends_on": deps, "prompt": "prompt.md",
            "state": "state.json", "objectives": objectives, "exit_criteria": exit_criteria})
        write_doc(directory / "state.json", {"schema_version": 1, "task_id": task_id, "revision": 0,
            "status": "draft", "nodes": {}})
    # 在所属项目定义中幂等登记该任务，避免人工维护遗漏。
    project_manifest = safe_path(project, "project.yaml")
    if project_manifest.is_file():
        with _file_lock(safe_path(root.parent, ".vl-managed-init.lock")):
            project_doc = read_doc(project_manifest)
            task_rel = f"tasks/{task_id}/task.yaml"
            tasks_list = project_doc.setdefault("tasks", [])
            if isinstance(tasks_list, list) and task_rel not in tasks_list:
                tasks_list.append(task_rel)
                write_doc(project_manifest, project_doc)
    return parent / task_id


def resolve_workspace(path=None) -> Path:
    explicit = path if path is not None else layout.environment("ELANTIO_WORKSPACE")
    if explicit is not None:
        candidates = [Path(explicit).expanduser().resolve()]
    else:
        current = Path.cwd().resolve()
        candidates = [current, *current.parents]
    for root in candidates:
        if root.is_dir():
            manifest = safe_path(root, "workspace.yaml")
            if manifest.is_file():
                _schema(read_doc(manifest), set())
                return root
    raise ValueError("找不到 workspace.yaml，请指定 --workspace")


def _git(repo: Path, *args, check=True) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], text=True, encoding="utf-8",
            errors="replace", capture_output=True, timeout=15,
            env={key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"无法执行 git: {exc}") from exc
    if result.returncode:
        if not check:
            return ""
        raise ValueError(result.stderr.strip() or f"Git 查询失败: {args[0]}")
    return result.stdout.strip()


def _common_dir(repo: Path) -> Path:
    if Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("repo 必须指向 Git 工作树根目录")
    return (repo / _git(repo, "rev-parse", "--git-common-dir")).resolve(strict=True)


def _validate_ref(repo, ref):
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise ValueError("无效 Git base_ref")
    if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref) or ref == "HEAD":
        return
    _git(repo, "check-ref-format", "--allow-onelevel", ref)


def _scope(repo, scopes):
    if not isinstance(scopes, (list, tuple)) or not scopes:
        raise ValueError("至少需要一个授权 scope")
    names = []
    for item in scopes:
        if not isinstance(item, str):
            raise ValueError("scope 必须是相对路径字符串")
        value = safe_path(repo, item).relative_to(repo).as_posix()
        if value in names:
            raise ValueError(f"重复 scope: {value}")
        names.append(value)
    return names


def create_project(ws, id, repo, domain, scopes, base_ref=None, target_ref=None) -> dict:
    ws = resolve_workspace(ws)
    _id(id)
    _id(domain)
    repo = Path(repo).expanduser().resolve()
    if ws.is_relative_to(repo) or repo.is_relative_to(ws):
        raise ValueError("被管理的仓库与工作区必须分开")
    common = _common_dir(repo)
    if base_ref is None:
        base_ref = _git(repo, "symbolic-ref", "--short", "HEAD", check=False) or _git(repo, "rev-parse", "HEAD")
    _validate_ref(repo, base_ref)
    if target_ref is None and base_ref.startswith(("vl/", "refs/heads/vl/")):
        raise ValueError("任务临时分支不能作为隐式交付目标，请显式指定非临时 target_ref")
    commit = _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    scope = _scope(repo, scopes)
    doc = {
        "schema_version": 1, "id": id, "domain": domain,
        "repository": {"path": str(repo), "base_ref": base_ref, "base_commit": commit, "common_dir": str(common)},
        "scope": {"read": scope, "write": list(scope)},
    }
    if target_ref is not None:
        from .git_manager import _registered_target, _target_commit

        ref = _registered_target(repo, target_ref)
        _target_commit(repo, ref)
        doc["repository"]["target_ref"] = ref
    with _new_directory(safe_path(ws, "projects"), id) as directory:
        (directory / "tasks").mkdir()
        (directory / "memory").mkdir()
        write_doc(directory / "project.yaml", doc)
    return doc


def load_project(ws, id, *, validate_target=True) -> dict:
    ws = resolve_workspace(ws)
    doc = read_doc(safe_path(ws, f"projects/{_id(id)}/project.yaml"))
    _schema(doc, {"id", "domain", "repository", "scope"})
    if doc["id"] != id:
        raise ValueError("工程 ID 与目录不匹配")
    _id(doc["domain"])
    metadata = doc["repository"]
    required = {"path", "base_ref", "base_commit", "common_dir"}
    if (not isinstance(metadata, dict) or set(metadata) not in (required, required | {"target_ref"})
            or not all(isinstance(value, str) for value in metadata.values())):
        raise ValueError("无效 repository 配置")
    repo = Path(metadata["path"])
    if (not repo.is_absolute() or repo != repo.resolve() or ws.is_relative_to(repo)
            or repo.is_relative_to(ws) or _common_dir(repo) != Path(metadata["common_dir"])):
        raise ValueError("Git 仓库身份或路径不符")
    _validate_ref(repo, metadata["base_ref"])
    if "target_ref" in metadata:
        from .git_manager import _registered_target

        if _registered_target(repo, metadata["target_ref"]) != metadata["target_ref"]:
            raise ValueError("target_ref 必须采用完整本地分支引用")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", metadata["base_commit"]):
        raise ValueError("无效 base_commit")
    _git(repo, "cat-file", "-e", f"{metadata['base_commit']}^{{commit}}")
    if not isinstance(doc["scope"], dict) or set(doc["scope"]) != {"read", "write"}:
        raise ValueError("无效 scope 配置")
    for entries in doc["scope"].values():
        _scope(repo, entries)
    if validate_target:
        project_target_override(ws, doc)
    return doc


def project_target_override(ws, project) -> str | None:
    """校验独立的目标登记，保留历史工程配置的原始内容。"""
    record = _project_target_record(ws, project)
    return record["target_ref"] if record is not None else None


def _project_target_record(ws, project) -> dict | None:
    from .git_manager import _registered_target

    directory = safe_path(ws, f"projects/{_id(project['id'])}")
    sidecar = safe_path(directory, "target.json")
    if not sidecar.exists():
        return None
    record = read_doc(sidecar)
    _schema(record, {"project_id", "registration_sha256", "base_commit", "target_ref"})
    metadata = project["repository"]
    registration = safe_path(directory, "project.yaml")
    if (record["project_id"] != project["id"] or record["base_commit"] != metadata["base_commit"]
            or record["registration_sha256"] != hashlib.sha256(registration.read_bytes()).hexdigest()):
        raise ValueError("交付目标登记与原工程配置不一致")
    ref = record["target_ref"]
    if _registered_target(Path(metadata["path"]), ref) != ref:
        raise ValueError("target_ref 必须采用完整本地分支引用")
    if "target_ref" in metadata and metadata["target_ref"] != ref:
        raise ValueError("交付目标登记与 project.yaml 中的 target_ref 冲突")
    return record


def migrate_project_target(ws, project_id, target_ref) -> dict:
    """为历史工程登记交付分支，保持原注册文件及验收输入不变。"""
    from . import git_manager as git

    ws = resolve_workspace(ws)
    directory = safe_path(ws, f"projects/{_id(project_id)}")
    with _file_lock(safe_path(directory, ".vl-target.lock")):
        registration = safe_path(directory, "project.yaml")
        original = registration.read_bytes()
        project = load_project(ws, project_id)
        with repo_lock(project):
            repo, _, base = git._registered_base(project)
            ref = git._registered_target(repo, target_ref)
            previous = _project_target_record(ws, project)
            if previous is not None and previous["target_ref"] != ref:
                raise ValueError("target.json 已登记其他交付目标")
            configured = project["repository"].get("target_ref")
            if configured is not None and configured != ref:
                raise ValueError("project.yaml 已登记其他交付目标")
            if not git._contains(repo, git._target_commit(repo, ref), base):
                raise ValueError("交付目标不包含工程注册的基线")
            if previous is not None:
                return previous
            if configured is not None:
                raise ValueError("project.yaml 已登记此交付目标，无需迁移")
            if registration.read_bytes() != original:
                raise ValueError("迁移期间原工程配置发生变化")
            record = {
                "schema_version": 1, "project_id": project_id, "base_commit": base, "target_ref": ref,
                "registration_sha256": hashlib.sha256(original).hexdigest(),
            }
            write_doc(safe_path(directory, "target.json"), record)
            return record


def create_task(ws, project_id, task_id, prompt=None) -> Path:
    ws = resolve_workspace(ws)
    load_project(ws, project_id)
    tasks = safe_path(ws, f"projects/{project_id}/tasks")
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        raise ValueError("prompt 必须是非空文本")
    with _new_directory(tasks, task_id) as directory:
        write_text(directory / "prompt.md", prompt if prompt is not None else DRAFT_PROMPT)
        write_doc(directory / "state.json", {
            "schema_version": 1, "task_id": task_id, "revision": 0, "status": "created", "nodes": {},
        })
    return tasks / task_id


def task_path(ws, project_id, task_id) -> Path:
    ws = resolve_workspace(ws)
    path = safe_path(ws, f"projects/{_id(project_id)}/tasks/{_id(task_id)}")
    if not path.is_dir():
        raise ValueError(f"任务不存在: {task_id}")
    return path
