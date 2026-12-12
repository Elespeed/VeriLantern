---
name: verilantern-engineering
description: 管理 VeriLantern 仓库的项目、任务、证据和验收记录。用于工程任务建档、计划分解、迁移和交付复核。
---

# VeriLantern 工程管理

托管项目资料位于仓库 `.verilantern/managed/`，入口清单为 `.verilantern/managed.yaml`。运行时工作区仍使用用户指定位置的 `workspace.yaml`；两类清单不可混用。旧资料已迁移到该托管目录，历史路径仅用于追溯。

1. 在总项目下使用 `project create-managed <id> --repo . --parent <parent>` 建立子 Project，并使用 `task create` 在所属子 Project 中登记任务 ID。用任务计划内的 Node 表达执行节点与门禁，通过 `project schedule <project> --repo .` 校验任务与节点 DAG、依赖级别及上游证据有效性。
2. 保存原始 `prompt.md`，将目标和约束写入 `task.yaml`，将执行顺序与验收门禁写入 `plan.yaml`。历史只剩摘录时，注明出处及摘录性质。
3. 以任务 `state.json` 为唯一权威进度记录，通过 `core/lifecycle.py`（`task transition` / `task recover`）按确定性状态机与门禁流转，严禁静默将历史 `pending_acceptance` 升级为 `completed`。项目 `status.json` 与 README 自动区域属于派生状态，由 `state_aggregator`（`status --write` / `project sync`）自动维护并可从子级权威记录全量重建，禁止 Agent 手工编辑派生汇总。
4. 将真实执行、模拟、跳过和阻塞分别记录，保留命令、环境、目标版本和证据路径。用 `lifecycle.collect_evidence` 与 `lifecycle.generate_report` 生成客观统计与证据索引，人工/Agent 语义审核结论写入 `report.md` 人工区。仅将有证据支持的可复用事实写入项目 `memory/`。
5. 只创建有内容的 `research/`、`spec/`、`artifacts/` 和 `evidence/`。执行与恢复前优先调用 `task context <project> <task> --repo . --format text` 按需获取脱敏后的结构化上下文包，避免全仓库盲读。审核与执行各自使用判定所需的最小材料，并经 `project budget` 遵守任务/项目级预算上限。

[项目模板](../../docs/templates/project/README.md) · [任务模板](../../docs/templates/task/README.md) · [工作流自动化架构](../../docs/workflow-automation.md) · [运行时兼容性](../../.verilantern/managed/projects/verilantern/projects/v1/spec/runtime-compatibility.md)
