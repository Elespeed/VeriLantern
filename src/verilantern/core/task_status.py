"""使用运行回执汇总任务生命周期状态。"""

from .storage import read_doc, safe_path


def _record(task, relative):
    path = safe_path(task, relative)
    return read_doc(path) if path.is_file() else None


def runtime_task_status(task, *, revision=None):
    state = _record(task, "state.json") or {"status": "unknown"}
    execution = {"status": state["status"], "source": "state.json"}
    acceptance = state.get("acceptance", {"verdict": "unknown", "gate_ids": []})
    integration = state.get("integration", {"status": "unknown"})
    resources = state.get("resources", {"status": "unrecorded"})
    if safe_path(task, "resources.json").is_file():
        resources = {"status": "registered"}
    software = _software_record(task, revision)
    delivery = _record(task, "delivery/latest.json")
    matrix = _record(task, "matrix/latest.json")
    design = _record(task, "design/status.json")
    planning = _record(task, "planning/latest.json")
    for kind, record, path in (
        ("software", software, "software/latest.json"),
        ("delivery", delivery, "delivery/latest.json"),
        ("matrix", matrix, "matrix/latest.json"),
        ("design", design, "design/status.json"),
        ("planning", planning, "planning/latest.json"),
    ):
        # 通用执行记录优先于单独的规划结果。
        if record and (kind != "planning" or state["status"] == "created"):
            execution = {"status": record["status"], "source": path}
            if record.get("reason"):
                execution["reason"] = record["reason"]
            break
    result = {}
    if design:
        result["design"] = design
    if planning:
        result["codex_planning"] = {key: planning[key] for key in ("status", "revision", "archive")}
    if delivery:
        result["delivery"] = {key: delivery[key] for key in ("status", "integration_status")}
    if software or delivery:
        selected = software or delivery
        acceptance = selected.get("acceptance", acceptance)
        integration = {"status": selected.get("integration_status", "unknown")}
    if software and software.get("status") == "completed":
        acceptance = software["acceptance"]
        integration = {**software.get("integration", {}), "status": software["integration_status"]}
        resources = {"status": "archived" if integration.get("archive_ref") else "evidence_retained"}
    if revision is None and software and safe_path(task, "resources/failed.json").is_file():
        from .resources import failed_archive

        archive = failed_archive(task)
        if archive:
            execution["terminal"] = True
            resources = {"status": "failed_archived", "mode": archive["mode"]}
    if execution["source"] != "state.json":
        path = execution["source"]
        result["runtime"] = {"kind": path.split("/")[0], "record": str(task / path),
                             "reason": execution.get("reason")}
    return {**state, **result, "status": execution["status"], "execution": execution,
            "acceptance": acceptance, "integration": integration, "resources": resources}


def _software_record(task, revision):
    if revision is None and not safe_path(task, "software/latest.json").is_file():
        return None
    from ..domains.software import read_python_result

    return read_python_result(task, revision=revision)


def task_report(task, *, revision=None):
    software = _software_record(task, revision)
    if software:
        record = software
        archive = safe_path(task, record["archive"])
        lines = [f"# {task.name} 验收报告", "", f"- 执行状态 {record['status']}",
                 f"- 验收结论 {record.get('acceptance', {}).get('verdict', 'unknown')}",
                 f"- 集成状态 {record.get('integration_status', 'unknown')}",
                 f"- 归档 {archive}"]
        for field, value in record.get("git", {}).items():
            lines.append(f"- {field} {value}")
        if record.get("reason"):
            lines.append(f"- 原因 {record['reason']}")
        if record["status"] == "completed":
            pytest = read_doc(safe_path(archive, "pytest.json"))
            review = read_doc(safe_path(archive, "review.json"))
            lines.append(f"- pytest 通过用例数 {pytest['passed']}")
            lines.append(f"- 独立审核 {review['verdict']}")
        if record.get("integration", {}).get("archive_ref"):
            lines.append(f"- 长期引用 {record['integration']['archive_ref']}")
        for name in ("pytest.json", "review.json"):
            if (archive / name).is_file():
                lines.append(f"- {name} {archive / name}")
        return "\n".join(lines)
    delivery = _record(task, "delivery/latest.json")
    if delivery:
        if _record(task, delivery["delivery_record"]) != delivery:
            raise ValueError("交付与已归档结果不一致")
        path = delivery["report"]
    else:
        path = "reports/final.md"
    return safe_path(task, path).read_text(encoding="utf-8")
