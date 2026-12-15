# regression-acceptance

来源：GitHub Issue #5（`[V1.1 Pilot] Agent Communication：逻辑身份、定向消息路由与跨会话恢复`）。

## 原始要求
5. regression-acceptance：更新 AGENTS.md、Skill/协议文档（单一事实来源）、必要示例和测试；用独立干净新会话做真实试点。优先复用现有实现而不是新增平行状态机；记录技术取舍、实际命令及证据。
- Windows 与 WSL 对最终候选版本执行全套回归，记录实际命令、环境、通过/失败/跳过数及证据。
- 以新会话执行一次只读查询/恢复试点，提供实际输出；对新能力和旧路径分别记录证据。
