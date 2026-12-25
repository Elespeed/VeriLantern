"""记录延期的回归范围，按冻结候选规划并行批次。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import lifecycle, paths, storage, verification


_STATUSES = ("pending", "scheduled", "completed", "superseded")
_RISKS = ("low", "medium", "high")


def _path(repo_root) -> Path:
    repo = Path(repo_root).expanduser().resolve(strict=True)
    return storage.safe_path(repo, paths.read_relative(repo, ".elantio/local/managed/regression-backlog.json"))


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    doc = storage.read_doc(path)
    if doc.get("schema_version") != 1 or not isinstance(doc.get("items"), list):
        raise ValueError("回归积压文件格式无效")
    return doc["items"]


def _save(path: Path, items: list[dict]) -> None:
    storage.write_doc(path, {"schema_version": 1, "items": sorted(items, key=lambda item: item["item_id"])})


def _text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须为非空文本")
    return value.strip()


def _entries(values, field: str) -> list[str]:
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError(f"{field} 必须为非空列表")
    entries = sorted({_text(value, field).replace(chr(92), "/") for value in values})
    if not entries:
        raise ValueError(f"{field} 必须为非空列表")
    return entries


def _pinned_sha(repo: Path, commit: str) -> str:
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("必须提供完整候选提交 SHA")
    if lifecycle._git_run(repo, "rev-parse", "--verify", f"{commit}^{{commit}}") != (0, commit):
        raise ValueError(f"候选提交不存在: {commit}")
    return commit


def record_backlog_item(
    repo_root, *, affected_modules, test_targets, source_task: str, candidate_commit: str,
    software_version: str, rationale: str, risk_level: str = "medium",
) -> dict:
    """登记未执行的测试，并合并同一候选上存在共同模块的待办。"""
    repo = Path(repo_root).expanduser().resolve(strict=True)
    paths.require_writable(repo)
    path = _path(repo)
    commit = _pinned_sha(repo, candidate_commit)
    modules = set(_entries(affected_modules, "affected_modules"))
    targets = set(_entries(test_targets, "test_targets"))
    sources = {_text(source_task, "source_task")}
    version = _text(software_version, "software_version")
    rationales = {_text(rationale, "rationale")}
    if risk_level not in _RISKS:
        raise ValueError(f"无效风险等级: {risk_level}")

    path.parent.mkdir(parents=True, exist_ok=True)
    with storage.file_lock_retry(storage.safe_path(path.parent, ".vl-regression-backlog.lock")):
        items = _read(path)
        matches = []
        while True:
            new = [item for item in items if item not in matches and item["candidate_commit"] == commit
                   and item["software_version"] == version and item["status"] in ("pending", "scheduled")
                   and modules.intersection(item["affected_modules"])]
            if not new:
                break
            for item in new:
                modules.update(item["affected_modules"])
                targets.update(item["test_targets"])
                sources.update(item["source_tasks"])
                rationales.update(item.get("rationales", [item["rationale"]]))
                risk_level = max(risk_level, item["risk_level"], key=_RISKS.index)
            matches.extend(new)
        prior = min(matches, key=lambda item: (item["created_at"], item["item_id"]), default=None)
        now = verification._now_utc().isoformat()
        identity = json.dumps([commit, version, sorted(modules)], ensure_ascii=False)
        item_id = "regression-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        # 已关闭记录保留历史引用，同一范围的新延期使用下一个序号。
        used_ids = {item["item_id"] for item in items}
        new_id = item_id
        suffix = 1
        while new_id in used_ids:
            suffix += 1
            new_id = f"{item_id}-{suffix}"
        result = {
            "item_id": prior["item_id"] if prior else new_id,
            "affected_modules": sorted(modules), "test_targets": sorted(targets),
            "source_task": prior["source_task"] if prior else source_task.strip(), "source_tasks": sorted(sources),
            "candidate_commit": commit, "software_version": version,
            "rationale": " / ".join(sorted(rationales)), "rationales": sorted(rationales), "risk_level": risk_level,
            "status": "pending", "created_at": prior["created_at"] if prior else now, "updated_at": now,
        }
        if len(matches) == 1 and all(prior[key] == value for key, value in result.items()
                                     if key not in {"updated_at", "status"}):
            return prior
        for item in matches:
            if item is not prior:
                item.update(status="superseded", superseded_by=result["item_id"], updated_at=now)
        _save(path, [item for item in items if item is not prior] + [result])
        return result


def list_backlog_items(repo_root, *, status: str | None = None, candidate_commit: str | None = None) -> list[dict]:
    if status is not None and status not in _STATUSES:
        raise ValueError(f"无效回归积压状态: {status}")
    return [
        item for item in _read(_path(repo_root))
        if (status is None or item["status"] == status)
        and (candidate_commit is None or item["candidate_commit"] == candidate_commit)
    ]


def summarize_backlog(repo_root, *, source_tasks: set[str]) -> dict:
    items = [item for item in list_backlog_items(repo_root) if source_tasks.intersection(item["source_tasks"])]
    return {"total": len(items), **{status: sum(item["status"] == status for item in items) for status in _STATUSES}}


def _overlap(left, right, *, separator: str) -> bool:
    return any(
        a == b or a.startswith(b + separator) or b.startswith(a + separator)
        for a in left for b in right
    )


def plan_regression_batch(repo_root, *, pinned_commit: str) -> dict:
    """按模块与测试文件冲突贪心分组。同一组可在独立工作区并行执行。"""
    repo = Path(repo_root).expanduser().resolve(strict=True)
    commit = _pinned_sha(repo, pinned_commit)
    groups: list[list[dict]] = []
    resources: list[tuple[set[str], set[str]]] = []
    for item in list_backlog_items(repo, candidate_commit=commit):
        if item["status"] not in ("pending", "scheduled"):
            continue
        modules = {value.lower().rstrip("/").replace(".", "/") for value in item["affected_modules"]}
        targets = {value.lower().split("::", 1)[0].rstrip("/") for value in item["test_targets"]}
        for group, (group_modules, group_targets) in zip(groups, resources, strict=True):
            if not (_overlap(modules, group_modules, separator="/") or
                    _overlap(targets, group_targets, separator="/")):
                group.append(item)
                group_modules.update(modules)
                group_targets.update(targets)
                break
        else:
            groups.append([item])
            resources.append((modules, targets))
    return {"pinned_commit": commit, "parallel_groups": groups}


def mark_backlog_resolved(repo_root, item_id: str, *, receipt_path: Path | str) -> dict:
    """只用同一候选提交上通过的受控、隔离 L3 回执关闭待办。"""
    repo = Path(repo_root).expanduser().resolve(strict=True)
    paths.require_writable(repo)
    path = _path(repo)
    if not path.is_file():
        raise ValueError(f"回归积压条目不存在: {item_id}")
    with storage.file_lock_retry(storage.safe_path(path.parent, ".vl-regression-backlog.lock")):
        items = _read(path)
        item = next((entry for entry in items if entry["item_id"] == item_id), None)
        if item is None or item["status"] == "superseded":
            raise ValueError(f"回归积压条目不存在或已被替代: {item_id}")
        receipt = verification.verify_execution_receipt(repo, receipt_path, require_isolated=True)
        if (receipt["tier"] != "L3_full" or receipt["candidate_commit"] != item["candidate_commit"]
                or not receipt["passed"] or verification.verification_failed(receipt)):
            raise ValueError("需要与待办候选提交一致且通过的受控 L3 回执")
        reference = {"path": receipt["receipt_path"], "sha256": receipt["receipt_sha256"]}
        if item["status"] == "completed":
            if item["resolution_receipt"] != reference:
                raise ValueError("已完成条目绑定了其他 L3 回执")
            return item
        item.update(status="completed", resolution_receipt=reference, updated_at=verification._now_utc().isoformat())
        _save(path, items)
        return item
