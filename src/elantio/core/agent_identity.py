"""仓库级共享 Agent 逻辑身份注册表与本地身份解析。

设计边界：
- 逻辑身份仅用于定向消息路由与协作分工，绝不作为认证凭据或权限升级依据。
- 公共框架不硬编码个人或团队身份；具体身份由各仓库的 ``.elantio/agents.yaml`` 声明。
- 当前会话生效身份必须由宿主/本地 CLI 参数（``--agent``）或本地环境变量（``ELANTIO_AGENT``）
  显式指定，绝不可从远端 Issue 内容自动推断。
"""

from __future__ import annotations

import re
from pathlib import Path

from . import paths as layout
from .storage import read_doc, safe_path

AGENT_REGISTRY_REL = ".elantio/agents.yaml"
_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
_ESCALATION_KEYS = frozenset({
    "grants", "trusted_grants", "authorizations", "permissions", "policy",
    "allow_execution", "allow_branch_publication", "allow_branch_push",
    "allow_issue_delivery", "allow_issue_publish", "allow_main_integration",
    "allow_branch_delete", "allow_force_push", "force_push",
    "auto_merge", "auto_merge_main", "skip_review", "bypass_gates", "authorized",
})


def _violation(code: str, **details) -> dict:
    return {"code": code, "source": AGENT_REGISTRY_REL, **details}


def _scan_escalations(value, parents: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, child in value.items():
            path = (*parents, str(key))
            if key in _ESCALATION_KEYS:
                yield _violation("agent_registry_privilege_escalation", key=str(key), path=".".join(path))
            yield from _scan_escalations(child, path)
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            yield from _scan_escalations(child, (*parents, str(idx)))


def _nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def load_agent_registry(repo: Path | str, *, registry_rel: str = AGENT_REGISTRY_REL) -> dict:
    """加载并校验仓库级共享 Agent 逻辑身份注册表。"""
    root = Path(repo).expanduser().resolve(strict=True)
    result = {
        "schema_version": 1,
        "present": False,
        "healthy": True,
        "source": None,
        "agents": {},
        "escalation_attempts": [],
        "violations": [],
        "identity_is_routing_only": True,
    }
    try:
        registry_rel = layout.read_relative(root, registry_rel)
        path = safe_path(root, registry_rel)
        if not path.exists():
            return result
        result["present"] = True
        result["source"] = registry_rel
        doc = read_doc(path)
        escalations = list(_scan_escalations(doc))
        result["escalation_attempts"] = escalations
        result["violations"].extend(escalations)

        ver = doc.get("schema_version")
        if type(ver) is not int or ver != 1:
            raise ValueError(f"agents.yaml schema_version 必须为 1，实际为 {ver!r}")
        raw_agents = doc.get("agents")
        if not isinstance(raw_agents, dict) or not raw_agents:
            raise ValueError("agents.yaml 的 agents 必须为非空映射")

        parsed_agents: dict[str, dict] = {}
        for raw_id, entry in raw_agents.items():
            if not isinstance(raw_id, str) or not _ID_RE.fullmatch(raw_id):
                raise ValueError(f"无效的逻辑 Agent ID: {raw_id!r}（仅允许小写字母、数字、_ 与 -）")
            if not isinstance(entry, dict):
                raise ValueError(f"Agent 配置必须为对象: {raw_id}")
            roles = entry.get("roles")
            if not isinstance(roles, list) or not roles:
                raise ValueError(f"Agent {raw_id!r} 必须声明至少一个角色（roles）")
            norm_roles: list[str] = []
            for role in roles:
                if not isinstance(role, str) or not _ID_RE.fullmatch(role):
                    raise ValueError(f"Agent {raw_id!r} 包含无效角色标识: {role!r}")
                if role not in norm_roles:
                    norm_roles.append(role)
            display_name = entry.get("display_name")
            if display_name is not None and not _nonempty_str(display_name):
                raise ValueError(f"Agent {raw_id!r} 的 display_name 无效")
            description = entry.get("description")
            if description is not None and not _nonempty_str(description):
                raise ValueError(f"Agent {raw_id!r} 的 description 无效")
            parsed_agents[raw_id] = {
                "id": raw_id,
                "roles": norm_roles,
                "display_name": display_name.strip() if isinstance(display_name, str) else raw_id,
                "description": description.strip() if isinstance(description, str) else "",
            }
        result["agents"] = parsed_agents
    except (OSError, ValueError, RecursionError) as exc:
        result["violations"].append(_violation("corrupted_agent_registry", message=str(exc)))
    result["healthy"] = not result["violations"]
    return result


def validate_agent_role(registry: dict, agent_id: str, role: str | None = None) -> tuple[bool, str | None]:
    """核验逻辑身份（及可选角色）是否在健康的注册表中合法登记。"""
    if not registry.get("present"):
        return False, "agent_registry_missing"
    if not registry.get("healthy"):
        return False, "agent_registry_unhealthy"
    agents = registry.get("agents") or {}
    if not isinstance(agent_id, str) or agent_id not in agents:
        return False, f"unknown_agent_identity:{agent_id}"
    if role is not None:
        allowed_roles = agents[agent_id].get("roles") or []
        if role not in allowed_roles:
            return False, f"invalid_role_for_agent:{agent_id}:{role}"
    return True, None


def resolve_local_agent(
    repo: Path | str,
    *,
    explicit_agent: str | None = None,
    env_var: str = "ELANTIO_AGENT",
    registry: dict | None = None,
    legacy_read: bool = False,
) -> dict:
    """解析当前会话显式指定的本地逻辑身份（绝不从远端消息推断）。"""
    reg = registry if registry is not None else load_agent_registry(repo)
    if explicit_agent is not None:
        agent_id = explicit_agent.strip() if isinstance(explicit_agent, str) else ""
        source = "cli_arg"
    else:
        actual_env, value = layout.environment_entry(env_var, legacy_read=legacy_read)
        raw_env = (value or "").strip()
        agent_id = raw_env
        source = f"env:{actual_env}" if raw_env else "unset"

    if not agent_id:
        raise ValueError(
            "未指定本地生效的逻辑 Agent 身份；请显式传入 --agent <id> 或设置本地环境变量 ELANTIO_AGENT"
            "（逻辑身份必须由宿主/用户本地显式确认，绝不从远端 Issue 自动推断）"
        )
    if not _ID_RE.fullmatch(agent_id):
        raise ValueError(f"无效的本地逻辑 Agent 身份: {agent_id!r}")
    if not reg.get("present"):
        raise ValueError(f"仓库未配置共享 Agent 注册表: {AGENT_REGISTRY_REL}")
    if not reg.get("healthy"):
        raise ValueError(f"仓库共享 Agent 注册表异常: {reg.get('violations')}")
    ok, err = validate_agent_role(reg, agent_id)
    if not ok:
        raise ValueError(f"本地指定的逻辑身份未在 {AGENT_REGISTRY_REL} 注册: {err}")

    entry = reg["agents"][agent_id]
    return {
        "agent_id": agent_id,
        "identity_source": source,
        "display_name": entry["display_name"],
        "roles": list(entry["roles"]),
        "registered": True,
        "identity_is_routing_only": True,
    }
