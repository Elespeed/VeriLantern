"""配置五类 Agent 的模型与推理档位路由。"""

import re


_ROUTES = {
    "planning": "balanced",
    "design": "balanced",
    "verification": "fast",
    "debug": "fast",
    "review": "balanced",
}
_DEFAULT_ROLE_PROFILES = {
    **_ROUTES,
    "research": "research",
    "analysis": "research",
    "readonly": "research",
    "implementation": "fast",
    "testing": "fast",
    "bugfix": "fast",
    "architecture": "balanced",
}
_REASONING = {"inherit", "minimal", "low", "medium", "high", "xhigh"}


def default_models() -> dict:
    return {
        "schema_version": 1,
        "backend": "codex",
        "profiles": {
            "fast": {"model": "gpt-6.2-sol", "reasoning": "low"},
            "balanced": {"model": "gpt-6.2-sol", "reasoning": "medium"},
            "research": {"model": "gpt-6-luna", "reasoning": "high"},
            "deep": {"model": "gpt-6.2-sol", "reasoning": "medium"},
        },
        "routing": dict(_ROUTES),
        "limits": {"max_parallel_agents": 3, "max_delegation_depth": 1},
    }


def validate_profile(profile: dict) -> dict:
    if not isinstance(profile, dict) or set(profile) != {"model", "reasoning"}:
        raise ValueError("Agent profile 需要 model 和 reasoning 字段")
    if (not isinstance(profile["model"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", profile["model"])):
        raise ValueError("无效的模型标识")
    if not isinstance(profile["reasoning"], str) or profile["reasoning"] not in _REASONING:
        raise ValueError("不受支持的推理档位")
    return dict(profile)


def resolve_profile(config: dict | None, role: str) -> dict:
    config = default_models() if config is None else config
    if not isinstance(role, str) or role not in _ROUTES:
        raise ValueError(f"未知 Agent 角色: {role}")
    if (not isinstance(config, dict)
            or set(config) != {"schema_version", "backend", "profiles", "routing", "limits"}
            or type(config["schema_version"]) is not int or config["schema_version"] != 1
            or config["backend"] != "codex"):
        raise ValueError("无效 Codex 模型路由配置")
    profiles, routing, limits = config["profiles"], config["routing"], config["limits"]
    if (not isinstance(limits, dict)
            or set(limits) != {"max_parallel_agents", "max_delegation_depth"}
            or type(limits["max_parallel_agents"]) is not int or limits["max_parallel_agents"] < 1
            or type(limits["max_delegation_depth"]) is not int
            or not 0 <= limits["max_delegation_depth"] <= 1):
        raise ValueError("无效 Agent 并发或委派上限")
    if not isinstance(profiles, dict) or not isinstance(routing, dict) or set(routing) != set(_ROUTES):
        raise ValueError("模型路由配置必须涵盖五个 Agent 角色")
    checked = {name: validate_profile(profile) for name, profile in profiles.items()}
    if any(not isinstance(name, str) or name not in checked for name in routing.values()):
        raise ValueError("模型路由引用未注册的 profile")
    return checked[routing[role]]


def resolve_role_assignment(config: dict | None, role: str, *,
                            task_complexity: str | None = None) -> dict:
    """与供应商解耦的角色-模型配置解析；不硬编码具体模型名称或价格。

    支持：
    - 兼容旧版 schema_version=1 的 `codex` 配置（原样委托给 resolve_profile）。
    - 新版多后端配置（含 `tier`、`backend`、`complexity_routing` 与自定义角色，允许主 Agent 负责复杂推理、轻量模型负责受约束子任务）。
    """
    if not isinstance(role, str) or not role.strip():
        raise ValueError("role 必须是非空字符串")
    if task_complexity is not None and task_complexity not in {"simple", "complex"}:
        raise ValueError("task_complexity 仅支持 'simple' 或 'complex'")

    if config is None:
        base = default_models()
        fallback = "balanced" if task_complexity == "complex" else "fast"
        profile_name = _DEFAULT_ROLE_PROFILES.get(role, fallback)
        if task_complexity == "complex" and profile_name == "fast":
            profile_name = "balanced"
        prof = base["profiles"][profile_name]
        return {"role": role, "profile": profile_name, "backend": base["backend"], **prof, "tier": profile_name}

    if not isinstance(config, dict) or type(config.get("schema_version")) is not int:
        raise ValueError("无效模型路由配置")

    # 兼容旧版 v1 codex schema
    if config["schema_version"] == 1 and set(config) == {"schema_version", "backend", "profiles", "routing", "limits"} and config.get("backend") == "codex" and role in _ROUTES:
        prof = resolve_profile(config, role)
        return {"role": role, "profile": config["routing"][role], "backend": "codex", **prof, "tier": config["routing"][role]}

    if config["schema_version"] not in (1, 2):
        raise ValueError("不支持的模型路由 schema_version")

    profiles = config.get("profiles")
    routing = config.get("routing", {})
    default_backend = config.get("backend", "generic_cli")
    if not isinstance(profiles, dict) or not profiles or not isinstance(routing, dict):
        raise ValueError("模型配置需要非空 profiles 和 routing 映射")
    if not isinstance(default_backend, str) or not default_backend.strip():
        raise ValueError("默认 backend 必须是非空字符串")

    complexity_routing = config.get("complexity_routing", {})
    if complexity_routing and not isinstance(complexity_routing, dict):
        raise ValueError("complexity_routing 必须是映射")

    profile_name = routing.get(role)
    if profile_name is None and task_complexity is not None:
        profile_name = complexity_routing.get(task_complexity)
    if profile_name is None:
        profile_name = config.get("default_profile")
    if not isinstance(profile_name, str) or profile_name not in profiles:
        raise ValueError(f"角色 {role!r} 未映射到已注册的 profile")

    raw_prof = profiles[profile_name]
    if not isinstance(raw_prof, dict):
        raise ValueError(f"profile {profile_name!r} 必须是对象")
    model = raw_prof.get("model")
    reasoning = raw_prof.get("reasoning", "inherit")
    backend = raw_prof.get("backend", default_backend)
    tier = raw_prof.get("tier", profile_name)
    validate_profile({"model": model, "reasoning": reasoning})
    if not isinstance(backend, str) or not backend.strip():
        raise ValueError(f"profile {profile_name!r} 的 backend 无效")

    from .budget import get_backend_adapter
    caps, _ = get_backend_adapter(backend)
    return {
        "role": role,
        "profile": profile_name,
        "backend": backend,
        "model": model,
        "reasoning": reasoning,
        "tier": tier,
        "capabilities": {
            "supports_token_usage": caps.supports_token_usage,
            "supports_cost_reporting": caps.supports_cost_reporting,
            "supports_reasoning_effort": caps.supports_reasoning_effort,
            "supports_structured_output": caps.supports_structured_output,
            "supports_read_only_sandbox": caps.supports_read_only_sandbox,
        },
    }
