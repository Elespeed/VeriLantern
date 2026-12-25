# Workflow Automation — 原始需求

来源：2026-12-12 用户原始 Prompt。

> Verilantern启动
> 当前 VeriLantern 已建立 Project/Task 管理体系、领域运行时、Git 生命周期、资源生命周期、增量同步、任务验收及部分恢复机制。
>
> 使用子Agent作为代理时，复杂的问题可以交给GPT 6.2 sol的Medium思考状态，简单的问题可以交给GPT Luna high的思考状态
> 下一阶段的目标是进一步将确定性工程管理操作从 Agent 转移至 Python 工作流引擎，降低 Token 消耗，提高状态一致性、工程可靠性及多 Agent 协作效率。
>
> 核心原则：
> - 确定性操作由 Python 执行。
> - 语义理解、设计、推理和决策由 Agent 执行。
> - Skill 负责指导 Agent 使用工作流引擎，而不是代替引擎执行管理规则。
> - 优先复用现有实现，禁止未经审计重复建设。
> - 保持领域无关性，同时兼容数字 IC 与软件工程。
>
> 2. 工程建档：在现有 verilantern 总项目下建立子 Project `workflow-automation`，创建 6 个 Task：`state-aggregation`、`dependency-scheduler`、`context-builder`、`lifecycle-automation`、`agent-budget`、`automation-acceptance`。
> 3. 基线审计：检查远程 main、本地工作区及当前 Git 基线；阅读现有定义、源码、测试及 Skill；检查 v1、self-hosting 中已有功能及待验收事项；建立功能矩阵；明确每个 Task 的修改范围、依赖、验收条件与证据要求；不得将历史待验收任务直接修改为 completed。
> 4. Task 01 — state-aggregation：状态聚合与自动索引。
> 5. Task 02 — dependency-scheduler：依赖管理与确定性调度。
> 6. Task 03 — context-builder：Agent 上下文自动构建。
> 7. Task 04 — lifecycle-automation：生命周期自动化。
> 8. Task 05 — agent-budget：Agent 用量及预算管理。
> 9. Task 06 — automation-acceptance：系统级独立验收。
> 10. 最终交付要求：完整源码及自动化测试、Project/Task 定义和真实状态记录、更新 README/架构文档/Skill、状态权威来源与派生关系说明、CLI 使用示例及历史工程迁移方案、测试证据和独立审核报告、未完成事项/限制/后续建议，并按现有 Git 生命周期规范提交、审核、集成与资源处理。
>
> 先完成基线审计与工程建档，再优先实施 state-aggregation。根据实际验收结果和依赖关系继续后续任务。
> 所有完成状态必须以真实证据为依据，不得以 Agent 自我声明代替验收。
