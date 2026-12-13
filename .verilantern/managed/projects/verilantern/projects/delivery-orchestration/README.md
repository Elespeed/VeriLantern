# Delivery Orchestration — 交付编排、跨会话交接与能力地图

[项目定义](project.yaml) · [原始需求](prompt.md) · [基线审计](baseline-audit.md) · [状态索引](status.json)

本项目（阶段 B）复用阶段 A（`workflow-automation`）的受控验证、生命周期、作用域映射与交接引擎，补齐仓库级统一策略、安全分支发布、结构化审核协议与跨机器证据信任等级、确定性交付回执、GitHub Issue 事务交接闭环及面向 Agent 的紧凑能力地图。

- 关联 Issue：`Elespeed/VeriLantern#2`（`[VL][DELIVERY] delivery-orchestration`），衔接前置 Issue #1。
- 集成基线：`adc556742f6e9476dac6c0e974850b0222ab9dbf`（`origin/main`）。

<!-- verilantern:auto:start -->
## 自动状态汇总

- 项目状态：`completed`（健康：`是`）
- 任务总数：7（直属 7，子项目 0）
- 执行分布：completed=7
- 验收分布：pass=7
- 集成分布：unknown=7
- 资源分布：unrecorded=7
- 执行节点：29/29 已完成

| 任务 | 执行 | 验收 | 集成 | 资源 | 节点 | 剩余事项 |
| --- | --- | --- | --- | --- | --- | --- |
| `branch-publication` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `capability-registry` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `delivery-acceptance` | `completed` | `pass` | `unknown` | `unrecorded` | 5/5 | 0 |
| `delivery-receipt` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `github-handoff` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `global-policy` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
| `review-protocol` | `completed` | `pass` | `unknown` | `unrecorded` | 4/4 | 0 |
<!-- verilantern:auto:end -->

## 任务列表

- `global-policy` 仓库级统一策略与授权隔离 · [定义](tasks/global-policy/task.yaml) · [计划](tasks/global-policy/plan.yaml) · [状态](tasks/global-policy/state.json)
- `branch-publication` 安全候选分支发布与回执 · [定义](tasks/branch-publication/task.yaml) · [计划](tasks/branch-publication/plan.yaml) · [状态](tasks/branch-publication/state.json)
- `review-protocol` 审核事件协议与跨机器证据信任等级 · [定义](tasks/review-protocol/task.yaml) · [计划](tasks/review-protocol/plan.yaml) · [状态](tasks/review-protocol/state.json)
- `delivery-receipt` 确定性结构化交付回执生成 · [定义](tasks/delivery-receipt/task.yaml) · [计划](tasks/delivery-receipt/plan.yaml) · [状态](tasks/delivery-receipt/state.json)
- `github-handoff` GitHub Issue 交接事务协议与发布重试 · [定义](tasks/github-handoff/task.yaml) · [计划](tasks/github-handoff/plan.yaml) · [状态](tasks/github-handoff/state.json)
- `capability-registry` 面向 Agent 的紧凑能力地图 · [定义](tasks/capability-registry/task.yaml) · [计划](tasks/capability-registry/plan.yaml) · [状态](tasks/capability-registry/state.json)
- `delivery-acceptance` 阶段 B 真实自举验收与跨会话试点 · [定义](tasks/delivery-acceptance/task.yaml) · [计划](tasks/delivery-acceptance/plan.yaml) · [状态](tasks/delivery-acceptance/state.json)
