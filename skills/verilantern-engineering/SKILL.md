---
name: verilantern-engineering
description: 管理 VeriLantern 仓库的项目、任务、证据和验收记录。用于工程任务建档、计划分解、迁移和交付复核。
---

# VeriLantern 工程管理

托管项目资料位于仓库 `.verilantern/managed/`，入口清单为 `.verilantern/managed.yaml`。运行时工作区仍使用用户指定位置的 `workspace.yaml`；两类清单不可混用。旧资料已迁移到该托管目录，历史路径仅用于追溯。

1. 在总项目下建立子 Project，并在所属子 Project 中登记任务 ID。版本为子 Project，P0–P7 为 V1 Task。用任务计划内的 Node 表达执行节点与门禁，任务间依赖在项目索引和任务定义中核对一致。
2. 保存原始 `prompt.md`，将目标和约束写入 `task.yaml`，将执行顺序与验收门禁写入 `plan.yaml`。历史只剩摘录时，注明出处及摘录性质。
3. 以任务 `state.json` 为唯一进度记录。状态使用 `planned`、`running`、`pending_acceptance`、`blocked` 或 `completed`。关闭任务前依据报告和证据复核各门禁。项目 `status.json` 索引其状态来源，README 提供导航。
4. 将真实执行、模拟、跳过和阻塞分别记录，保留命令、环境、目标版本和证据路径。审核结论与未完成事项写入 `report.md`。仅将有证据支持的可复用事实写入项目 `memory/`。
5. 只创建有内容的 `research/`、`spec/`、`artifacts/` 和 `evidence/`。执行时按需读取当前 Task 的输入、计划、相关规范和领域 Skill。审核与执行各自使用判定所需的最小材料。

[项目模板](../../docs/templates/project/README.md) · [任务模板](../../docs/templates/task/README.md) · [运行时兼容性](../../.verilantern/managed/projects/verilantern/projects/v1/spec/runtime-compatibility.md)
