# identity-registry

来源：GitHub Issue #5（`[V1.1 Pilot] Agent Communication：逻辑身份、定向消息路由与跨会话恢复`）。

## 原始要求
1. identity-registry：仓库级共享 Agent 注册配置（不按 Task 重复维护；实际生效身份由宿主/本地显式选择或用户确认，不由远程消息决定）。建议示例 shensu=owner，chatgpt=architect/reviewer，gemini=coordinator/executor，codex=executor；身份与模型解耦，允许后续配置其他 Agent。公共框架不硬编码个人身份；以示例或本仓配置体现。
