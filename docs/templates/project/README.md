# 仓库项目模板

按[工程 Skill](../../../skills/verilantern-engineering/SKILL.md)管理项目。在 `.verilantern/managed/projects/<id>/` 建立总项目。版本放在父项目的 `projects/<id>/`，使用稳定 ID。VeriLantern 总项目索引各子项目，任务由具体子项目登记。

```yaml
schema_version: 1
kind: documentation-project
id: example
title: 项目名称
scope: 描述范围
prompt: prompt.md
status: status.json
projects: []
tasks: []
```

有子项目或任务时，将相对路径写入对应索引。版本项目可用 `plan.yaml` 记录里程碑的 ID、任务路径、依赖和验收映射。项目 `status.json` 索引子项目状态与直属任务状态，导航页链接到来源。规范和记忆有内容时再登记。
