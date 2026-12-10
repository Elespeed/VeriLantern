"""建立独立审核门禁、版本化交付报告和已验收项目事实。"""

import json
import re
from pathlib import Path
from uuid import uuid4

from ...core.git_manager import assert_clean, create_integration, revision
from ...core.storage import read_doc, repo_lock, safe_path, task_lock, write_doc, write_text
from ...agents.router import resolve_profile
from .matrix import _inputs, _ordered
from .verilator import _sha


def _requirements(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("交付需要独立的需求清单")
    result = {}
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"id", "text"}
                or not isinstance(entry["id"], str) or not re.fullmatch(r"REQ-[0-9]{3,}", entry["id"])
                or not isinstance(entry["text"], str) or not entry["text"].strip()
                or entry["id"] in result):
            raise ValueError("需求 ID 或内容无效")
        result[entry["id"]] = entry["text"]
    return result


def _collect(workspace, task, project, work, matrix_result, executable, external):
    assert_clean(work)
    snapshot = revision(work)
    matrix = matrix_result["inputs"]["matrix"]
    current = _inputs(workspace, project, matrix, snapshot, executable, external)
    current["prompt_sha256"] = _sha(safe_path(task, "prompt.md"))
    if (matrix_result["status"] != "pass" or matrix_result["source"] != "real"
            or matrix_result["inputs"] != current or matrix_result["snapshot"] != snapshot):
        raise ValueError("验收需要当前输入与版本的真实验证矩阵")
    required = [stage for stage in _ordered(matrix) if stage["required"]]
    if not {"evaluation", "regression"} <= {stage["id"] for stage in required}:
        raise ValueError("需要已执行的 evaluation 与 regression 强制阶段")
    evidence = {}
    activities = set()
    for stage in required:
        row = matrix_result["stages"][stage["id"]]
        expected = {(case["id"], case["target"], seed) for case in stage["cases"] for seed in case["seeds"]}
        actual = {(run["case"], run["target"], run["seed"]) for run in row["runs"]}
        if row["verdict"] != "pass" or actual != expected or len(actual) != len(row["runs"]):
            raise ValueError("必需验证矩阵存在未通过或未执行用例")
        for run in row["runs"]:
            reference = run["manifest"]
            manifest_path = safe_path(task, reference)
            manifest = read_doc(manifest_path)
            if (_sha(manifest_path) != run["manifest_sha256"] or manifest["source"] != "real"
                    or manifest["verdict"] != "pass"
                    or (manifest["target"], manifest["seed"]) != (run["target"], run["seed"])):
                raise ValueError("验证证据完整性或输入不匹配")
            if stage["simulator"] == "verilator":
                if (manifest["snapshot"]["commit"] != snapshot["commit"]
                        or manifest["snapshot"]["tree"] != snapshot["tree"]
                        or not manifest["simulator_executed"]):
                    raise ValueError("仿真证据与当前版本不一致")
                if manifest["phase"] == "simulation" and not manifest.get("checks"):
                    raise ValueError("仿真缺少可核查的实际比较次数")
                if manifest["phase"] == "simulation":
                    activities.add(stage["id"])
                root = task
            else:
                root = manifest_path.parent
                for path, digest in manifest["executables"].items():
                    if _sha(Path(path)) != digest:
                        raise ValueError("商业工具可执行文件指纹已变化")
                if not manifest.get("checks"):
                    raise ValueError("商业仿真缺少可核查的实际比较次数")
                activities.add(stage["id"])
            if not manifest.get("files") or any(
                _sha(safe_path(root, name)) != digest for name, digest in manifest["files"].items()
            ):
                raise ValueError("仿真产物哈希不匹配")
            evidence[reference] = {"sha256": run["manifest_sha256"], "stage": stage["id"],
                                   "target": run["target"], "seed": run["seed"],
                                   "checks": manifest.get("checks"), "tool": stage["simulator"]}
    if not {"evaluation", "regression"} <= activities:
        raise ValueError("评价与回归都需要记录真实的测试活动")
    return snapshot, evidence


