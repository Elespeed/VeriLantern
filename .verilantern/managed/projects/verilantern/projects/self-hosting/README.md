# VeriLantern 自举运行时

[项目定义](project.yaml) · [需求来源](prompt.md) · [状态索引](status.json) · [本次验收](acceptance.md)

六项任务覆盖托管布局、运行时映射、增量同步、软件域、统一激活和自举试点。托管布局与软件域可并行，文档桥接依赖托管布局，增量同步在桥接后验证，统一激活汇合两个领域，最后执行自举试点。旧版运行时架构及系统验收见 [V1 P7](../v1/tasks/p7/report.md)。

- 文档任务导入与项目映射 · [定义](tasks/runtime-doc-bridge/task.yaml) · [计划](tasks/runtime-doc-bridge/plan.yaml) · [状态](tasks/runtime-doc-bridge/state.json)
- 软件工程运行时领域包 · [定义](tasks/runtime-software-domain/task.yaml) · [计划](tasks/runtime-software-domain/plan.yaml) · [状态](tasks/runtime-software-domain/state.json)
- VeriLantern 自举试点 · [定义](tasks/runtime-self-hosting-pilot/task.yaml) · [计划](tasks/runtime-self-hosting-pilot/plan.yaml) · [状态](tasks/runtime-self-hosting-pilot/state.json)
- 托管布局迁移 · [定义](tasks/managed-layout/task.yaml) · [提示词](tasks/managed-layout/prompt.md)
- 增量同步 · [定义](tasks/incremental-sync/task.yaml) · [提示词](tasks/incremental-sync/prompt.md)
- 统一激活 · [定义](tasks/unified-activation/task.yaml) · [提示词](tasks/unified-activation/prompt.md)
- Git 基线整合 · [定义](tasks/git-baseline-consolidation/task.yaml) · [状态](tasks/git-baseline-consolidation/state.json) · [报告](tasks/git-baseline-consolidation/report.md)
- 资源生命周期 · [定义](tasks/resource-lifecycle/task.yaml) · [状态](tasks/resource-lifecycle/state.json) · [报告](tasks/resource-lifecycle/report.md)
