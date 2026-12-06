# 仓库任务模板

按[工程 Skill](../../../skills/verilantern-engineering/SKILL.md)在项目的 `tasks/<id>/` 建立任务。以下三份配置配合 `prompt.md` 和 `report.md` 使用。

```yaml
schema_version: 1
kind: documentation-task
id: example-task
project_id: example
title: 任务名称
depends_on: []
prompt: prompt.md
plan: plan.yaml
state: state.json
report: report.md
objectives: [描述目标]
exit_criteria: [描述可验证的退出条件]
```

```yaml
schema_version: 1
kind: documentation-task-plan
task_id: example-task
nodes:
  - id: implementation
    depends_on: []
    objective: 描述执行范围
  - id: acceptance
    depends_on: [implementation]
    gate: 描述验收所需证据
```

```json
{
  "schema_version": 1,
  "task_id": "example-task",
  "status": "planned",
  "remaining": ["待执行的退出条件"],
  "evidence": []
}
```

报告记录目标与结论、复现命令、环境、版本、审核和剩余项。任务间依赖使用同项目 Task ID，节点依赖使用同任务 Node ID。