def _report(task, record):
    review = record.get("review", {})
    lines = [f"# {task.name} 交付报告", "", f"工程验收 {record['acceptance']['verdict']}",
             f"集成状态 {record['integration_status']}", f"说明 {record.get('reason', '')}", "",
             "## 版本与需求", "", f"- 被验证提交 {record['git'].get('verified_commit') or '未确认'}",
             f"- 被验证 tree {record['git'].get('verified_tree') or '未确认'}",
             f"- 集成提交 {record['git'].get('merged_commit') or '未集成'}"]
    lines.extend(f"- {key} {value}" for key, value in record["requirements"].items())
    lines.extend(["", "## 可核查证据", ""])
    for path, item in record.get("evidence", {}).items():
        lines.append(f"- {item['stage']} / {item['target']} / seed {item['seed']} — {path}")
    lines.extend(["", "## 独立审核", "", f"- 结论 {review.get('verdict', '尚未执行')}"])
    for issue in review.get("findings", []):
        lines.append("- " + json.dumps(issue, ensure_ascii=False))
    lines.extend(["", "复现时以对应的 Project 基线和验收记录中的矩阵输入执行 task verify。"])
    write_doc(safe_path(task, record["delivery_record"]), record)
    body = "\n".join(lines) + "\n"
    write_text(safe_path(task, record["report"]), body)
    report = safe_path(task, "reports/final.md")
    report.parent.mkdir(parents=True, exist_ok=True)
    write_text(report, body)
    write_doc(safe_path(task, "result.json"), record)


def _review_evidence(task, references):
    details = {}
    for reference in references:
        manifest = read_doc(safe_path(task, reference))
        item = {"version": manifest["version"], "verdict": manifest["verdict"],
                "checks": manifest.get("checks")}
        if manifest.get("simulator_result"):
            result_path = safe_path(task, manifest["simulator_result"])
            simulator = read_doc(result_path)
            item["diagnostics"] = simulator["diagnostics"][:5]
            log = simulator["artifacts"].get("sim_log")
            if log:
                with safe_path(result_path.parent, log).open(encoding="utf-8", errors="replace") as stream:
                    item["log_excerpt"] = stream.read(2048)
        details[reference] = item
    return details


def _facts(workspace, project, task, result):
    directory = safe_path(workspace, f"projects/{project['id']}/memory")
    path = safe_path(directory, "task-index.json")
    index = read_doc(path) if path.exists() else {"schema_version": 1, "tasks": {}}
    index["tasks"][task.name] = {"integration_status": result["integration_status"],
                                  "verified_commit": result["git"]["verified_commit"],
                                  "merged_commit": result["git"]["merged_commit"]}
    write_doc(path, index)
    if result["acceptance"]["verdict"] != "pass":
        return
    facts = safe_path(directory, "accepted-facts.jsonl")
    raw = facts.read_text(encoding="utf-8") if facts.exists() else ""
    record = {"schema_version": 1, "task_id": task.name,
              "verified_commit": result["git"]["verified_commit"],
              "verified_tree": result["git"]["verified_tree"],
              "source_result": result.get("reviewed_record", result["delivery_record"]),
              "scope": project["scope"]["read"],
              "evidence_refs": list(result["evidence"])}
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    if line not in raw.splitlines():
        write_text(facts, raw + line + "\n")


