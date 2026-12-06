"""配置五类 Agent 的模型与推理档位路由。"""

import re


_ROUTES = {
    "planning": "deep",
    "design": "balanced",
    "verification": "deep",
    "debug": "deep",
    "review": "deep",
}
_REASONING = {"inherit", "minimal", "low", "medium", "high", "xhigh"}


def default_models() -> dict:
    return {
        "schema_version": 1,
        "backend": "codex",
        "profiles": {
            "fast": {"model": "inherit", "reasoning": "low"},
            "balanced": {"model": "inherit", "reasoning": "medium"},
            "deep": {"model": "inherit", "reasoning": "high"},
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
