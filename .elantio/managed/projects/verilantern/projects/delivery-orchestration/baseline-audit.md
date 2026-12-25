# Delivery Orchestration 基线代码审计（阶段 B）

审计基准提交：`adc556742f6e9476dac6c0e974850b0222ab9dbf`（`origin/main`，阶段 A `--ff-only` 集成基线）。

## 1. 现有可复用引擎入口

- **`src/verilantern/core/verification.py`**：
  - `L1_SMOKE_TARGETS`（L45）：轻量核心冒烟目标集合。
  - `_record_local_run_ledger`（L132）：本地运行账本 `.verilantern/local/verification-runs/<run_id>.json`。
  - `verify_execution_receipt`（L920）：校验受控执行回执；当前缺失本地账本直接报错（L974），阶段 B 需在此引入显式跨机器信任等级模型（`local_ledger_verified` / `external_attestation_verified` / `unverified_portable_claim` / `imported_unverified` / `tampered`），绝不将未验证便携 JSON 升格为 `engine_executed`。
  - `audit_project_self_hosting`（L1258）：工程自举门禁入口。
- **`src/verilantern/core/lifecycle.py`**：
  - `is_allowed_delivery_record_path`（L231）：冻结源码后允许补充的交付记录白名单（需兼容 `evidence/review-history.jsonl`、`evidence/publication.json`、`evidence/delivery-receipt.json` 及 `.verilantern/capabilities.json`）。
  - `record_review_receipt`（L567）与 `verify_candidate_binding`（L648）：审核回执写入与不可变候选绑定核验，阶段 B 以 `evidence/review-history.jsonl` 为唯一权威来源并派生 `evidence/review.json`，保持对历史 R3 `review.json` 的向后只读兼容（历史缺失标 `unknown`）。
  - `transition_task`（L1122）与 `collect_evidence`（L1429）：集中式状态机与证据收集入口，需对接仓库级统一策略 `core/policy.py` 与能力地图增量刷新。
- **`src/verilantern/core/scheduler.py`**：
  - `resolve_task_scope`（L395）：读取 `task.yaml` 的 `capability_id` 及 `implementation_files`/`interface_files`/`test_files`/`shared_dependencies`/`protected_files`，阶段 B `capability-registry` 扩展支持 `capability_ids`（多能力对多任务）并直接复用。
  - `schedule_project`（L1099）与 `claim_task`（L1160）：执行授权门禁（`execution_not_authorized`），阶段 B 对接 `core/policy.py` 受信任仓库级授权。
- **`src/verilantern/core/handoff.py`**：
  - `_VALID_MESSAGE_TYPES`（L38）、`_extract_structured_message`（L266）、`_handoff_state_path`（L354）、`recover_from_issue`（L474）、`_github_token`（L115）、`fetch_github_issue`（L230）。阶段 B 在此原位扩展 5 类消息协议、交接事务状态机、Issue 查找/创建/发布与 outbox 独立重试。
- **`src/verilantern/core/state_aggregator.py`、`core/storage.py`、`core/git_manager.py`、`cli.py`、`task_cli.py`**：
  - 复用 `storage.safe_path`、`write_doc`/`write_text`、`file_lock_retry`、`aggregate_repository`/`aggregate_project`、退出码约定（`0` pass、`1` fail、`2` input/error、`3` blocked/unknown/stale、`4` interrupted）。

## 2. 阶段 B 最小模块化复用设计（禁止平行引擎）

1. `src/verilantern/core/policy.py`（`global-policy`）：候选配置 `.verilantern/policy.yaml` + 受信任本地授权 `.verilantern/local/policy.json`（按仓库指纹隔离，拒绝候选分支提权，`force_push` 永久禁用）。
2. `src/verilantern/core/publication.py`（`branch-publication`）：复用 `lifecycle._git_run`、`policy` 与 `context_builder` 脱敏规则实现安全非强制候选分支发布、远端 SHA/冲突核验、敏感信息扫描与可重试发布回执。
3. `src/verilantern/core/review_protocol.py` + `verification.py`/`lifecycle.py` 扩展（`review-protocol`）：`review-history.jsonl` 唯一权威审核事件流、确定性派生 `review.json`、跨机器运行证据信任等级与重验/外部证明。
4. `src/verilantern/core/delivery_receipt.py`（`delivery-receipt`）：确定性汇总任务/验证/审核/发布/预算客观事实生成紧凑 JSON 与 Markdown/YAML 交付信息。
5. `src/verilantern/core/handoff.py` 原位扩展（`github-handoff`）：5 类消息、固定标题 `[VL][DELIVERY] <project>[/<task>]`、事务状态机（`received`/`claimed`/`in_progress`/`completed`/`failed`）与独立发布重试。
6. `src/verilantern/core/capability_registry.py`（`capability-registry`）：`.verilantern/capabilities.yaml` 语义定义 + 派生 `.verilantern/capabilities.json`，复用 `resolve_task_scope` 与多维证据状态，接入 `status`/`doctor`/`lifecycle`。