def deliver(workspace, task, project, requirements, *, executable, external_read=(),
            trusted_local=False, codex="codex", agent_timeout=120):
    from ...agents.review import review, validate_review

    requirements = _requirements(requirements)
    with task_lock(task), repo_lock(project):
        work = create_integration(workspace, project, task.name)
        directory = f"delivery/{uuid4().hex}"
        location = safe_path(task, directory)
        location.mkdir(parents=True)
        result = {
            "schema_version": 1, "task_id": task.name, "status": "blocked", "requirements": requirements,
            "integration_status": "not_ready", "acceptance": {"verdict": "unknown", "gate_ids": []},
            "git": {"base_commit": project["repository"]["base_commit"], "verified_commit": None,
                    "verified_tree": None, "merged_commit": None},
            "delivery_record": f"{directory}/result.json", "report": f"{directory}/final.md",
            "evidence": {}, "external_read": [str(path) for path in external_read],
            "verilator": executable,
        }
        try:
            matrix_path = safe_path(task, "matrix/latest.json")
            matrix = read_doc(matrix_path)
            snapshot, evidence = _collect(workspace, task, project, work, matrix, executable, external_read)
            result.update(evidence=evidence, matrix_sha256=_sha(matrix_path), snapshot=snapshot)
            from ...core.git_manager import _git
            diff = _git(work, "diff", "--no-ext-diff", "--no-textconv",
                        project["repository"]["base_commit"], snapshot["commit"], "--", *project["scope"]["read"])
            if len(diff.encode()) > 65536:
                raise ValueError("审核 diff 超出本次独立会话的最大输入")
            settings = safe_path(workspace, "config/models.yaml")
            request = {"requirement_ids": list(requirements), "allowed_refs": list(evidence),
                       "requirements": requirements, "snapshot": snapshot, "evidence": evidence, "diff": diff,
                       "tool_evidence": _review_evidence(task, evidence),
                       "profile": resolve_profile(read_doc(settings) if settings.exists() else None, "review")}
            candidate = review(request, location, trusted_local=trusted_local, executable=codex,
                               timeout=agent_timeout)
            result["review"] = validate_review(candidate, list(requirements), list(evidence))
            observed, after = _collect(workspace, task, project, work, matrix, executable, external_read)
            if (observed, after) != (snapshot, evidence) or _sha(matrix_path) != result["matrix_sha256"]:
                raise ValueError("审核期间验证输入或证据发生变化")
            if result["review"]["verdict"] == "approve":
                result["git"].update(verified_commit=snapshot["commit"], verified_tree=snapshot["tree"])
                result.update(status="completed", integration_status="ready",
                              acceptance={"verdict": "pass", "gate_ids":
                                          ["required_evaluation", "regression", "independent_review"]})
            elif result["review"]["verdict"] == "reject":
                result.update(status="failed", acceptance={"verdict": "fail", "gate_ids": []})
        except (ValueError, OSError) as error:
            result["reason"] = str(error)
        _report(task, result)
        write_doc(safe_path(task, "delivery/latest.json"), result)
        _facts(workspace, project, task, result)
        return result


def integrate(workspace, task, project):
    from ...core.git_manager import fast_forward_project

    with task_lock(task), repo_lock(project):
        latest = safe_path(task, "delivery/latest.json")
        result = read_doc(latest)
        if result["integration_status"] not in ("ready", "merged") or result["acceptance"]["verdict"] != "pass":
            raise ValueError("只有通过全部验收门禁的结果可以请求集成")
        if read_doc(safe_path(task, result["delivery_record"])) != result:
            raise ValueError("交付与已归档结果不一致")
        matrix_path = safe_path(task, "matrix/latest.json")
        if _sha(matrix_path) != result["matrix_sha256"]:
            raise ValueError("审核使用的验证矩阵已变化")
        work = create_integration(workspace, project, task.name)
        actual, evidence = _collect(workspace, task, project, work, read_doc(matrix_path),
                                    result["verilator"], result["external_read"])
        if actual != result["snapshot"] or evidence != result["evidence"]:
            raise ValueError("集成前置审核证据已失效")
        integrated = fast_forward_project(
            project, verified_commit=actual["commit"], verified_tree=actual["tree"],
            expected_target=project["repository"]["base_commit"], workspace=workspace,
        )
        if integrated["status"] == "merged":
            if result["integration_status"] == "merged" and result["git"]["merged_commit"] == integrated["merged_commit"]:
                return integrated
            archived = result["delivery_record"]
            directory = f"delivery/{uuid4().hex}"
            safe_path(task, directory).mkdir()
            result.update(delivery_record=f"{directory}/result.json", report=f"{directory}/final.md",
                          reviewed_record=archived)
            result["git"]["merged_commit"] = integrated["merged_commit"]
            result["integration_status"] = "merged"
            _report(task, result)
            write_doc(latest, result)
            _facts(workspace, project, task, result)
        return integrated
