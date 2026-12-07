"""从明确的工程资源生成可审阅的 Codex 验证计划。"""

import hashlib
import json
from importlib.resources import files
from uuid import uuid4

from ...agents.codex import CodexBlockedError, run_prompt
from ...agents.router import default_models, resolve_profile
from ...core.storage import DRAFT_PROMPT, read_doc, safe_path, task_lock, write_doc, write_text
from .discovery import discover


_FIELDS = ("status", "objective", "summary", "target_ids", "clarification")


def _archive_doc(task, previous, name):
    path = safe_path(task, f"{previous['archive']}/{name}")
    if hashlib.sha256(path.read_bytes()).hexdigest() != previous["documents"][name]:
        raise ValueError("已归档的规划文件发生变化")
    return read_doc(path)


def _mandatory_targets(spec):
    verification = spec["domain_config"]["verification"]
    return {target for stage in verification["stages"] if stage["required"]
            for target in stage["target_ids"]}


def _schema():
    return {
        "type": "object", "required": list(_FIELDS), "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["planned", "blocked"]},
            "objective": {"type": "string", "enum": ["verify", "review"]},
            "summary": {"type": "string"},
            "target_ids": {"type": "array", "items": {"type": "string"}},
            "clarification": {"type": "string"},
        },
    }


def _planned(project, task_id, revision, prompt_sha, inventory, proposal):
    if not isinstance(proposal, dict) or set(proposal) != set(_FIELDS):
        raise ValueError("Codex 规划字段不符合协议")
    status, objective, summary, chosen, clarification = (proposal[k] for k in _FIELDS)
    if (status not in ("planned", "blocked") or objective not in ("verify", "review")
            or not isinstance(summary, str) or not isinstance(clarification, str)
            or not isinstance(chosen, list) or any(not isinstance(item, str) for item in chosen)):
        raise ValueError("Codex 规划值不符合协议")
    if status == "blocked":
        if not clarification.strip() or chosen:
            raise ValueError("阻塞的规划需要澄清问题")
        raise CodexBlockedError(clarification)
    if not summary.strip() or not chosen or len(chosen) != len(set(chosen)) or clarification.strip():
        raise ValueError("规划必须具有明确目标、摘要和有效的非空测试集")
    stages = []
    for node in inventory["resources"]:
        actual = [target["id"] for target in node["targets"] if target["id"] in chosen]
        if not actual:
            continue
        if node["kind"] != "verification_environment" or node["method"] not in ("sv_tb", "uvm"):
            raise ValueError("目标需要绑定已有仿真环境")
        if "verilator" not in node["supported_simulators"]:
            raise ValueError("P3 规划只支持明确声明 Verilator 的环境")
        stages.append({
            "id": f"stage-{len(stages) + 1}", "method": node["method"], "strategy": "reuse",
            "environment_id": node["id"], "simulator": "verilator", "target_ids": actual,
            "required": True,
        })
    if {item for stage in stages for item in stage["target_ids"]} != set(chosen):
        raise ValueError("规划引用了未发现或未授权的工程目标")
    gates = ("required_evaluation", "regression", "independent_review")
    spec = {
        "schema_version": 1, "id": task_id, "project_id": project["id"], "domain": "digital_ic",
        "objective": objective, "entry_stage": "evaluation", "summary": summary,
        "inputs": {"prompt": "prompt.md", "sha256": prompt_sha, "references": []},
        "acceptance": {"required_gates": list(gates)},
        "policy": {"allow_implementation_changes": False, "allow_test_changes": False,
                   "protect_existing_oracles": True, "allow_spec_changes": False,
                   "auto_integrate": False},
        "budget": {"max_agent_calls": 3, "max_wall_seconds": 900, "max_refinement_attempts": 0,
                   "max_no_progress_attempts": 0},
        "domain_config": {"verification": {"stages": stages}},
    }
    pairs = (("evaluation", "evaluation", None, "ic.evaluate"),
             ("regression", "evaluation", None, "ic.regression"),
             ("review", "acceptance", "review", "ic.review"))
    nodes = [
        {"id": name, "stage": stage, "role": role, "handler": handler,
         "depends_on": [pairs[i - 1][0]] if i else [], "gates": [gates[i]]}
        for i, (name, stage, role, handler) in enumerate(pairs)
    ]
    plan = {
        "schema_version": 1, "task_id": task_id, "revision": revision,
        "workflow_id": "digital_ic.verify", "nodes": nodes,
    }
    return spec, plan


