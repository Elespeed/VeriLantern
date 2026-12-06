# 项目与任务记录模板

在 `docs/projects/` 下建立总项目。版本或子项目放在父项目的 `projects/` 下，工作项放在所属项目的 `tasks/` 下。目录用稳定的短 ID，中文名称写进文档。

```text
<project-id>/
  README.md
  project.yaml
  status.json
  projects/<child-id>/
    README.md
    project.yaml
    status.json
    tasks/<task-id>/
      task.yaml
      state.json
      report.md
```

## 每个文件记录什么

| 文件 | 内容 |
|---|---|
| `project.yaml` | 项目 ID、名称、父项目 ID，以及子项目或任务清单 |
| `status.json` | 项目层汇总，包含更新日期、当前阶段、任务计数或子项目状态引用 |
| `task.yaml` | 初始要求、退出条件、依赖、规范来源和报告入口 |
| `state.json` | 当前状态、更新日期、已取得的结果、剩余事项、实现提交和证据引用 |
| `report.md` | 测试命令、验收结果、失败与复验、决策和证据路径 |
| `README.md` | 汇总直属任务或子项目的进展，帮助读者定位证据 |

这是仓库文档的记录约定。V1 CLI 的运行时协议以项目设计规范为准。

## 新建任务

```yaml
schema_version: 1
id: example-task
project_id: v1
title: 示例任务
depends_on: []
initial_request: 记录任务开始时的要求
exit_criteria: 记录关闭任务所需的可核查条件
source: ../../design-spec.md
report: report.md
```

```json
{
  "schema_version": 1,
  "task_id": "example-task",
  "status": "planned",
  "updated_at": "2026-12-06",
  "summary": "任务已登记",
  "remaining": ["待执行的退出条件"],
  "implementation_commit": null,
  "evidence": []
}
```

## 更新进展

1. 有新结果时先将命令、版本和证据写入 `report.md`。明确标记真实执行、模拟、跳过或阻塞。
2. 更新 `state.json`。已登记用 `planned`，正在执行用 `running`，已有交付但未达到退出条件用 `pending_acceptance`，有明确前置阻塞用 `blocked`，全部退出条件满足后用 `completed`。记录仍待验证的事项。
3. 更新当前项目的 `status.json` 和 `README.md`，再将影响子项目交付判断的变化汇总到父项目。保留初始要求。若要求变更，在报告中注明原因、日期和验收影响。
