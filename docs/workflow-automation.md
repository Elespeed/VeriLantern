# Elantio 确定性工作流自动化架构与迁移指南

本指南说明 Elantio 工作流自动化引擎（`workflow-automation`）的架构、状态权威来源与派生关系、CLI 命令示例以及历史工程无损迁移方案。

## 1. 核心原则

- **确定性操作由 Python 引擎执行**：状态聚合、依赖图校验、并发防重领取、按需上下文构建、状态机流转、客观报告统计与用量预算核算全部由确定性 Python 模块负责。
- **语义理解与决策由 Agent 执行**：Agent 仅负责需求拆解、架构设计、代码/RTL 实现与独立语义审核，不再手工维护派生状态文件或 README 统计表。
- **领域无关且双域兼容**：核心引擎位于 `src/elantio/core/` 与 `src/elantio/agents/`，对 `digital_ic` 与 `python` 领域一视同仁。
- **门禁不可绕过**：独立审核、受保护测试、执行授权、预算上限与显式 Git 集成授权均由引擎强制校验。

## 2. 状态权威来源与派生关系

| 类别 | 路径 | 角色 | 写入方与约束 |
| --- | --- | --- | --- |
| **权威清单** | `.elantio/managed.yaml` | 托管项目注册表 | `init --repo` / `project create-managed` |
| **权威项目定义** | `<project>/project.yaml`、`plan.yaml` | 嵌套父子关系、直属任务、里程碑与维护索引 | 建档 CLI / 人工修订；聚合器只读 |
| **权威任务状态** | `<task>/task.yaml`、`plan.yaml`、`state.json`、`prompt.md` | 任务唯一权威定义与四维进度记录 | `lifecycle.transition_task` / `recover_task` 经门禁原子写入 |
| **权威运行回执** | `<workspace>/projects/<p>/tasks/<t>/software/`、`delivery/`、`matrix/` | 真实工具执行与独立审核不可变回执 | 领域运行时写入，经 `doc_bridge._verified_result` 校验 |
| **派生状态索引** | `<project>/status.json` | 递归汇总的四维计数、节点进度、阻塞原因、证据索引与完整性诊断 | `state_aggregator` 原子生成，删除后可从权威记录 100% 重建 |
| **派生导航区块** | `<project>/README.md` 中 `<!-- verilantern:auto:start -->` 至 `<!-- verilantern:auto:end -->` | 确定性项目状态汇总表 | `state_aggregator` 按原始字节更新，区块外人工内容一字节不变 |
| **派生客观报告区** | `<task>/report.md` 中 `<!-- verilantern:report-auto:start -->` 至 `<!-- verilantern:report-auto:end -->` | JUnit 测试统计、Git 基线、节点与证据哈希索引 | `lifecycle.generate_report` 维护，保留人工/Agent 语义说明 |
| **权威审核日志与派生摘要** | `<task>/evidence/review-history.jsonl` → `evidence/review.json` | 唯一权威审核事件流与确定性派生最新审核结论 | `review_protocol` 原子追加并重建，历史缺失标 `unknown` |
| **权威能力定义与派生索引** | `.elantio/capabilities.yaml` → `.elantio/capabilities.json` | 面向 Agent 的紧凑能力地图语义与多维证据派生视图 | `capability_registry` 复用 `resolve_task_scope` 自动重建，零无意义 Diff |
| **仓库级策略（候选 vs 受信任）** | `.elantio/policy.yaml`（候选）与 `.elantio/local/policy.json`（受信任） | 非特权默认配置与按仓库指纹隔离的受信任本地授权 | `core/policy.py` 合并并拦截候选分支提权，`force_push` 永久禁用 |
| **本地运行态缓存** | `.elantio/local/`（已纳入 `.gitignore`） | 并发领取租约、上下文缓存、操作日志 WAL、预算账本、受信任策略、运行账本、发布与交接 outbox | 引擎原子维护，不污染 Git 工作区 |

## 3. 五大核心模块总览

1. **状态聚合与自动索引（`src/elantio/core/state_aggregator.py`）**
   - 自底向上递归聚合任意层级的嵌套 Project/Task 树；所有路径与扫描入口均经 `storage.safe_path` 校验（拒绝符号链接与重解析点）。
   - 严格区分 **执行状态（execution）**、**验收结论（acceptance）**、**集成状态（integration）**、**资源状态（resources）**。
   - 历史 `pending_acceptance` 任务永不被静默升级为 `completed` 或 `pass`；缺失、冲突、损坏或标记畸形显式汇报并令 `status`/`doctor` 返回退出码 `3`。
   - 全内容规范化比对，重复运行零写入、零 Git Diff；`--rebuild` 支持删除所有 `status.json` 后全量重建（含 V1 `milestone_states`/`maintenance_states`/`acceptance_report`）。