def plan_existing(task, workspace, project, *, trusted_local, executable="codex", replan=False,
                  timeout=120):
    with task_lock(task):
        prompt_path = safe_path(task, "prompt.md")
        prompt_bytes = prompt_path.read_bytes()
        prompt = prompt_bytes.decode("utf-8")
        if not prompt.strip() or prompt.strip() == DRAFT_PROMPT.strip():
            return {"status": "blocked", "reason": "请先填写任务 Prompt"}
        prompt_sha = hashlib.sha256(prompt_bytes).hexdigest()
        settings = safe_path(workspace, "config/models.yaml")
        profile = resolve_profile(read_doc(settings) if settings.exists() else default_models(), "planning")
        skill = files("verilantern").joinpath("resources", "digital_ic", "planning.md").read_text(encoding="utf-8")
        skill_sha = hashlib.sha256(skill.encode()).hexdigest()
        scope_sha = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()
        output = safe_path(task, "planning/latest.json")
        previous = read_doc(output) if output.exists() else {}
        accepted = previous
        if previous.get("status") == "blocked" and previous.get("previous_approved"):
            accepted = read_doc(safe_path(task, previous["previous_approved"]))
        if previous.get("status") == "planned" and not replan:
            if any(previous.get(key) != value for key, value in
                   {"prompt_sha256": prompt_sha, "scope_sha256": scope_sha,
                    "skill_sha256": skill_sha, "profile": profile}.items()):
                raise ValueError("任务目标或规划输入已变化，请显式使用 --replan")
            for name, expected in previous["documents"].items():
                if hashlib.sha256(safe_path(task, f"{previous['archive']}/{name}").read_bytes()).hexdigest() != expected:
                    raise ValueError("已归档的规划文件发生变化")
            return previous
        mandatory = set()
        old_spec = None
        if accepted.get("status") == "planned":
            old_spec = _archive_doc(task, accepted, "task.yaml")
            mandatory = _mandatory_targets(old_spec)
        archive = safe_path(task, f"planning/{uuid4().hex}")
        archive.mkdir(parents=True)
        write_text(archive / "prompt.md", prompt)
        result = {"schema_version": 1, "backend": "codex", "task_id": task.name,
                  "archive": archive.relative_to(task).as_posix(), "prompt_sha256": prompt_sha,
                  "scope_sha256": scope_sha, "skill_sha256": skill_sha, "profile": profile}
        revision = previous.get("revision", 0) + 1
        result["revision"] = revision
        if old_spec is not None:
            result["previous_approved"] = f"{accepted['archive']}/planning.json"
        try:
            inventory = discover(project)
            write_doc(archive / "inventory.yaml", inventory)
            targets = [
                {"environment_id": item["id"], "method": item["method"],
                 "top": item["top"], "simulators": item["supported_simulators"],
                 "targets": [{"id": target["id"], "name": target["target"], "config": target["config"]}
                             for target in item["targets"]]}
                for item in inventory["resources"] if item["kind"] == "verification_environment"
            ]
            if not targets:
                raise CodexBlockedError("授权范围未发现普通或 UVM 仿真目标")
            request = {
                "schema_version": 1, "task_prompt": prompt, "available_targets": targets,
                "acceptance": ["required_evaluation", "regression", "independent_review"],
                "previous_accepted_requirements": old_spec["summary"] if old_spec else None,
                "required_existing_target_ids": sorted(mandatory),
            }
            text = skill + "\n\n" + json.dumps(request, ensure_ascii=False)
            proposal = run_prompt(text, _schema(), archive, profile=profile, executable=executable,
                                  trusted_local=trusted_local, timeout=timeout)
            spec, plan = _planned(project, task.name, revision, prompt_sha, inventory, proposal)
            if not mandatory <= _mandatory_targets(spec):
                raise ValueError("新规划遗漏已有强制验证目标")
            if prompt_path.read_bytes() != prompt_bytes:
                raise ValueError("规划期间任务目标发生变化")
            write_doc(archive / "task.yaml", spec)
            write_doc(archive / "plan.yaml", plan)
            documents = {name: hashlib.sha256((archive / name).read_bytes()).hexdigest()
                         for name in ("task.yaml", "plan.yaml", "inventory.yaml", "prompt.md")}
            result.update(status="planned", execution_status="pending", task=spec, plan=plan,
                          documents=documents)
        except ValueError as error:
            result.update(status="blocked", reason=str(error))
        write_doc(archive / "planning.json", result)
        write_doc(output, result)
        return result
