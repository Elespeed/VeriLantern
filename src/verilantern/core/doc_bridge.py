"""托管文档任务与运行时任务之间的显式映射和冲突安全同步。"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from contextlib import ExitStack

from . import storage


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace_id(workspace: Path) -> str:
    marker = storage.safe_path(workspace, ".vl-workspace-id")
    if not marker.exists():
        with storage._file_lock(storage.safe_path(workspace, ".vl-workspace-id.lock")):
            if not marker.exists():
                storage.write_text(marker, str(uuid.uuid4()) + "\n")
    value = marker.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError("运行时工作区身份标记无效")
    return value


def _managed_task(repo, project_id, task_id) -> Path:
    project = storage.managed_project_dir(repo, project_id)
    path = storage.safe_path(project, f"tasks/{storage._id(task_id)}")
    if path.is_dir():
        return path
    raise ValueError(f"托管任务不存在: {project_id}/{task_id}")


def _prompt_path(task):
    definition = storage.read_doc(storage.safe_path(task, "task.yaml"))
    return storage.safe_path(task, definition.get("prompt", "prompt.md"))


def bind_task(repo, managed_project_id, managed_task_id, workspace,
              runtime_project_id, runtime_task_id) -> dict:
    """显式绑定托管 ID 与运行时 ID；已完成的旧任务禁止导入。"""
    managed = _managed_task(repo, managed_project_id, managed_task_id)
    task_doc = storage.read_doc(managed / "task.yaml")
    state = storage.read_doc(managed / "state.json")
    if state.get("status") == "completed":
        raise ValueError("拒绝导入已完成的历史托管任务")
    binding_path = managed / "binding.json"
    expected_ids = {"project_id": managed_project_id, "task_id": managed_task_id}
    if binding_path.exists():
        old = storage.read_doc(binding_path)
        if old.get("managed") != expected_ids or old.get("runtime") != {
                "project_id": runtime_project_id, "task_id": runtime_task_id}:
            raise ValueError("任务已有不同绑定，拒绝覆盖")
        return old
    runtime_project = storage.load_project(workspace, runtime_project_id)
    runtime = storage.task_path(workspace, runtime_project_id, runtime_task_id)
    prompt_path = storage.safe_path(managed, task_doc.get("prompt", "prompt.md"))
    prompt_hash = _hash(prompt_path)
    runtime_prompt_hash = _hash(runtime / "prompt.md")
    binding = {"schema_version": 1, "managed": {"project_id": managed_project_id, "task_id": managed_task_id},
        "runtime": {"project_id": runtime_project_id, "task_id": runtime_task_id},
        "workspace_identity": _workspace_id(storage.resolve_workspace(workspace)),
        "baseline": {"managed_prompt_sha256": prompt_hash, "runtime_prompt_sha256": runtime_prompt_hash},
        "runtime_result": None}
    # 首次绑定也遵循同一冲突规则：只允许空模板或内容完全相同的运行时 prompt。
    runtime_text = storage.safe_path(runtime, "prompt.md").read_bytes().decode("utf-8")
    managed_text = prompt_path.read_bytes().decode("utf-8")
    empty_prompt = storage.DRAFT_PROMPT
    if runtime_text.strip() and runtime_text != managed_text and runtime_text != empty_prompt:
        raise ValueError("运行时提示词已有内容；需先人工对齐后再绑定")
    if runtime_text != managed_text:
        storage.write_text(runtime / "prompt.md", managed_text)
        binding["baseline"]["runtime_prompt_sha256"] = _hash(runtime / "prompt.md")
    storage.write_doc(binding_path, binding)
    return binding


def sync_binding(repo, managed_project_id, managed_task_id, workspace) -> dict:
    """仅在自上次同步以来单侧变更时同步提示词，双侧变更明确报冲突。"""
    managed = _managed_task(repo, managed_project_id, managed_task_id)
    binding_path = managed / "binding.json"
    if not binding_path.is_file():
        raise ValueError("托管任务尚未绑定运行时任务")
    binding = storage.read_doc(binding_path)
    rp = binding["runtime"]["project_id"]
    rt = binding["runtime"]["task_id"]
    storage.load_project(workspace, rp)
    runtime = storage.task_path(workspace, rp, rt)
    if binding.get("workspace_identity") != _workspace_id(storage.resolve_workspace(workspace)):
        raise ValueError("绑定指向不同的运行时工作区")
    managed_prompt = _prompt_path(managed)
    runtime_prompt = runtime / "prompt.md"
    with ExitStack() as stack:
        stack.enter_context(storage.task_lock(managed))
        stack.enter_context(storage.task_lock(runtime))
        # 持锁后重读哈希，避免并发编辑覆盖。
        binding = storage.read_doc(binding_path)
        base = binding["baseline"]
        mh, rh = _hash(managed_prompt), _hash(runtime_prompt)
        mc = mh != base["managed_prompt_sha256"]
        rc = rh != base["runtime_prompt_sha256"]
        if mc and rc and mh != rh:
            raise ValueError("托管与运行时提示词均已修改，需人工解决冲突")
        if mc and not rc:
            storage.write_text(runtime_prompt, managed_prompt.read_bytes().decode("utf-8"))
            rh = _hash(runtime_prompt)
        elif rc and not mc:
            storage.write_text(managed_prompt, runtime_prompt.read_bytes().decode("utf-8"))
            mh = _hash(managed_prompt)
        binding["baseline"] = {"managed_prompt_sha256": mh, "runtime_prompt_sha256": rh}
        storage.write_doc(binding_path, binding)
    return {"status": "current", "runtime_project_id": rp, "runtime_task_id": rt,
            "runtime_task": str(runtime), "prompt_sha256": rh}


def resolve_runtime_task(repo, managed_project_id, managed_task_id, workspace):
    """同步输入并验证显式依赖绑定后，返回运行时执行目标。"""
    result = sync_binding(repo, managed_project_id, managed_task_id, workspace)
    managed = _managed_task(repo, managed_project_id, managed_task_id)
    binding = storage.read_doc(managed / "binding.json")
    binding["effective_inputs"] = _effective_inputs(repo, managed_project_id, managed_task_id,
                                                    storage.resolve_workspace(workspace), set())
    path = storage.task_path(workspace, result["runtime_project_id"], result["runtime_task_id"])
    return result["runtime_project_id"], result["runtime_task_id"], path, binding


def _verified_result(workspace, runtime_task, result):
    data = storage.read_doc(result)
    if (data.get("task_id") != runtime_task.name or data.get("status") != "completed"
            or data.get("acceptance", {}).get("verdict") != "pass"):
        raise ValueError("运行时结果未通过真实验收")
    refs = []
    if result == storage.safe_path(runtime_task, "software/latest.json") and data.get("source") == "real":
        archive = storage.safe_path(runtime_task, data.get("archive", ""))
        refs.append(storage.safe_path(archive, "receipt.json"))
        receipt = storage.read_doc(refs[-1])
        files = receipt.get("files")
        if _hash(refs[-1]) != data.get("receipt_sha256") or not isinstance(files, dict) or not files or any(
                _hash(storage.safe_path(archive, name)) != digest for name, digest in files.items()):
            raise ValueError("Python receipt 中的证据哈希不匹配")
        inputs = storage.read_doc(storage.safe_path(archive, "inputs.json"))
    elif result == storage.safe_path(runtime_task, "delivery/latest.json"):
        matrix_path = storage.safe_path(runtime_task, "matrix/latest.json")
        if not matrix_path.is_file() or _hash(matrix_path) != data.get("matrix_sha256"):
            raise ValueError("最终 delivery 未匹配当前 matrix 结果")
        matrix = storage.read_doc(matrix_path)
        if matrix.get("source") != "real" or data.get("review", {}).get("verdict") != "approve":
            raise ValueError("最终 delivery 缺少真实验证或独立审核")
        inputs = matrix["inputs"]
        refs.append(matrix_path)
        for name, item in data.get("evidence", {}).items():
            if isinstance(item, dict) and isinstance(item.get("sha256"), str):
                ref = storage.safe_path(runtime_task, name)
                if _hash(ref) != item["sha256"]:
                    raise ValueError("交付 evidence 哈希不匹配")
                refs.append(ref)
    else:
        raise ValueError("仅接受软件 receipt 或最终 delivery 结果回链")
    if inputs["prompt_sha256"] != _hash(storage.safe_path(runtime_task, "prompt.md")):
        raise ValueError("验收所用 Prompt 已过期")
    return ({"path": result.relative_to(workspace).as_posix(), "sha256": _hash(result),
             "evidence": [{"path": ref.relative_to(workspace).as_posix(), "sha256": _hash(ref)} for ref in refs]},
            inputs["project"])


def _effective_inputs(repo, project_id, task_id, workspace, visiting):
    if task_id in visiting:
        raise ValueError(f"托管依赖成环: {task_id}")
    managed = _managed_task(repo, project_id, task_id)
    definition_path = storage.safe_path(managed, "task.yaml")
    definition = storage.read_doc(definition_path)
    specs = {}
    for file in sorted(storage.safe_path(managed, "spec").rglob("*")):
        relative = file.relative_to(managed).as_posix()
        checked = storage.safe_path(managed, relative)
        if checked.is_file():
            specs[relative] = _hash(checked)
    results = {}
    for dependency in definition.get("depends_on", []):
        dep = _managed_task(repo, project_id, storage._id(dependency))
        path = storage.safe_path(dep, "binding.json")
        if not path.is_file():
            raise ValueError(f"依赖任务尚未绑定: {dependency}")
        binding = storage.read_doc(path)
        linked = binding.get("runtime_result")
        if binding.get("workspace_identity") != _workspace_id(workspace) or not linked:
            raise ValueError(f"依赖任务缺少当前工作区的验收: {dependency}")
        rp, rt = binding["runtime"]["project_id"], binding["runtime"]["task_id"]
        runtime = storage.task_path(workspace, rp, rt)
        actual, frozen_project = _verified_result(workspace, runtime, storage.safe_path(workspace, linked["path"]))
        current_inputs = _effective_inputs(repo, project_id, dependency, workspace, visiting | {task_id})
        if (actual != linked or frozen_project.get("managed_inputs") != current_inputs
                or _hash(_prompt_path(dep)) != _hash(storage.safe_path(runtime, "prompt.md"))):
            raise ValueError(f"依赖任务的输入或验收证据已变化: {dependency}")
        results[dependency] = actual["sha256"]
    return {"definition_sha256": _hash(definition_path), "specifications": specs, "dependency_results": results}


def link_runtime_result(repo, managed_project_id, managed_task_id, workspace, result_path, *,
                        lease_owner: str | None = None, lease_token: str | None = None) -> dict:
    """核验并记录当前运行时验收和证据引用；持任务锁与项目租约锁原位校验租约有效性与输入未漂移。"""
    managed = _managed_task(repo, managed_project_id, managed_task_id)
    workspace = storage.resolve_workspace(workspace)
    repo_path = Path(repo).expanduser().resolve(strict=True)
    with ExitStack() as stack:
        stack.enter_context(storage.task_lock(managed))
        if lease_owner is not None or lease_token is not None:
            from . import scheduler
            stack.enter_context(storage.file_lock_retry(
                scheduler._claim_lock_path(repo_path, managed_project_id, workspace, create=True),
            ))
            fence = scheduler.verify_claim_fence(
                repo_path, managed_project_id, managed_task_id,
                actor=lease_owner or "",
                lease_token=lease_token,
                require_active_if_claimed=True,
                workspace=workspace,
                _already_locked=True,
            )
            if not fence["allowed"]:
                raise ValueError(fence["reason"] or "任务租约已失效，拒绝回链运行时结果")
        path = storage.safe_path(managed, "binding.json")
        binding = storage.read_doc(path)
        if binding.get("workspace_identity") != _workspace_id(workspace):
            raise ValueError("绑定指向不同的运行时工作区")
        runtime = storage.task_path(workspace, binding["runtime"]["project_id"], binding["runtime"]["task_id"])
        result, frozen_project = _verified_result(workspace, runtime, Path(result_path).resolve(strict=True))
        inputs = _effective_inputs(repo, managed_project_id, managed_task_id, workspace, set())
        if (frozen_project.get("managed_inputs") != inputs
                or _hash(_prompt_path(managed)) != _hash(storage.safe_path(runtime, "prompt.md"))):
            raise ValueError("托管需求、规范或依赖已变化，需重新验收")
        binding["runtime_result"] = result
        storage.write_doc(path, binding)
        return result
