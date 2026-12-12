# Workflow Automation — 确定性工作流自动化

[项目定义](project.yaml) · [原始需求](prompt.md) · [基线审计](baseline-audit.md) · [状态索引](status.json)

本项目将 VeriLantern 的确定性工程管理能力从 Agent 提示词转移至 Python 工作流引擎，保持领域无关性并兼容数字 IC 与软件工程。

<!-- verilantern:auto:start -->
## 自动状态汇总

- 项目状态：`completed`（健康：`是`）
- 任务总数：6（直属 6，子项目 0）
- 执行分布：completed=6
- 验收分布：pass=6
- 集成分布：unknown=6
- 资源分布：unrecorded=6
- 执行节点：25/25 已完成

| 任务 | 执行 | 验收 | 集成 | 资源 | 节点 | 剩余事项 |
| --- | --- | --- | --- | --- | --- | --- |
| `agent-budget` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `automation-acceptance` | `completed` | `pass` | `unknown` | `unrecorded` | 5/5 | 0 |
| `context-builder` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `dependency-scheduler` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `lifecycle-automation` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `state-aggregation` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
<!-- verilantern:auto:end -->

## 任务列表

- `state-aggregation` 状态聚合与自动索引 · [定义](tasks/state-aggregation/task.yaml) · [计划](tasks/state-aggregation/plan.yaml) · [状态](tasks/state-aggregation/state.json)
- `dependency-scheduler` 依赖管理与确定性调度 · [定义](tasks/dependency-scheduler/task.yaml) · [计划](tasks/dependency-scheduler/plan.yaml) · [状态](tasks/dependency-scheduler/state.json)
- `context-builder` Agent 上下文自动构建 · [定义](tasks/context-builder/task.yaml) · [计划](tasks/context-builder/plan.yaml) · [状态](tasks/context-builder/state.json)
- `lifecycle-automation` 生命周期自动化 · [定义](tasks/lifecycle-automation/task.yaml) · [计划](tasks/lifecycle-automation/plan.yaml) · [状态](tasks/lifecycle-automation/state.json)
- `agent-budget` Agent 用量及预算管理 · [定义](tasks/agent-budget/task.yaml) · [计划](tasks/agent-budget/plan.yaml) · [状态](tasks/agent-budget/state.json)
- `automation-acceptance` 系统级独立验收 · [定义](tasks/automation-acceptance/task.yaml) · [计划](tasks/automation-acceptance/plan.yaml) · [状态](tasks/automation-acceptance/state.json)
