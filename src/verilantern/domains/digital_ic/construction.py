"""建立独立的设计和验证会话输入，并校验待提交产物。"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ...agents.codex import run_prompt
from ...agents.router import resolve_profile
from ...core.storage import read_doc, repo_lock, safe_path, task_lock, write_doc, write_text
from .contract import freeze_contract


def request_role(contract, role, archive, *, model_config=None, executable="codex", trusted_local=False,
                 timeout=120):
    if role == "design":
        instruction = ("按冻结契约实现可综合 RTL。只返回 rtl 源码与实现覆盖的需求 ID。")
    elif role == "verification":
        instruction = (
            "只根据冻结契约构建独立的 SystemVerilog testbench，在执行至少一次实际比较后，"
            "输出一行 VL_CHECKS=<实际比较次数> 和 PASS；比较失败应使用 fatal。"
            "返回 tb 源码及覆盖的需求 ID。"
        )
    else:
        raise ValueError("角色没有源码生成授权")
    instruction += "由引擎为两个产物声明共同的 1ns/1ps 时间尺度。请勿另设 timescale。"
    schema = {
        "type": "object", "additionalProperties": False,
        "required": ["schema_version", "source_text", "requirements"],
        "properties": {
            "schema_version": {"type": "integer", "enum": [1]},
            "source_text": {"type": "string"},
            "requirements": {"type": "array", "items": {"type": "string"}},
        },
    }
    return run_prompt(instruction + "\n\n" + json.dumps(contract, ensure_ascii=False), schema, archive,
                      executable=executable, profile=resolve_profile(model_config, role),
                      trusted_local=trusted_local, timeout=timeout)


def _output_path(root, name, write_scopes):
    if not any(Path(name).is_relative_to(Path(scope)) for scope in write_scopes):
        raise ValueError(f"产物超出写入范围: {name}")
    path = safe_path(root, name)
    if path.exists():
        raise ValueError(f"新设计已有同名产物: {name}")
    return path


def materialize_role(root, contract, role, proposal, write_scopes):
    if not isinstance(proposal, dict) or set(proposal) != {"schema_version", "source_text", "requirements"}:
        raise ValueError("候选产物字段无效")
    if type(proposal["schema_version"]) is not int or proposal["schema_version"] != 1:
        raise ValueError("候选产物版本无效")
    expected = {item["id"] for item in contract["requirements"]}
    claims = proposal["requirements"]
    if (not isinstance(claims, list) or any(not isinstance(item, str) for item in claims)
            or len(claims) != len(expected) or set(claims) != expected):
        raise ValueError("候选产物缺少完整的需求追踪声明")
    source = proposal["source_text"]
    if not isinstance(source, str) or not source.strip() or len(source.encode()) > 1024 * 1024:
        raise ValueError("候选必须提供非空 SystemVerilog 源码")
    declared = re.findall(r"(?m)^\s*\x60timescale\s+([^\r\n]+)", source)
    if any(re.sub(r"\s", "", value) != "1ns/1ps" for value in declared):
        raise ValueError("角色产物的 timescale 与公共 1ns/1ps 不一致")
    if not declared:
        # 角色从相同时间尺度编译，避免独立提交遗漏默认时间精度。
        source = "\x60timescale 1ns/1ps\n" + source
    if role == "design":
        outputs = {contract["rtl"]: source}
    elif role == "verification":
        parent = (root / contract["config"]).parent
        relative = [Path(os.path.relpath(root / contract[key], parent)).as_posix() for key in ("rtl", "tb")]
        config = (f'version = 1\n\n[targets.{contract["target"]}]\n'
                  f'top = "{contract["verification_top"]}"\n'
                  f'sources = {json.dumps(relative)}\nseed = {contract["seed"]}\n')
        outputs = {contract["tb"]: source, contract["config"]: config}
    else:
        raise ValueError("角色没有候选产物写权限")
    paths = {name: _output_path(root, name, write_scopes) for name in outputs}
    for name, contents in outputs.items():
        path = paths[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text(path, contents.rstrip() + "\n")
    return list(outputs)


def design_task(workspace, task, project, contract, *, trusted_local=False, executable="codex",
                verilator="verilator", provider=request_role, agent_timeout=120):
    from ...core.git_manager import (
        commit_candidate, create_integration, create_role_worktree, integrate_candidates, revision,
    )
    from .verilator import evaluate_locked

    with task_lock(task), repo_lock(project):
        frozen = freeze_contract(contract, project["scope"]["write"])
        directory = safe_path(task, "design")
        directory.mkdir(exist_ok=True)
        state_path = safe_path(task, "design/status.json")
        if state_path.exists():
            prior = read_doc(state_path)
            if prior.get("contract_sha256") != frozen:
                raise ValueError("设计契约已冻结，请为不同目标建立独立任务")
            if prior["status"] == "running":
                prior.update(status="blocked", reason="发现未完成的尝试，需核对后再执行")
                write_doc(state_path, prior)
            return prior
        result = {"schema_version": 1, "task_id": task.name, "contract_sha256": frozen,
                  "status": "running", "acceptance": "unknown", "candidates": [],
                  "agent_source": "codex" if provider is request_role else "fixture"}
        contract_file = safe_path(task, "design/contract.json")
        write_doc(contract_file, contract)
        write_doc(state_path, result)
        try:
            integration = create_integration(workspace, project, task.name)
            base = revision(integration)["commit"]
            result["base_commit"] = base
            settings = safe_path(workspace, "config/models.yaml")
            models = read_doc(settings) if settings.exists() else None
            roles = ("design", "verification")
            for role in roles:
                resolve_profile(models, role)
            capacity = min(len(roles), models["limits"]["max_parallel_agents"]) if models else len(roles)
            attempt_id = "a001"
            worktrees = {
                role: create_role_worktree(workspace, project, task.name, role, attempt_id, base_commit=base)
                for role in roles
            }
            archives = {role: safe_path(task, f"attempts/{role}/{attempt_id}") for role in roles}
            for archive in archives.values():
                archive.mkdir(parents=True, exist_ok=False)
            with ThreadPoolExecutor(max_workers=capacity) as pool:
                futures = {role: pool.submit(provider, contract, role, archives[role],
                                             model_config=models, executable=executable,
                                             trusted_local=trusted_local, timeout=agent_timeout) for role in roles}
                proposals = {role: futures[role].result() for role in roles}
            for role in roles:
                work = worktrees[role]
                proposal = proposals[role]
                if freeze_contract(read_doc(contract_file), project["scope"]["write"]) != frozen:
                    raise ValueError("角色执行期间冻结契约发生变化")
                allowed = materialize_role(work, contract, role, proposal, project["scope"]["write"])
                message = (f"feat({project['id']}): construct {role} artifacts\n\n"
                           f"Task-ID: {task.name}\nNode-ID: {role}\nAgent-Role: {role}\nAttempt-ID: {attempt_id}")
                protected = [contract["tb"], contract["config"]] if role == "design" else [contract["rtl"]]
                candidate = commit_candidate(work, project, allowed, message, expected_head=base,
                                             frozen_paths=protected)
                result["candidates"].append({
                    "role": role, "attempt_id": attempt_id, "commit": candidate, "allowed_paths": allowed,
                    "frozen_paths": protected,
                })
                write_doc(state_path, result)
            merged = integrate_candidates(integration, project, task.name, result["candidates"],
                                          base_commit=base, expected_head=base)
            result["integration"] = merged
            if merged["status"] != "integrated":
                raise ValueError("候选集成未完成")
            observed = evaluate_locked(workspace, task, project, contract["config"], contract["target"],
                                       verilator, require_checks=True)
            result.update(status="evaluated" if observed["verdict"] == "pass" else observed["verdict"],
                          evaluation=observed["manifest"])
        except (ValueError, OSError) as error:
            result.update(status="blocked", reason=str(error))
        write_doc(state_path, result)
        return result
