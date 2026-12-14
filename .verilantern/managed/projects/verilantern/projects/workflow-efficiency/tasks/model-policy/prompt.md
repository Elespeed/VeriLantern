# 原始需求（GitHub Issue #4 — Task 1: model-policy）

来源：https://github.com/Elespeed/VeriLantern/issues/4
前置依赖：Issue #2（Stage B 候选 `feat/delivery-orchestration` @ `fc707e8859323d76da75860062f2a29f760beae3`，尚未获准主干集成；本分支 `feat/workflow-efficiency` 独立开发，不构成 #2 的验收或 main 集成授权）。

## 用户会话原始指令

> 启动 VeriLantern，读取并执行 GitHub Issue #4：
> https://github.com/Elespeed/VeriLantern/issues/4
> 严格遵循本 Issue 确定的模型分配、测试策略及实施范围，优先复用现有框架能力，避免过度工程化。
> 完成后通过现有 GitHub 交接机制提交 DELIVERY，等待外部审核。
>
> 子agent：
> - 常规开发任务使用 GPT-6.2 Sol Low。
> - 复杂开发、架构设计和关键审核使用 GPT-6.2 Sol Medium。
> - 资料调查、只读分析和低风险任务使用 GPT-6 Luna High。

## Task 1 — model-policy：简化模型选择规范

在仓库入口 `AGENTS.md` 写入简短、明确的默认规则，并确保 VeriLantern Skill/新会话交接能够加载该规则：

- 主 Agent 的模型和思考等级由用户在 Codex / Antigravity 等宿主应用中自行选择；框架不负责选择或强制控制主 Agent。
- 可由 Python、Shell、现有 CLI 确定性完成的工作，不委派给子 Agent。
- 常规开发、测试编写、普通 Bug 修复：`gpt-6.2-sol` Low。
- 复杂开发、架构设计和关键审核：`gpt-6.2-sol` Medium。
- 资料调查、只读分析和低风险任务：`gpt-6-luna` High。
- 优先使用以上指定模型及可用的受控委派后端，不默认调用宿主应用的原生高消耗子 Agent。指定模型不可用时明确报告，不得静默换成更昂贵的模型。
- 每次委派必须记录请求模型、实际模型、思考等级、后端、任务范围及用量（如可获取）；不可观测字段记为 unknown，不能将请求值冒充实际值，不能伪造统计。

清查已有 `agents/router.py`、默认 profile/role routing、配置模板、CLI、Skill 及相关文档，删除或修正与上述规范冲突的旧默认模型/推理等级（特别是按角色固定 deep/high、继承宿主高档位的默认路径）。以入口规则为唯一默认选型依据，避免多处重复硬编码具体模型。保留已有后端适配、显式自定义配置、用量统计和历史记录；不重写路由引擎，不新增复杂升级机制。对宿主原生委派无法强制拦截或无法观测的情况如实说明，不声称框架能控制宿主内部行为。
