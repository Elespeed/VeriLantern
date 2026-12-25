"""在同一 Git 版本上运行有依赖的多阶段验证矩阵。"""

import os
import shutil
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from uuid import uuid4

from ...core.git_manager import assert_clean, create_integration, revision
from ...core.storage import _id, read_doc, repo_lock, safe_path, task_lock, write_doc
from ...runner import _version
from .registered_command import run_registered
from .verilator import _external_snapshot, _sha, evaluate_locked


def _ordered(matrix):
    if set(matrix) != {"schema_version", "stages"} or type(matrix["schema_version"]) is not int or matrix["schema_version"] != 1:
        raise ValueError("验证矩阵版本或字段无效")
    stages = matrix["stages"]
    if not isinstance(stages, list) or not stages:
        raise ValueError("验证矩阵必须包含至少一个阶段")
    ids = {}
    graph = TopologicalSorter()
    for stage in stages:
        if not isinstance(stage, dict) or set(stage) != {"id", "simulator", "required", "depends_on", "cases"}:
            raise ValueError("验证阶段字段无效")
        key = _id(stage["id"])
        simulator = stage["simulator"]
        if key in ids or simulator not in ("verilator", "modelsim", "questa", "vcs"):
            raise ValueError("阶段 ID 重复或工具未注册")
        if type(stage["required"]) is not bool or not isinstance(stage["depends_on"], list):
            raise ValueError("阶段 required 或依赖列表无效")
        dependencies = list(map(_id, stage["depends_on"]))
        if len(dependencies) != len(set(dependencies)):
            raise ValueError("阶段依赖重复")
        if not isinstance(stage["cases"], list) or not stage["cases"]:
            raise ValueError("阶段必须绑定非空用例集")
        identifiers = set()
        for case in stage["cases"]:
            field = "config" if simulator == "verilator" else "registration"
            fields = {"id", "target", "seeds", field}
            if (not isinstance(case, dict) or not fields <= case.keys()
                    or case.keys() - fields - ({"uvm_test"} if simulator != "verilator" else set())):
                raise ValueError("用例字段不匹配所声明工具")
            if "uvm_test" in case:
                _id(case["uvm_test"])
            case_id = _id(case["id"])
            if case_id in identifiers or not isinstance(case[field], str) or not case[field]:
                raise ValueError("用例 ID 或配置无效")
            _id(case["target"])
            seeds = case["seeds"]
            if (not isinstance(seeds, list) or not seeds
                    or any(type(seed) is not int or not 0 < seed < 2**31 for seed in seeds)
                    or len(seeds) != len(set(seeds))):
                raise ValueError("用例 seed 必须为唯一的正整数")
            identifiers.add(case_id)
        graph.add(key, *dependencies)
        ids[key] = stage
    try:
        order = list(graph.static_order())
    except CycleError as error:
        raise ValueError("验证矩阵的阶段依赖成环") from error
    if set(order) != set(ids) or not any(stage["required"] for stage in stages):
        raise ValueError("阶段引用不存在或缺少必需阶段")
    return [ids[key] for key in order]


def _inputs(workspace, project, matrix, snapshot, executable, external_read):
    binary = shutil.which(executable)
    registration = safe_path(workspace, "config/simulators.yaml")
    return {
        "snapshot": snapshot, "matrix": matrix, "project": project,
        "verilator": {"sha256": _sha(Path(binary).resolve()), "version": _version(binary, workspace)}
        if binary else None,
        "uvm_home": os.environ.get("UVM_HOME"),
        "registration": _sha(registration) if registration.exists() else None,
        "external": [_external_snapshot(Path(path).resolve(strict=True)) for path in external_read],
    }


def _reuse(task, stage, row, snapshot):
    if row.get("verdict") != "pass" or stage["simulator"] != "verilator":
        return False
    expected = {(case["id"], case["target"], seed): case["config"]
                for case in stage["cases"] for seed in case["seeds"]}
    recorded = {(run["case"], run["target"], run["seed"]) for run in row["runs"]}
    if recorded != expected.keys() or len(recorded) != len(row["runs"]):
        return False
    try:
        for run in row["runs"]:
            path = safe_path(task, run["manifest"])
            manifest = read_doc(path)
            if (not run.get("manifest_sha256") or _sha(path) != run["manifest_sha256"]
                    or manifest["source"] != "real" or not manifest["simulator_executed"]
                    or manifest["task_id"] != task.name or manifest["target"] != run["target"]
                    or manifest["config"] != expected[run["case"], run["target"], run["seed"]]
                    or manifest["seed"] != run["seed"] or manifest["run_id"] != path.parent.name
                    or any(manifest["snapshot"].get(key) != value for key, value in snapshot.items())
                    or manifest["verdict"] != "pass"
                    or any(_sha(safe_path(task, name)) != checksum for name, checksum in manifest["files"].items())):
                return False
    except (KeyError, ValueError, OSError):
        return False
    return True


def cancel_matrix(task):
    latest = read_doc(safe_path(task, "matrix/latest.json"))
    if latest.get("status") != "running":
        raise ValueError("没有正在运行的验证矩阵")
    directory = safe_path(task, latest["result"]).parent
    flag = safe_path(directory, "cancel.json")
    write_doc(flag, {"schema_version": 1, "cancel_requested": True})
    return {"schema_version": 1, "status": "cancellation_requested", "result": latest["result"]}


