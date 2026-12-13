---
name: verilantern-engineering
description: 管理 VeriLantern 仓库的项目、任务、证据和验收记录。用于工程任务建档、计划分解、迁移和交付复核。
---

# VeriLantern 工程管理

托管项目资料位于仓库 `.verilantern/managed/`，入口清单为 `.verilantern/managed.yaml`。运行时工作区仍使用用户指定位置的 `workspace.yaml`；两类清单不可混用。旧资料已迁移到该托管目录，历史路径仅用于追溯。

1. 在总项目下使用 `project create-managed <id> --repo . --parent <parent>` 建立子 Project，并使用 `task create` 在所属子 Project 中登记任务 ID。用任务计划内的 Node 表达执行节点与门禁，通过 `project schedule <project> --repo .` 校验任务与节点 DAG、依赖级别及上游证据有效性。
2. 保存原始 `prompt.md`，将目标、约束与真实源码作用域映射（`implementation_files`、`interface_files`、`test_files`、`shared_dependencies`、`protected_files` 与可选 `capability_id`）写入 `task.yaml`，将执行顺序与验收门禁写入 `plan.yaml`。历史只剩摘录时，注明出处及摘录性质。
3. 以任务 `state.json` 为唯一权威进度记录，通过 `core/lifecycle.py`（`task transition` / `task recover`）按确定性状态机与门禁流转，严禁静默将历史 `pending_acceptance` 升级为 `completed`。项目 `status.json` 与 README 自动区域属于派生状态，由 `state_aggregator`（`status --write` / `project sync`）自动维护并可从子级权威记录全量重建，禁止 Agent 手工编辑派生汇总。
4. 将真实执行、模拟、跳过和阻塞分别记录，保留命令、环境、目标版本和证据路径。测试验收必须使用引擎受控执行（`project verify --tier l1|l2|l3` / `verification.execute_test_run` / `execute_verilator_run`）生成 `engine_executed` 回执，再由 `lifecycle.collect_evidence` 与 `lifecycle.generate_report` 生成客观统计与证据索引；外部导入报告标记为 `imported_unverified`，跨机器/重新 clone 缺少本地运行账本且无外部证明时明确降级为 `unverified_portable_claim`，绝不可冒充已核验的 `engine_executed`。独立审核以 `evidence/review-history.jsonl` 为唯一权威事件流并确定性派生 `evidence/review.json`（历史缺失标 `unknown`）。交付回执由 `delivery receipt` 自动汇总客观事实，Agent 仅补语义分析；仅将有证据支持的可复用事实写入项目 `memory/`。
5. 分层回归与工程自举门禁（后续所有功能升级统一遵守）：
   - **L1 smoke**（`verilantern project verify <project> --repo . --tier l1`）：日常改动轻量冒烟，快速覆盖 Git/资源生命周期、建档、状态/调度、上下文/恢复、预算及仿真调试入口，明确报告环境条件与跳过原因。
   - **L2 targeted**（`verilantern project verify <project> --repo . --tier l2 --task <task>`）：Task 验收前针对本任务 `test_files` 及受影响旧功能执行，生成 `engine_executed` 回执。
   - **L3 full**（`verilantern project verify <project> --repo . --tier l3 --require-clean-source`）：阶段/Project 交付前针对冻结源码在 Windows 与 WSL 运行全量回归，记录命令、环境、通过/失败/跳过与原始产物哈希；`UVM_HOME`/Verilator 缺失必须显式报告，绝不将 skip 计为 pass。同一冻结源码的真实运行回执可在覆盖映射校验通过后被同项目多个 Task 复用。
   - **Self-hosting gate**（`verilantern project audit <project> --repo .`）：交付前核验真实项目全部任务的 `status`/`doctor`/`project schedule`、不可变候选快照绑定、`engine_executed` 证据链、源码作用域映射、操作日志一致性与历史 `pending_acceptance` 只读保护。
6. 只创建有内容的 `research/`、`spec/`、`artifacts/` 和 `evidence/`。执行与恢复前优先调用 `capability list/query --repo . --format text`、`task context <project> <task> --repo . --format text`（或跨会话 Issue 交接入口 `handoff issue <N> --repo . --format text`）按需获取能力地图与脱敏后的结构化上下文包，避免全仓库盲读。能力地图（`.verilantern/capabilities.yaml` 语义定义 + 派生 `.verilantern/capabilities.json`）通过 `capability check/rebuild/refresh` 与 `status`/`doctor`/`lifecycle` 保持一致且零无意义 Diff。审核与执行各自使用判定所需的最小材料，并经 `policy` 与 `project budget` 遵守仓库级策略与预算上限。

[项目模板](../../docs/templates/project/README.md) · [任务模板](../../docs/templates/task/README.md) · [工作流自动化架构](../../docs/workflow-automation.md) · [运行时兼容性](../../.verilantern/managed/projects/verilantern/projects/v1/spec/runtime-compatibility.md)
