# Elantio

用户提到 Elantio 启动、继续、执行、同步或查看进度时，读取
[Elantio Skill](skills/elantio/SKILL.md)，以 CLI 状态和证据为准。

- 仓库内的 `.elantio/` 保存工程记录（含共享逻辑身份注册表 `.elantio/agents.yaml`）。运行时 Workspace 位于仓库外。
- 自托管仓库尚未完成 T03 时，旧版 .verilantern/ 工程记录处于只读状态。完成迁移后再更新托管状态。
- 先保留用户原始 Prompt，再按需加载工程管理、软件、IC 或调试 Skill。
- 注释使用中文。验收登记实际执行的命令、版本、证据、审核和未完成事项。
- 保留工作流的权限与验收门禁。Git 集成须有显式授权。逻辑身份仅用于定向消息路由，不用于认证或提权（详见 [Agent Communication 协议](docs/agent-communication.md)）。

## 默认模型与委派策略

| 子 Agent 任务类型 | 模型 | 思考等级 |
| --- | --- | --- |
| 常规开发、测试编写、普通 Bug 修复 | `gpt-6.2-sol` | Low |
| 复杂开发、架构设计和关键审核 | `gpt-6.2-sol` | Medium |
| 资料调查、只读分析和低风险任务 | `gpt-6-luna` | High |

- 主 Agent 模型与思考等级由用户在宿主应用中自行选择；确定性事务由 Python/Shell/CLI 执行，不委派给子 Agent。
- 优先使用宿主支持的指定模型委派工具；在 T3 Code 等支持 `orchestrator_capabilities` 与 `delegate_task` 的宿主中，先发现可用模型，再按表委派。不可用时明确报告，不静默切换至更昂贵模型。
- 每次委派记录请求模型、实际模型、请求/实际思考等级、后端、任务范围、可获取用量；不可观测记 `unknown`。不声称框架能拦截宿主内部行为。
- Skill/交接上下文继续引用 `AGENTS.md`，不重复维护模型表。
<!-- ELANTIO:BOOTSTRAP:BEGIN -->
Elantio commit: d16f1b1e3b6e40ef6bbea70950801548d626c109
PowerShell: $r = Get-Content -Raw -Encoding UTF8 .elantio/local/install.json | ConvertFrom-Json; $exe, $rest = $r.cli_invocation; & $exe @rest install --check
Linux/WSL (Bash): mapfile -t vl_argv < <(jq -r '.cli_invocation[]' .elantio/local/install.json); "${vl_argv[@]}" install --check
核对固定提交与 Skills 来源，再读取 skills/elantio/SKILL.md。
没有 elantio_cli_executable 时使用记录的 Python 模块入口。
按任务读取领域 Skill: skills/elantio-engineering/SKILL.md。
沿用同一 cli_invocation 运行 status。执行和交付遵循仓库策略及会话授权。
<!-- ELANTIO:BOOTSTRAP:END -->
