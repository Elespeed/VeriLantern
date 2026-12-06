"""在同一 Git 版本上运行有依赖的多阶段验证矩阵。"""

from graphlib import CycleError, TopologicalSorter
from uuid import uuid4

from ...core.git_manager import assert_clean, create_integration, revision
from ...core.storage import _id, repo_lock, safe_path, task_lock, write_doc
from .registered_command import run_registered
from .verilator import evaluate_locked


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
            if not isinstance(case, dict) or set(case) != {"id", "target", "seeds", field}:
                raise ValueError("用例字段不匹配所声明工具")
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


def run_matrix(workspace, task, project, matrix, *, executable, external_read=(), trusted_local=False):
    stages = _ordered(matrix)
    if not trusted_local:
        raise ValueError("验证矩阵需要显式授权 trusted-local")
    with task_lock(task), repo_lock(project):
        tree = create_integration(workspace, project, task.name)
        assert_clean(tree)
        snapshot = revision(tree)
        out = safe_path(task, f"matrix/{uuid4().hex}")
        out.mkdir(parents=True)
        result_path = out / "result.json"
        result = {"schema_version": 1, "task_id": task.name, "source": "real", "snapshot": snapshot,
                  "status": "running", "acceptance": "unknown", "stages": {},
                  "result": result_path.relative_to(task).as_posix()}
        write_doc(out / "matrix.yaml", matrix)
        write_doc(result_path, result)
        required = []
        for stage in stages:
            key = stage["id"]
            row = {"required": stage["required"], "simulator": stage["simulator"], "runs": []}
            result["stages"][key] = row
            ready = all(result["stages"][dep]["verdict"] == "pass" for dep in stage["depends_on"])
            if ready:
                for case in stage["cases"]:
                    for seed in case["seeds"]:
                        _run_case(workspace, task, project, out, tree, snapshot, stage, case,
                                  seed, executable, external_read, row)
                        write_doc(result_path, result)
                row["verdict"] = _verdict(run["verdict"] for run in row["runs"])
            else:
                row.update(verdict="blocked", reason="依赖阶段未通过")
            if stage["required"]:
                required.append(row["verdict"])
            write_doc(result_path, result)
        result["status"] = _verdict(required)
        write_doc(result_path, result)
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
              external_read, row):
    record = {"case": case["id"], "target": case["target"], "seed": seed}
    try:
        assert_clean(tree)
        if revision(tree) != snapshot:
            raise ValueError("验证矩阵绑定的提交已变化")
        if stage["simulator"] == "verilator":
            result = evaluate_locked(workspace, task, project, case["config"], case["target"], executable,
                                     external_read=external_read, seed=seed)
            record["manifest"] = result["manifest"]
        else:
            evidence = safe_path(out, f"{stage['id']}/{case['id']}/{seed}")
            result = run_registered(workspace, tree, evidence, case["registration"],
                                    simulator=stage["simulator"], read_scopes=project["scope"]["read"],
                                    target=case["target"], seed=seed, trusted_local=True)
            record["manifest"] = (evidence / "manifest.json").relative_to(task).as_posix()
        assert_clean(tree)
        if revision(tree) != snapshot:
            raise ValueError("运行前后的提交不一致")
        record.update(verdict=result["verdict"], reason=result.get("reason"))
    except (ValueError, OSError) as error:
        record.update(verdict="blocked", reason=str(error))
    row["runs"].append(record)
