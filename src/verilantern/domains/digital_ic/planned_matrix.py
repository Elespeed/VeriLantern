"""将完整性已验证的本地规划转换为验证矩阵。"""

import hashlib
import json

from ...core.storage import read_doc, safe_path
from .matrix import _ordered


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def matrix_from_planning(task, project):
    """读取已批准且归档未变的规划，返回矩阵及其提示词摘要。"""
    latest = read_doc(safe_path(task, "planning/latest.json"))
    if latest.get("status") != "planned" or latest.get("task_id") != task.name:
        raise ValueError("没有与当前任务匹配的已批准规划")
    prompt_bytes = safe_path(task, "prompt.md").read_bytes()
    prompt_sha = _sha256(prompt_bytes)
    scope_sha = _sha256(json.dumps(project, sort_keys=True).encode())
    if latest.get("prompt_sha256") != prompt_sha or latest.get("scope_sha256") != scope_sha:
        raise ValueError("规划提示词或工程授权范围已变化")

    archive = latest.get("archive")
    if not isinstance(archive, str):
        raise ValueError("规划缺少归档路径")
    docs = {}
    for name in ("task.yaml", "plan.yaml", "inventory.yaml"):
        expected = latest.get("documents", {}).get(name)
        path = safe_path(task, f"{archive}/{name}")
        content = path.read_bytes()
        if not isinstance(expected, str) or _sha256(content) != expected:
            raise ValueError("已归档的规划文件发生变化")
        docs[name] = read_doc(path)
    if "prompt.md" in latest.get("documents", {}):
        archived_prompt = safe_path(task, f"{archive}/prompt.md").read_bytes()
        if _sha256(archived_prompt) != prompt_sha or latest["documents"]["prompt.md"] != prompt_sha:
            raise ValueError("已归档的 Prompt 发生变化")

    approved, plan, inventory = docs["task.yaml"], docs["plan.yaml"], docs["inventory.yaml"]
    if (approved.get("id") != task.name or approved.get("project_id") != project.get("id")
            or approved.get("domain") != "digital_ic"
            or approved.get("inputs", {}).get("sha256") != prompt_sha
            or plan.get("task_id") != task.name or plan.get("revision") != latest.get("revision")
            or inventory.get("project_id") != project.get("id")):
        raise ValueError("归档规划与当前任务、工程或提示词不匹配")

    targets = {}
    environments = {}
    for environment in inventory.get("resources", []):
        if isinstance(environment, dict):
            environments[environment.get("id")] = environment
            for target in environment.get("targets", []):
                if isinstance(target, dict):
                    targets[target.get("id")] = (environment, target)

    verification = approved.get("domain_config", {}).get("verification", {})
    stages = verification.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValueError("批准的规划没有验证阶段")
    if any(not isinstance(item, dict) for item in stages):
        raise ValueError("批准的验证阶段格式无效")
    stage_ids = [item.get("id") for item in stages]
    if (any(not isinstance(value, str) or not value for value in stage_ids)
            or len(stage_ids) != len(set(stage_ids))):
        raise ValueError("批准的验证阶段 ID 缺失或重复")
    for item in stages:
        dependencies = item.get("depends_on", [])
        if not isinstance(dependencies, list) or any(dep not in stage_ids for dep in dependencies):
            raise ValueError("批准的验证阶段引用了未知依赖 ID")
    required = [item for item in stages if item.get("required") is True]
    if not required:
        raise ValueError("规划中没有必需验证阶段")
    id_map = {item["id"]: ("evaluation" if index == 0 else item["id"])
              for index, item in enumerate(required)}
    if any(mapped == "regression" for mapped in id_map.values()):
        raise ValueError("规划阶段 ID 与保留阶段 ID 冲突")
    matrix_stages = []
    all_cases = []
    for index, planned in enumerate(required):
        env = environments.get(planned.get("environment_id"))
        if (env is None or env.get("kind") != "verification_environment"
                or env.get("method") != planned.get("method")
                or planned.get("simulator") not in env.get("supported_simulators", [])):
            raise ValueError("批准的验证阶段与注册环境不匹配")
        if planned.get("simulator") != "verilator":
            raise ValueError("规划阶段使用了当前未支持的仿真器")
        case_rows = []
        ids = planned.get("target_ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError("批准的验证阶段缺少目标")
        for target_id in ids:
            registered = targets.get(target_id)
            if registered is None or registered[0] is not env:
                raise ValueError("批准的目标不属于指定的注册环境")
            _, target = registered
            if target.get("mode") != "simulation" or not isinstance(target.get("config"), str):
                raise ValueError("批准的目标没有有效仿真配置")
            seed = target.get("seed")
            # P3 inventory 未提供 seed 时固定使用 1，确保矩阵满足正整数 seed 契约。
            if seed is None:
                seed = 1
            if type(seed) is not int or not 0 < seed < 2**31:
                raise ValueError("注册目标 seed 必须为正整数")
            case = {"id": target_id, "target": target.get("target"),
                    "config": target["config"], "seeds": [seed]}
            case_rows.append(case)
            all_cases.append(case)
        dependencies = planned.get("depends_on", [])
        if any(dep not in id_map for dep in dependencies):
            raise ValueError("必需验证阶段依赖非必需阶段")
        matrix_stages.append({"id": id_map[planned["id"]], "simulator": planned["simulator"],
                              "required": True,
                              "depends_on": [id_map[dep] for dep in dependencies], "cases": case_rows})
    # Regression 汇总全部已选目标；目标 ID 全局稳定且不可重复，以保持矩阵用例 ID 唯一。
    if len({case["id"] for case in all_cases}) != len(all_cases):
        raise ValueError("多个规划阶段选择了重复目标，无法构造唯一回归用例")
    parented = {dep for stage in matrix_stages for dep in stage["depends_on"]}
    leaves = [stage["id"] for stage in matrix_stages if stage["id"] not in parented]
    matrix_stages.append({"id": "regression", "simulator": "verilator", "required": True,
                          "depends_on": leaves, "cases": all_cases})
    matrix = {"schema_version": 1, "stages": matrix_stages}
    _ordered(matrix)
    return matrix, prompt_sha