2. **依赖管理与确定性调度（`src/elantio/core/scheduler.py`）**
   - 校验 Task 级与 Node 级 DAG（环路径、缺失依赖、自依赖、重复依赖、非法引用）。
   - 支持三档前置条件：`execution`（执行完成）、`acceptance`（验收通过，默认）、`integration`（已集成 `merged`）。
   - 计算 `Ready`/`Blocked`/`Running`/`Pending Acceptance`/`Completed` 与并行执行波次 `waves`；任务版本指纹覆盖任务定义、作用域源码/接口/受保护文件、项目级约束与验收证据（不哈希无关仓库文件），可识别未更新任务状态时的源码漂移（`source_drifted`）并传递失效下游证据。
   - 提供原子并发领取、单调代次（`lease_epoch`）与 `lease_token` fencing 校验、租约续租（`renew_claim`）及长时后台心跳（`LeaseHeartbeat`），防止多 Agent 重复领取与过期租约继续写入。
3. **Agent 上下文自动构建（`src/elantio/core/context_builder.py`）**
   - 按需收集目标任务需求、约束、当前执行节点与角色、设计文件与受保护文件、直接上游结果、检查点/失败原因、证据索引、Git 基线、剩余目标与允许/禁止操作。
   - 严格区分不可裁剪的强制约束（`allowed_actions`、`forbidden_actions`、`protected_files`、`exit_criteria`、`required_gates`）与可裁剪背景信息；最小安全上下文超出字符预算时抛出 `ContextBudgetError` 阻断执行且不写入不安全缓存。
   - 上下文缓存与 Agent 语义摘要绑定当前任务指纹与传递上游指纹，上游变更时自动失效并重建，绝不复用过期摘要。
4. **生命周期自动化（`src/elantio/core/lifecycle.py`）**
   - 集中式确定性状态机（`transition_task`），强制检验完成门禁（`acceptance.verdict == "pass"`、计划门禁节点全部完成、真实证据文件存在、`remaining` 清空）、执行引擎独立受保护文件校验（`protected_files`）、不可变候选源码快照绑定（`verify_candidate_binding`）与显式集成授权门禁（`authorized_integration=True`）。
   - 测试回执（`collect_evidence`）与独立审核回执（`record_review_receipt`）均绑定 `candidate_commit`、`candidate_tree`、`source_snapshot_sha256` 与 `source_clean`；区分 `engine_executed`（由 `core/verification.py` 复用 `runner._execute`/`runner.run_target` 生成，绑定起止源码快照、命令、环境、退出码、运行 ID 与原始产物哈希，本地信任边界 `local_engine_controlled_process`）与 `imported_unverified`（外部导入报告可保留但不可冒充引擎执行证据）。允许冻结候选源码后仅补充明确允许的交付记录（`evidence/**`、`report.md`、`state.json`、`status.json`、`README.md`），拒绝脏工作树、执行期间源码漂移、审核后源码漂移、伪造版本绑定及仅凭旧提交祖先关系认定验收或集成；历史旧格式回执保持只读兼容且不伪造缺失哈希。
   - 任务源码作用域映射由 `task.yaml`（`implementation_files`、`interface_files`、`test_files`、`shared_dependencies`、`protected_files`、可选 `capability_id`）与 `binding.json` 统一声明，并经 `scheduler.resolve_task_scope` 暴露供阶段 B `capability-registry` 直接复用，避免重复登记路径。
   - 每次合法状态变更均在操作日志（`oplog`）记录 `started` / `committed` / `derived_refreshed`（或失败状态），支持 `reconcile_task`（`task recover --reconcile-only`）补齐中断的祖先刷新、`idempotency_key` 幂等防重与租约过期异常退出恢复，并由 `doctor` 统一检出日志与派生状态不一致。
