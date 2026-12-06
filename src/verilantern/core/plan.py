"""离线工作流的规划与协议校验。"""

import hashlib
import re
from graphlib import CycleError, TopologicalSorter
from typing import NamedTuple


class Handler(NamedTuple):
    node_id: str
    role: str
    stage: str
    dependencies: tuple[str, ...]
    gate: str


WORKFLOW = "fixture.prompt_review"
_HANDLERS = {
    "fixture.intake": Handler("intake", "planning", "planning", (), "mock_intake_artifact"),
    "fixture.review": Handler("review", "review", "acceptance", ("intake",), "mock_review_artifact"),
}
_POLICY = {
    "allow_implementation_changes": False,
    "allow_test_changes": False,
    "protect_existing_oracles": True,
    "allow_spec_changes": False,
    "auto_integrate": False,
}


def _fields(value, expected, label):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f"{label} fields must be {sorted(expected)}")


def _identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ValueError(f"Invalid {label}")


def _integer(value, minimum, label):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")


def _version(value, label):
    if type(value) is not int or value != 1:
        raise ValueError(f"Unsupported {label} schema_version")


def _string_list(value, label):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    if len(set(value)) != len(value):
        raise ValueError(f"Duplicate {label}")
    return set(value)


def _validate_spec(spec):
    _fields(spec, ("schema_version", "id", "project_id", "domain", "objective", "entry_stage",
                   "summary", "inputs", "acceptance", "policy", "budget", "domain_config"), "TaskSpec")
    _version(spec["schema_version"], "TaskSpec")
    for field in ("id", "project_id", "domain"):
        _identifier(spec[field], field)
    if spec["objective"] != "review" or spec["entry_stage"] != "planning":
        raise ValueError("Unsupported fixture objective or entry stage")
    if not isinstance(spec["summary"], str) or not spec["summary"].strip():
        raise ValueError("A nonempty TaskSpec summary is required")
    if spec["domain_config"] != {}:
        raise ValueError("The fixture accepts no domain execution settings")
    inputs = spec["inputs"]
    _fields(inputs, ("prompt", "references", "sha256"), "inputs")
    if inputs["prompt"] != "prompt.md" or inputs["references"] != []:
        raise ValueError("Only the task-local prompt.md is a registered fixture input")
    if not isinstance(inputs["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", inputs["sha256"]):
        raise ValueError("Invalid prompt SHA-256")
    _fields(spec["policy"], _POLICY, "policy")
    if any(spec["policy"][key] is not allowed for key, allowed in _POLICY.items()):
        raise ValueError("Fixture policy cannot grant writes or integration")
    _fields(spec["acceptance"], ("required_gates",), "acceptance")
    required = _string_list(spec["acceptance"]["required_gates"], "required_gates")
    if required != {handler.gate for handler in _HANDLERS.values()}:
        raise ValueError("Fixture acceptance requires all registered gates")
    limits = {"max_refinement_attempts": 0, "max_no_progress_attempts": 0,
              "max_agent_calls": 1, "max_wall_seconds": 1}
    _fields(spec["budget"], limits, "budget")
    for field, minimum in limits.items():
        _integer(spec["budget"][field], minimum, field)


def bootstrap(project: dict, task_id: str, prompt: str, revision: int) -> tuple[dict, dict]:
    """用真实输入构造可执行的模拟流程，保留原始提示的内容指纹。"""
    if not isinstance(project, dict):
        raise ValueError("Invalid project")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("A nonempty prompt is required")
    nodes = []
    for handler, (node_id, role, stage, dependencies, gate) in _HANDLERS.items():
        nodes.append({
            "id": node_id, "role": role, "stage": stage, "handler": handler,
            "depends_on": list(dependencies), "gates": [gate],
        })
    spec = {
        "schema_version": 1,
        "id": task_id,
        "project_id": project.get("id"),
        "domain": project.get("domain"),
        "objective": "review",
        "entry_stage": "planning",
        "summary": "在离线模拟后端记录并复核任务输入",
        "inputs": {"prompt": "prompt.md", "references": [],
                   "sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()},
        "acceptance": {"required_gates": [node["gates"][0] for node in nodes]},
        "policy": dict(_POLICY),
        "budget": {"max_agent_calls": len(nodes), "max_wall_seconds": 120,
                   "max_refinement_attempts": 0, "max_no_progress_attempts": 0},
        "domain_config": {},
    }
    plan = {"schema_version": 1, "task_id": task_id, "revision": revision,
            "workflow_id": WORKFLOW, "nodes": nodes}
    validate_plan(spec, plan)
    return spec, plan


def validate_plan(spec: dict, plan: dict) -> list[dict]:
    """校验完整协议与注册约束，以依赖顺序返回所有节点。"""
    _validate_spec(spec)
    _fields(plan, ("schema_version", "task_id", "revision", "workflow_id", "nodes"), "Plan")
    _version(plan["schema_version"], "Plan")
    _integer(plan["revision"], 1, "plan revision")
    if plan["workflow_id"] != WORKFLOW or plan["task_id"] != spec["id"]:
        raise ValueError("Plan task or registered workflow mismatch")
    if not isinstance(plan["nodes"], list):
        raise ValueError("Plan nodes must be a list")
    by_id = {}
    graph = TopologicalSorter()
    for node in plan["nodes"]:
        _fields(node, ("id", "role", "stage", "handler", "depends_on", "gates"), "node")
        node_id = node["id"]
        _identifier(node_id, "node id")
        if node_id in by_id:
            raise ValueError(f"Duplicate node {node_id}")
        deps = _string_list(node["depends_on"], "dependencies")
        gates = _string_list(node["gates"], "node gates")
        handler = node["handler"]
        if not isinstance(handler, str) or handler not in _HANDLERS:
            raise ValueError("Unregistered fixture handler")
        expected_id, role, stage, _, gate = _HANDLERS[handler]
        if (node_id, node["role"], node["stage"]) != (expected_id, role, stage):
            raise ValueError("Node does not match its registered role and stage")
        if gates != {gate}:
            raise ValueError(f"Invalid gates for {node_id}")
        graph.add(node_id, *deps)
        by_id[node_id] = node
    if set(by_id) != {handler.node_id for handler in _HANDLERS.values()}:
        raise ValueError("Plan must include every registered fixture node")
    try:
        order = list(graph.static_order())
    except CycleError as error:
        raise ValueError("Plan contains a dependency cycle") from error
    if set(order) != set(by_id):
        raise ValueError("Plan has an unknown dependency")
    for node in by_id.values():
        if set(node["depends_on"]) != set(_HANDLERS[node["handler"]].dependencies):
            raise ValueError(f"Invalid dependencies for {node['id']}")
    return [by_id[node_id] for node_id in order]