def run_matrix(workspace, task, project, matrix, *, executable, external_read=(), trusted_local=False,
               resume=False, from_stage=None, expected_prompt_sha=None, expected_base=None,
               incremental=False):
    stages = _ordered(matrix)
    if not trusted_local:
        raise ValueError("验证矩阵需要显式授权 trusted-local")
    with task_lock(task), repo_lock(project):
        tree = create_integration(workspace, project, task.name)
        assert_clean(tree)
        snapshot = revision(tree)
        if expected_base is not None and snapshot["commit"] != expected_base:
            raise ValueError("已规划目标所属的 Git 基线与当前任务分支不同")
        latest = safe_path(task, "matrix/latest.json")
        previous = read_doc(latest) if (resume or from_stage) and latest.exists() else {}
        if from_stage is not None and from_stage not in {stage["id"] for stage in stages}:
            raise ValueError("起始阶段不在验证矩阵中")
        inputs = _inputs(workspace, project, matrix, snapshot, executable, external_read)
        inputs["prompt_sha256"] = _sha(safe_path(task, "prompt.md"))
        if expected_prompt_sha is not None and inputs["prompt_sha256"] != expected_prompt_sha:
            raise ValueError("验证矩阵绑定的 Prompt 已变化")
        if incremental and (expected_prompt_sha is None or expected_base is None):
            raise ValueError("增量验证需要绑定已校验的规划和 Git 基线")
        old_inputs = previous.get("inputs", {})
        if previous and old_inputs.get("prompt_sha256") != inputs["prompt_sha256"] and not incremental:
            raise ValueError("任务目标发生变化，请显式确认矩阵后重新执行 task verify")
        old_rows = previous.get("stages", {}) if old_inputs == inputs else {}
        if incremental and previous:
            # 仅对注册定义、环境和上游证据未变的节点复用工具结果。
            effective = {key: value for key, value in inputs.items() if key not in {"matrix", "prompt_sha256"}}
            if all(old_inputs.get(key) == value for key, value in effective.items()):
                old_stages = {stage["id"]: stage for stage in _ordered(old_inputs["matrix"])}
                old_rows = {stage["id"]: previous["stages"][stage["id"]] for stage in stages
                            if old_stages.get(stage["id"]) == stage and stage["id"] in previous["stages"]}
            if (not from_stage and old_inputs == inputs and previous["status"] == "pass"
                    and len(old_rows) == len(stages)
                    and all(_reuse(task, stage, old_rows[stage["id"]], snapshot) for stage in stages)
                    and read_doc(safe_path(task, previous["result"])) == previous):
                return previous
        invalidated = {from_stage} if from_stage else set()
        out = safe_path(task, f"matrix/{uuid4().hex}")
        out.mkdir(parents=True)
        result_path = out / "result.json"
        result = {"schema_version": 1, "task_id": task.name, "source": "real", "snapshot": snapshot,
                  "status": "running", "acceptance": "unknown", "stages": {},
                  "inputs": inputs,
                  "result": result_path.relative_to(task).as_posix()}
        def persist():
            write_doc(result_path, result)
            write_doc(latest, result)

        marker = safe_path(out, "cancel.json")
        write_doc(out / "matrix.yaml", matrix)
        persist()
        required = []
        for stage in stages:
            key = stage["id"]
            row = {"required": stage["required"], "simulator": stage["simulator"], "runs": []}
            result["stages"][key] = row
            ready = all(result["stages"][dep]["verdict"] == "pass" for dep in stage["depends_on"])
            if invalidated.intersection(stage["depends_on"]):
                invalidated.add(key)
            if ready and key not in invalidated and key in old_rows and _reuse(task, stage, old_rows[key], snapshot):
                row.update(old_rows[key], reused=True)
            elif ready:
                invalidated.add(key)
                for case in stage["cases"]:
                    for seed in case["seeds"]:
                        if marker.exists():
                            break
                        _run_case(workspace, task, project, out, tree, snapshot, stage, case,
                                  seed, executable, external_read, row, marker.exists)
                        persist()
                row["verdict"] = _verdict(run["verdict"] for run in row["runs"])
            else:
                row.update(verdict="blocked", reason="依赖阶段未通过")
            if stage["required"]:
                required.append(row["verdict"])
            if marker.exists():
                row["verdict"] = "blocked"
                result["status"] = "interrupted"
                persist()
                return result
            persist()
        result["status"] = _verdict(required)
        persist()
        return result


def _verdict(values):
    verdicts = set(values)
    if "fail" in verdicts:
        return "fail"
    if "blocked" in verdicts:
        return "blocked"
    if verdicts == {"pass"}:
        return "pass"
    return "unknown"


def _run_case(workspace, task, project, out, tree, snapshot, stage, case, seed, executable,
              external_read, row, cancelled):
    record = {"case": case["id"], "target": case["target"], "seed": seed}
    try:
        assert_clean(tree)
        if revision(tree) != snapshot:
            raise ValueError("验证矩阵绑定的提交已变化")
        if stage["simulator"] == "verilator":
            result = evaluate_locked(workspace, task, project, case["config"], case["target"], executable,
                                     external_read=external_read, seed=seed, cancelled=cancelled)
            record["manifest"] = result["manifest"]
        else:
            evidence = safe_path(out, f"{stage['id']}/{case['id']}/{seed}")
            result = run_registered(workspace, tree, evidence, case["registration"],
                                    simulator=stage["simulator"], read_scopes=project["scope"]["read"],
                                    target=case["target"], seed=seed, uvm_test=case.get("uvm_test"),
                                    trusted_local=True)
            record["manifest"] = (evidence / "manifest.json").relative_to(task).as_posix()
        record["manifest_sha256"] = _sha(safe_path(task, record["manifest"]))
        assert_clean(tree)
        if revision(tree) != snapshot:
            raise ValueError("运行前后的提交不一致")
        record.update(verdict=result["verdict"], reason=result.get("reason"))
    except (ValueError, OSError) as error:
        record.update(verdict="blocked", reason=str(error))
    row["runs"].append(record)
