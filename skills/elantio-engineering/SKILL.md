---
name: elantio-engineering
description: 管理 Elantio 仓库的项目、任务、证据和验收记录。用于工程任务建档、计划分解、迁移和交付复核。
---

# Elantio 工程管理

托管项目资料位于仓库 `.elantio/managed/`，入口清单为 `.elantio/managed.yaml`。运行时工作区仍使用用户指定位置的 `workspace.yaml`；两类清单不可混用。旧资料已迁移到该托管目录，历史路径仅用于追溯。

1. 在总项目下使用 `project create-managed <id> --repo . --parent <parent>` 建立子 Project，并使用 `task create` 在所属子 Project 中登记任务 ID。用任务计划内的 Node 表达执行节点与门禁，通过 `project schedule <project> --repo .` 校验任务与节点 DAG、依赖级别及上游证据有效性。
2. 保存原始 `prompt.md`，将目标、约束与真实源码作用域映射（`implementation_files`、`interface_files`、`test_files`、`shared_dependencies`、`protected_files` 与可选 `capability_id`）写入 `task.yaml`，将执行顺序与验收门禁写入 `plan.yaml`。历史只剩摘录时，注明出处及摘录性质。
3. 以任务 `state.json` 为唯一权威进度记录，通过 `core/lifecycle.py`（`task transition` / `task recover`）按确定性状态机与门禁流转，严禁静默将历史 `pending_acceptance` 升级为 `completed`。项目 `status.json` 与 README 自动区域属于派生状态，由 `state_aggregator`（`status --write` / `project sync`）自动维护并可从子级权威记录全量重建，禁止 Agent 手工编辑派生汇总。
4. 将真实执行、模拟、跳过和阻塞分别记录，保留命令、环境、目标版本和证据路径。测试验收必须使用引擎受控执行（`project verify --tier l1|l2|l3` / `verification.execute_test_run` / `execute_verilator_run`）生成 `engine_executed` 回执，再由 `lifecycle.collect_evidence` 与 `lifecycle.generate_report` 生成客观统计与证据索引；外部导入报告标记为 `imported_unverified`，跨机器/重新 clone 缺少本地运行账本且无外部证明时明确降级为 `unverified_portable_claim`，绝不可冒充已核验的 `engine_executed`。独立审核以 `evidence/review-history.jsonl` 为唯一权威事件流并确定性派生 `evidence/review.json`（历史缺失标 `unknown`）。交付回执由 `delivery receipt` 自动汇总客观事实，Agent 仅补语义分析；仅将有证据支持的可复用事实写入项目 `memory/`。
5. 按影响范围选择验证层级，日常功能、Task/Project 交付和批量集成默认使用 L2。按实际风险复验，不设置全量/重型测试的最大触发次数，也不设置审核轮数硬上限。
   - **L0 static（`l0`）**执行语法、lint、schema 与交付预检。**L1 smoke（`l1`）**快速覆盖工程生命周期。**L2 targeted（`l2`）**运行任务声明及受影响的测试，保存受控回执。**L3 full（`l3`）**在冻结提交上执行全量套件，记录环境、通过、失败和跳过。
   - **Fast**（仓库默认）使用 L0 和 L2，按需加 L1。**Balanced** 使用 L0、L1、L2 与必要集成测试。**Strict** 用于显式发布验收，保留 Windows 与 POSIX 双环境 L3 门禁。独立 Regression Project 可通过 `project verify --tier l3 --require-clean-source` 执行全量回归。
   - 迁移、数据完整性、策略与安全、证据与脱敏、Agent 通信与交接、回滚和核心共享模块必须当场满足 `high_risk_targeted_gate`。登记受影响路径及对应测试，提供候选源码上的可信 L2 覆盖。真实测试失败、非零退出码和缺失的高风险 L2 证据都会阻断交付。
   - 复用回执前核验运行提交、Git 树、配置、环境和测试覆盖。纯交付记录提交可通过源码快照绑定校验，回执保留实际运行 SHA。作用域级历史继承单独标记，不能充当当前源码上的新执行或高风险 L2。
   - 普通交付可标记 `lightweight_candidate` 与 `full_regression_status: deferred`。把尚未执行的回归登记到 `.elantio/local/managed/regression-backlog.json`，合并相同候选的重复条目并保留来源任务。独立 Regression Project 按候选 SHA 规划无冲突批次，以同一 SHA 的真实 L3 回执关闭条目。
   - `project audit --mode fast|balanced|strict` 核验托管项目聚合与调度、候选绑定、受控证据、作用域、操作日志及历史待验收记录。交付回执汇总 `regression_backlog_summary`。完整 L3 核验通过时标记 `full_verified`。
6. 只创建有内容的 `research/`、`spec/`、`artifacts/` 和 `evidence/`。执行与恢复前优先调用 `capability list/query --repo . --format text`、`task context <project> <task> --repo . --format text`（或跨会话 Issue 交接入口 `handoff issue <N> --repo . --format text`）按需获取能力地图与脱敏后的结构化上下文包，避免全仓库盲读。能力地图（`.elantio/capabilities.yaml` 语义定义 + 派生 `.elantio/capabilities.json`）通过 `capability check/rebuild/refresh` 与 `status`/`doctor`/`lifecycle` 保持一致且零无意义 Diff。审核与执行各自使用判定所需的最小材料，并经 `policy` 与 `project budget` 遵守仓库级策略与预算上限。

[项目模板](../../docs/templates/project/README.md) · [任务模板](../../docs/templates/task/README.md) · [工作流自动化架构](../../docs/workflow-automation.md) · [运行时兼容性](../../.verilantern/managed/projects/verilantern/projects/v1/spec/runtime-compatibility.md)