6. **分层回归、自举门禁与阶段 B 交付编排（`verification.py`、`policy.py`、`publication.py`、`review_protocol.py`、`delivery_receipt.py`、`handoff.py`、`capability_registry.py`）**
   - 复用既有 pytest / Verilator 运行入口提供 L0 静态预检和 L1 smoke、L2 targeted 与 L3 full 受控执行回执，明确记录缺失环境（如 `UVM_HOME`/Verilator）导致的跳过原因，绝不把 skip 当 pass；`project audit` 一次性核验全项目聚合健康度、调度、快照绑定、证据链、作用域、oplog 与历史 `pending_acceptance` 只读保护。
   - **仓库级统一策略（`core/policy.py`）**：严格隔离候选配置（`.elantio/policy.yaml`）与受信任本地授权（`.elantio/local/policy.json`，绑定仓库身份指纹）；候选分支不可自行扩大权限，`main_integration` 默认关闭，`force_push` 永久禁用；与 `scheduler`/`lifecycle`/`publication`/`handoff`/`doctor` 门禁一致。
   - **安全分支发布（`core/publication.py`）**：非强制推送候选开发分支，禁止推送受保护分支与 `force_push`，核验完整远端 SHA、远端分叉冲突、敏感信息与发布范围，持久化发布回执并支持独立安全重试。
   - **审核事件协议与跨机器证据信任等级（`core/review_protocol.py`）**：`evidence/review-history.jsonl` 为唯一权威事件流并确定性派生 `evidence/review.json`；针对跨机器/重新 clone 本地运行账本缺失场景，明确区分 `local_ledger_verified`、`external_attestation_verified`、`unverified_portable_claim`、`imported_unverified` 与 `tampered`，绝不将未验证便携 JSON 升格为已核验 `engine_executed`。
   - **确定性交付回执（`core/delivery_receipt.py`）**：由 Python 从任务状态、受控测试回执、审核协议、发布回执与预算账本自动生成紧凑 JSON 与 Markdown/YAML 协议块，客观事实与人工/Agent 语义分析隔离，未知用量记 `unknown`，跳过与通过严格分离。
   - **GitHub Issue 事务交接（`core/handoff.py`）**：保持纯人工触发（无后台轮询、无 Webhook、无自动唤醒），支持固定标题 `[VL][DELIVERY] <project>[/<task>]` 查找/创建/发布、五类消息（`DELIVERY`/`REVIEW`/`CHANGE_REQUEST`/`QUESTION`/`DECISION`）解析、`received`/`claimed`/`in_progress`/`completed`/`failed`/`blocked` 事务状态机恢复及 Push 成功而 Issue 发布失败后的独立 outbox 重试；Issue 评论绝不授予操作权限。
   - **面向 Agent 的能力地图（`core/capability_registry.py`）**：复用 `task.yaml` 的 `capability_id`/`capability_ids` 与 `scheduler.resolve_task_scope` 支持多能力对多任务，按源码、接口、测试覆盖、版本绑定、环境、审核、集成与新鲜度推导多维状态，支持查询/`check`/`rebuild`/增量刷新并接入 `status`/`doctor`/`lifecycle`，重复运行零无意义 Diff。
5. **Agent 用量与预算管理（`src/elantio/agents/budget.py`、`src/elantio/agents/router.py`）**
   - 完全与模型供应商解耦，源码不硬编码任何模型名称或价格；通过 `BackendCapabilities` 适配器适配不同后端能力。
   - 记录模型调用次数、Token 用量、耗时、重试次数与可选实际费用；无法获取真实用量时显式标记 `"unknown"`，混合场景标记 `"partial"`，绝不伪造精确统计。
   - 支持任务级与项目级预算上限及重试上限；预算耗尽后触发安全停止并联动调度器阻断发放，提高预算后通过 `resume_after_budget_increase` 安全恢复。

## 4. CLI 使用示例

```sh
# 1. 在总项目下新建嵌套子项目与任务
elantio project create-managed subproj --repo . --parent elantio --title "子项目"
elantio task create subproj task-a --repo . --title "任务 A" --objective "目标说明" --exit-criterion "验收条件"
elantio task create subproj task-b --repo . --title "任务 B" --depends-on task-a

# 2. 查看全仓聚合状态 / 刷新派生索引 / 全量重建并同步 README 自动区
elantio status .
elantio status . --write --update-readme
elantio project sync subproj --repo . --rebuild --update-readme

# 3. 完整性诊断（检测损坏状态、冲突、过期派生索引与 Workspace）
elantio doctor .

# 4. 依赖图校验与确定性调度（默认不绕过执行授权）
elantio project schedule subproj --repo .
elantio project schedule subproj --repo . --authorized --max-parallel 2 --default-require acceptance

# 5. 构建按需脱敏的 Agent 上下文包（JSON / 紧凑文本）
elantio task context subproj task-a --repo . --format text --max-chars 8000
elantio task context subproj task-a --repo . --format json --no-cache

# 6. 确定性状态流转与故障恢复
elantio task transition subproj task-a --repo . --to running --actor agent-1
elantio task recover subproj task-a --repo . --max-retries 3

# 7. 查询任务级 / 项目级 Agent 用量与预算状态
elantio project budget subproj --repo .
elantio project budget subproj --repo . --task task-a

# 8. 分层回归验证（生成 engine_executed 受控执行回执）与工程自举审计
elantio project verify subproj --repo . --tier l1
elantio project verify subproj --repo . --tier l2 --task task-a --require-clean-source
elantio project audit subproj --repo .
# 独立回归项目在固定候选提交的干净快照上运行 L3
elantio project verify regression --repo . --tier l3 --require-clean-source
elantio project audit regression --repo . --mode strict

# 9. 跨会话人工触发 Issue 交接、策略、分支发布、审核协议、交付回执与能力地图
elantio policy show --repo . --format text
elantio policy grant --repo . --allow execution --allow branch_publication --allow issue_delivery --actor lead
elantio publish branch --repo . --project subproj --write-evidence
elantio review record subproj task-a --repo . --reviewer rev-1 --verdict pass --evidence-ref evidence/collected.json
elantio delivery receipt subproj --repo . --write --format markdown
elantio handoff issue 2 --repo . --format text
elantio handoff issue 2 --repo . --ack --actor agent-1
elantio handoff tx 2 --repo . --comment-id 12345 --to claimed --actor agent-1
elantio handoff deliver subproj --repo . --issue-number 2
elantio handoff retry-publish 2 --repo .
elantio capability list --repo . --format text
elantio capability check --repo .
elantio capability rebuild --repo .
```


