# Delivery Orchestration — 阶段 B 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（`delivery_id=workflow-automation-stage-a-integration-and-stage-b`）及当前会话用户显式授权。

- **前置基线**：阶段 A（`workflow-automation`）已按 `--ff-only` 集成至 `main` / `origin/main`（`adc556742f6e9476dac6c0e974850b0222ab9dbf`），保留开发分支 `feat/workflow-automation`。
- **开发分支**：`feat/delivery-orchestration`
- **关联跟踪 Issue**：`Elespeed/VeriLantern#2`（`[VL][DELIVERY] delivery-orchestration`）

## 核心目标与约束

1. 先审计已有实现，复用 R3 的 `verification.py`、`handoff.py`、`resolve_task_scope`、现有 `lifecycle`、Git 管理及 `state`/`evidence` 数据格式，禁止另造平行引擎。
2. 任务规划：
   - `global-policy`：仓库级统一配置，默认不重复设置 Task 级授权；区分候选配置与受信任授权，按仓库隔离；禁止候选分支自行扩大权限；配置与实际门禁一致。
   - `branch-publication`：复用 Git 生命周期，安全非强制自动发布候选分支，核验完整远端 SHA、敏感信息与发布范围，持久化发布回执，支持网络失败/冲突/重复调用独立重试；区分发布和集成。
   - `review-protocol`：扩展 `evidence/review.json` 与完整审核事件历史（如 `review-history.jsonl`）；唯一事件/缺陷 ID、版本绑定、解决状态、验证证据；只保留一个权威来源，最新结论可派生，历史缺失标记 `unknown`；明确跨机器/重新 clone 证据信任等级（本地账本 `verified`、外部可核验、未验证等），不能为了迁移方便而把未经验证的 JSON 升格为 `engine_executed`。
   - `delivery-receipt`：Python 从现有 Task 状态、受控运行回执、审核及 Git 发布记录生成紧凑结构化交付信息，客观事实自动生成、Agent 仅补语义分析；未知用量记 `unknown`，跳过与通过分开。
   - `github-handoff`：复用现有手动触发 `handoff issue` CLI 与 Skill，补齐关联 Issue 自动创建/查找/发布与评论协议；固定标题 `[VL][DELIVERY] <project>[/<task>]`；`DELIVERY`/`REVIEW`/`CHANGE_REQUEST`/`QUESTION`/`DECISION` 统一解析及稳定 ID/版本/`reply_to` 关系；明确 `received`/`claimed`/`in_progress`/`completed`/`failed` 交接事务状态，崩溃可恢复、重复评论不重跑；Push 成功但 Issue 发布失败可独立重试；禁止把 Issue 评论本身当成操作权限；保持人工唤起，不开发后台轮询、Webhook、消息服务器或自动 Agent 唤醒。
   - `capability-registry`：面向 Agent 的紧凑能力地图；优先复用 R3 `task.yaml` 的 `capability_id`、`implementation_files`/`interface_files`/`test_files`/`shared_dependencies` 与 `resolve_task_scope`；支持多能力对多任务，采用 `.verilantern/capabilities.yaml` 定义与 `capabilities.json` 派生索引；按源码、接口、测试覆盖、版本绑定、环境、审核、集成与证据新鲜度确定多维状态；提供查询、`check`、`rebuild` 与增量刷新，接入现有 `lifecycle`/`status`/`doctor`，重复运行零无意义 Diff；README 只保留简短索引。
   - `delivery-acceptance`：真实自举验收，覆盖全部能力及 Windows/WSL 跨平台回归，复用 `project verify` L1/L2/L3 与 `project audit`；最终版本真实新会话试点（仅给仓库与 Issue 编号及必要用户授权，不注入旧聊天），完成受控小任务端到端闭环，并实测中断/重复指令、远端冲突与跨机器证据信任边界；保留历史六项 `pending_acceptance`，不把 UVM skip 当 pass。
3. 交付约束：仅授权开发分支建档、实施、测试、独立审核、正常非强制推送与相关 Issue 创建/评论；**不授权**合并 `main`、直接向 `main` 推送阶段 B 内容、force push 或删除分支。