## 交付验证与独立回归

| 模式 | 验证范围 |
| --- | --- |
| Fast（默认） | L0 静态、lint、schema 和语法预检，按影响执行 L2 定向回归，按需补 L1 快速冒烟。 |
| Balanced | L0、L1、L2 和受影响的集成测试。普通功能、Task/Project 交付和批量集成均可延期 L3。 |
| Strict | 显式全量发布验收，要求冻结源码上的 Windows 与 POSIX L3 回执。独立 Regression Project 可执行 L3，核心 API 可用 `require_full_regression=True` 显式要求 L3。 |

迁移、数据完整性、策略与安全、证据与脱敏、Agent 通信与交接、回滚和核心共享模块触发 `high_risk_targeted_gate`。候选源码上的可信 L2 必须覆盖任务声明的测试。测试失败或非零退出码始终阻断交付。复用回执需核对提交、Git 树、配置、运行环境和覆盖。纯交付记录提交可通过源码快照绑定，回执仍保留实际运行提交。历史作用域继承保留来源。

普通交付回执标记 `lightweight_candidate`，缺少 L3 时报告 `deferred`，显式要求 L3 时报告 `pending` 并阻断。候选源码上成功执行的可信 L3 可产生 `full_verified`。`regression_backlog_summary` 汇总交付来源任务的积压状态。

在 `core.regression_backlog` 中，`record_backlog_item` 登记尚未执行的范围，`list_backlog_items` 按状态或候选 SHA 查询。`plan_regression_batch` 按完整候选 SHA 将共享模块或测试路径的条目分到不同批次，批次内在独立工作区并行。`mark_backlog_resolved` 校验同一 SHA 的真实 L3 回执，保存路径及哈希。积压文件保存在仓库本地元数据 `.elantio/local/managed/regression-backlog.json`，写入时保持候选源码快照干净。

## 5. 历史工程迁移方案

对既有托管工程（如 `elantio/v1` 与 `elantio/self-hosting`）升级至本套确定性工作流引擎，按以下受控步骤执行，**不会修改任何历史任务权威状态**：

1. **基线只读体检**：运行 `elantio doctor .`，确认现有托管清单、`project.yaml`、`task.yaml` 与 `state.json` 无损坏、无 `parent_id` 冲突、无符号链接越界；所有历史 `pending_acceptance` 任务保持只读。
2. **补齐嵌套与计划登记**：确认每个子项目 `project.yaml` 声明了正确的 `parent_id` 且被父项目 `projects` 与 `.elantio/managed.yaml` 一致索引；若需在 `README.md` 启用自动状态区，仅在人工文档合适位置插入独立成行的 `<!-- verilantern:auto:start -->` 与 `<!-- verilantern:auto:end -->` 标记（无标记的既有 README 默认不被改动）。
3. **全量重建派生索引**：运行 `elantio status . --rebuild --update-readme`。引擎会从子级权威文件重建各层 `status.json`（自动保留 V1 `plan.yaml` 中的 `milestone_states`/`maintenance_states`/`acceptance_report`），并仅更新带标记的 README 自动区。
4. **幂等核验**：再次运行 `elantio status . --write --update-readme` 并执行 `git diff`，确认第二次运行 `written: []` 且无任何新增 Diff；确认历史 `pending_acceptance` 任务状态哈希完全一致。
5. **按需启用预算与调度**：在外部 Workspace 的 `config/models.yaml` 配置与供应商解耦的 `schema_version: 2` 角色-模型映射与预算上限，通过 `project schedule` 和 `task context` 驱动后续新任务执行。
