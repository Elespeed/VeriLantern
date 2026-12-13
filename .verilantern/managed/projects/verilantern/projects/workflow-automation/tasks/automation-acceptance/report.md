# automation-acceptance 系统级独立验收报告

## 阶段 A R3 自举落地、证据真实性、分层回归与跨会话交接验收（冻结候选源码 `15be3f82c286d80c18790949b187fcf230098e57`）

- **响应请求**：Issue #1 `CHANGE_REQUEST`（`comment_id=7668294117`，`delivery_id=workflow-automation-stage-a-r3`，`reply_to=7655011049`，要求 F001–F005）。
- **冻结源码快照**：`15be3f82c286d80c18790949b187fcf230098e57`（`candidate_tree=d365d17c93f7ac122c155839ea0560a898a80639`，`source_snapshot_sha256=d262761b8384b64e0ec69d1b8e503bc663f72df7f77d13cf6f3656c728a3ae00`）。
- **F001–F005 闭环结果**：
  - **F001 历史自举重验收**：在保留各任务 `evidence/history/pre-r3-*.json` 历史回执的前提下，按拓扑波次（`state-aggregation` -> `dependency-scheduler` -> `context-builder` & `lifecycle-automation` -> `agent-budget` -> `automation-acceptance`）对 6 项任务全部完成受控实跑证据采集、作用域全覆盖校验、审核回执绑定与完成门禁流转，并刷新派生 `status.json` 与 `README.md`；`verilantern project audit workflow-automation --repo .` 实测 `passed=true`（`blocking_issues=[]`、`stale_downstream={}`、`source_drifted={}`）；6 项历史 `pending_acceptance` 任务相对 `main` 零改动。
  - **F002 真实源码与实现映射**：6 份 `task.yaml` 全部登记唯一 `capability_id`、`implementation_files`、`interface_files`、`test_files` 与 `shared_dependencies`；共享严格解析入口 `scheduler.resolve_task_scope(..., strict=True)` 供验收门禁、L2 定向回归与阶段 B `capability-registry` 复用，并已在隔离副本测试验证相关源码改动使目标及下游失效而无关源码改动不触发误报。
  - **F003 执行证据真实性边界**：新增受控执行器 `core/verification.py`（`execute_pytest_run` / `execute_verilator_run`），在独占输出目录、冻结配置环境与 detached `git worktree` 隔离快照上执行真实测试并写入本地引擎账本 `.verilantern/local/verification-runs/<run_id>.json`；统一由 `verify_execution_receipt` 与 `_verify_collected_evidence_chain` 强制区隔 `engine_executed` 与 `imported_unverified` / `custom_command_unverified`，阻断导入报告伪装、旧 XML 复用、运行时源码漂移、全跳过及越界文件清单。
  - **F004 分层回归与双环境 L3 实跑**：落地 `verilantern project verify workflow-automation --repo . --tier l1|l2|l3 --require-clean-source` 与 `verilantern project audit`：
    - **WSL（Ubuntu 22.04，Python 3.10.12，pytest 9.2.0，Verilator 5.048）**：
      - L1 冒烟（`run_id=20261213T083850-c30d4fba7a`）：18 项代表性用例全部通过（0 failed）。
      - L3 全量（`run_id=20261213T083904-14112f7148`）：**276 passed, 0 failed, 5 skipped**（5 项均因未配置 `UVM_HOME` 跳过，已显式记录于 `skip_reasons`，耗时 60.078s）。
    - **Windows（Python 3.13.5，pytest 9.1.1）**：
      - L1 冒烟（`run_id=20261213T084016-181731c6ed`）：全部通过（0 failed，Verilator 依赖用例显式跳过）。
      - L3 全量（`run_id=20261213T084030-675e72fac3`）：**261 passed, 0 failed, 20 skipped**（19 项缺少 Verilator/UVM + 1 项 Windows 无目录符号链接权限，均已显式记录，耗时 347.225s）。
  - **F005 人工触发跨会话 Issue 交接与真实独立试点**：新增 `verilantern handoff issue <N>`（无后台轮询、无 Webhook/自动唤醒、REST 重定向同源限域、可信作者与分页防截断、在线 `ls-remote` 与脏树校验、锁定按仓库+Issue 隔离的确认状态、离线模拟显式隔离，永不将 Issue 评论视为执行或 Git 授权）；已完成零共享对话历史的真实独立新会话试点（详见 `evidence/cross-session-pilot.json` 与 `evidence/cross-session-pilot.md`）。
- **R3 多轮独立只读源码复核闭环**：
  - 深度安全与可靠性源码复核（`codex:gpt-6.2-sol` medium）：历经 8 轮独立审查（第 1 轮 12 项 -> 第 2 轮 12 项 -> 第 3 轮 11 项 -> 第 4 轮 4 项 -> 第 5 轮 3 项 -> 第 6 轮 2 项 -> 第 7 轮 2 项 -> 第 8 轮针对冻结提交 `15be3f82c286d80c18790949b187fcf230098e57` 正式签字 **`verdict: approve`（0 findings）**）。
  - 合规 / Python 3.10 / 文档 / 历史保护复核（`codex:gpt-6-luna` high）：针对冻结提交 `15be3f82c286d80c18790949b187fcf230098e57` 正式签字 **`verdict: approve`（0 findings）**。

## 阶段 A 历史记录（R2 冻结候选源码 `5f40d57a8fbb27bc9aa467e2bc1ed76e33e08f36`）

- **验收基线**：`main`（`447885cd35ac1e31500a69c172532cbd27bf17ea`），开发分支 `feat/workflow-automation`（初版候选 `a00b1ae20c68af170c736ce27545a9e45747c50b` -> 阶段 A 冻结源码候选 `5f40d57a8fbb27bc9aa467e2bc1ed76e33e08f36`）。
- **交付跟踪 Issue**：`[VL][DELIVERY] workflow-automation`（#1，https://github.com/Elespeed/VeriLantern/issues/1）。
- **WSL Ubuntu 22.04（Python 3.10.12 + Verilator 5.048）全量回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python3 -B -m pytest -q -p no:cacheprovider -rs` -> **269 passed, 5 skipped**（新增 23 项阶段 A 回归用例，5 项需要 `UVM_HOME`，零失败、零回归；详见 `evidence/wsl-full-pytest.txt` 与 `evidence/wsl-full-junit.xml`）。
- **Windows（Python 3.13.5）全量回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python -m pytest -q -rs` -> **254 passed, 20 skipped**（新增 23 项阶段 A 回归用例，19 项需要 Verilator/UVM，1 项因 Windows 非管理员无目录符号链接权限跳过，零失败、零回归；详见 `evidence/windows-full-pytest.txt` 与 `evidence/windows-full-junit.xml`）。
- **阶段 A（A1–A4）独立审计确认与修复闭环**：
  - **A1 审核与测试证据不可变版本绑定（`core/lifecycle.py`）**：`collect_evidence` 与 `record_review_receipt` 绑定 `candidate_commit`、`candidate_tree`、`source_snapshot_sha256`、`source_clean` 及 `junit_snapshot_history`；严格限定冻结后仅允许补充受控项目/任务交付记录（排除 `spec/**` 与非 `.verilantern/` 路径）；Git 状态查询启用 `--no-replace-objects`、前后 HEAD 一致性校验、`assume-unchanged`/`skip-worktree` 检出与 fail-closed 语义；`_verify_completion_gates` 与 `_verify_git_integration` 均经 `verify_candidate_binding` 拒绝脏工作树、审核后源码漂移、伪造版本绑定、跨快照复用旧 JUnit 与仅凭旧提交祖先关系认定验收/集成；历史旧格式回执保持只读兼容且绝不伪造缺失哈希。
  - **A2 Agent 上下文强制约束保护与引擎独立执行（`core/context_builder.py`、`core/lifecycle.py`、`task_cli.py`）**：严格区分不可裁剪强制约束（`allowed_actions`、`forbidden_actions`、`protected_files`、`exit_criteria`、`required_gates`）与可裁剪背景；最小安全上下文超预算时抛出 `ContextBudgetError` 阻断执行且绝不写入不安全缓存；受保护文件路径不受敏感词过滤静默丢弃且缓存命中校验强制字段完整；执行引擎在 `transition_task` 进入 `running` 时自动钉住 `base_commit`，通过 `--no-renames`、目录前缀与 Windows 大小写无关匹配独立拦截 `protected_files` 修改，并在 `task start`/`resume` 启动前校验上下文预算与受保护实现路径。
  - **A3 作用域版本指纹与未更新状态源码漂移检测（`core/scheduler.py`、`core/context_builder.py`）**：`_task_version_fingerprint` 覆盖任务定义、作用域源码/接口/受保护文件、项目级约束与 `spec/**`、绑定运行态及验收证据（不哈希无关仓库文件）；`detect_task_source_drift` 优先采用 Git 语义对比兼容 Windows CRLF 与模式变化，对 `assume-unchanged`/`skip-worktree` 按 fail-closed 报错并级联阻断下游。
  - **A4 并发租约 fencing、续租与中断恢复（`core/scheduler.py`、`core/lifecycle.py`、`core/doc_bridge.py`、`task_cli.py`、`agents/budget.py`）**：新增单调代次 `lease_epoch`、`lease_token` 强制校验、`renew_claim`（不将在途预留误判为续租失败）与后台 `LeaseHeartbeat`；统一按 `.vl-task.lock` -> `.vl-claim-<project>.lock` 顺序持双锁覆盖 fencing 校验与写入（含 `doc_bridge.link_runtime_result` 原位校验）；`recover_task` 支持租约过期异常退出自动恢复并颁发递增代次替代租约；操作日志引入 `last_op_id`、`derived_refreshed`/`derived_refresh_failed`、`reconcile_task`（`task recover --reconcile-only`）与 `idempotency_key` 幂等防重，并由 `doctor` 统一检出日志与派生状态不一致。
- **多轮独立源码审核闭环**：
  - 合规/Python 3.10/文档/历史保护审核（`codex:gpt-6-luna` high）：`approve`（0 findings）。
  - 深度安全与可靠性源码审核（`codex:gpt-6.2-sol` medium）：历经 5 轮独立源码审查（第 1 轮 18 项 -> 第 2 轮 7 项 -> 第 3 轮 3 项 -> 第 4 轮 1 major + 1 minor -> 第 5 轮针对冻结提交 `5f40d57a8fbb27bc9aa467e2bc1ed76e33e08f36` 正式签字 **`approve`（0 findings）**）。
- **系统级 14 项验收场景**：由 [test_workflow_automation_acceptance.py](../../../../../../tests/integration/test_workflow_automation_acceptance.py) 覆盖并在 Windows 与 WSL 均全部通过：
  1. 修改 Task 状态后父项目及多层祖先自动更新；
  2. 重复执行更新操作零 Git Diff；
  3. 删除全部派生 `status.json` 后可从子级权威记录完全重建；
  4. 真实仓库副本全量重建验证历史 6 项 `pending_acceptance` 状态（`v1/p4..p7`、`v1/self-hosting-refactor`、`self-hosting/incremental-sync`）文件哈希零变化且绝不升级；
  5. 损坏/冲突/缺失状态由 `status`/`doctor` 显式报错（退出码 3）；
  6. 多 Agent 并发状态更新与并发任务领取零丢失、互斥正确；
  7. 任务环、节点环、缺失依赖与非法引用全部识别；
  8. 上游变更引发下游及孙级证据传递失效；
  9. Agent 可仅凭按需上下文包恢复中断/阻塞任务；
  10. 上游变更令上下文缓存与语义摘要自动失效重建；
  11. 预算耗尽后安全停止并阻断调度/恢复，扩容后安全恢复；
  12. 既有 Git 与资源生命周期功能全量回归无回归；
  13. Windows Python 3.13 与 WSL Python 3.10 + Verilator 5.048 双环境实测通过；
  14. 数字 IC 与 Python 双领域托管绑定、上下文、聚合、调度兼容验证通过。

## 真实任务自举试点量化对比（详见 `evidence/self-hosting-pilot.json`）

试点对象：真实任务 `workflow-automation/dependency-scheduler`。所有数值均由仓库实测脚本采集，不虚构任何未观测指标：

| 指标 | 升级前（手工/全量扫描） | 升级后（确定性 Python 引擎） | 说明 |
| --- | --- | --- | --- |
| 上下文加载规模（对比全托管目录） | 151 文件 / 260,178 字符 | 紧凑文本 1,169 字符（JSON 3,046 字符） | 紧凑文本体积减少 99.55% |
| 上下文加载规模（对比本子项目目录） | 32 文件 / 31,769 字符 | 紧凑文本 1,169 字符 | 紧凑文本体积减少 96.32% |
| 单任务完成需手工维护的派生文件数 | 4 处（`state.json` + 2×`status.json` + `README.md`） | 0 处手工派生编辑（1 次确定性 `transition_task`） | 祖先 `status.json` 与 README 自动区原子更新 |
| 状态同步所需 Agent 调用次数 | 每次流转需 Agent 手工编辑 | 0 次 Agent 调用 | 全部确定性下沉至 Python |
| Token 用量 | `unknown` | `unknown` | 当前 Harness 未暴露底层 Token 计数，按规则诚实记为 `unknown` |
| 状态一致性与幂等性 | 依赖人工对齐 | `healthy=true`，`issues=0`，二次同步 `written=[]` | 零冗余 Git Diff |

## 已知限制、未完成事项与后续建议

1. **历史待验收任务保持只读**：`v1/p4..p7`、`v1/self-hosting-refactor` 与 `self-hosting/incremental-sync` 均保持原 `pending_acceptance` 状态及原文件哈希，未在本次升级中静默变更。
2. **Git 主分支集成待显式授权**：全部提交位于开发分支 `feat/workflow-automation` 并已推送至 `origin/feat/workflow-automation`，本地与远程 `main` 均未改动，待外部审核及用户显式集成授权后再执行主分支合并。
3. **UVM 实机门禁**：本机 WSL 未设置 `UVM_HOME`，5 项 UVM 集成用例按基线跳过；Windows 端因无 Verilator/UVM 及目录符号链接权限跳过 20 项。
4. **本地仓库信任边界说明**：在无外部签名密钥的本地工作树中，具有操作系统写权限的主体在理论上可直接改写本地 JSON；VeriLantern 引擎已防止工作流内的脏树验收、源码漂移、跨快照复用旧 JUnit 与伪造 Git 提交绑定。后续阶段 B（`delivery-orchestration`）将在此可靠基础上建设统一策略、分支发布、结构化多轮审核历史、交付回执、GitHub 交接及能力地图。

<!-- verilantern:report-auto:start -->
## 客观状态与证据统计

- 任务：`workflow-automation/automation-acceptance` — 系统级独立验收
- 执行状态：`completed`（修订：6）
- 验收结论：`pass`（门禁：system-tests, cross-env-regression, self-hosting-pilot, independent-review）
- 集成状态：`unknown`
- 资源状态：`unrecorded`
- 操作日志记录数：10（未提交异常：0，已按修订对账：0）
- 独立审核回执：verdict=`approve` reviewer=`codex:gpt-6.2-sol(medium)+gpt-6-luna(high)`
- Git 基线：branch=`feat/workflow-automation` candidate=`15be3f82c286d80c18790949b187fcf230098e57` source_clean=`True` clean=`False` snapshot=`d262761b8384`
- 自动化测试：total=281 passed=276 failed=0 errors=0 skipped=5 all_passed=True origin=`engine_executed` run_id=`20261213T083904-14112f7148`（来源：`junit.xml`）
- 源码作用域映射文件数：18

### 执行节点

- `cross-env-regression`: `completed`
- `docs-and-skills`: `completed`
- `independent-review`: `completed`
- `self-hosting-pilot`: `completed`
- `system-tests`: `completed`

### 证据索引

- `evidence/collected.json`（存在）
- `evidence/review.json`（存在）
- `evidence/cross-session-pilot.json`（存在）
- `evidence/cross-session-pilot.md`（存在）
- `evidence/runs/20261213T083850-c30d4fba7a/receipt.json`（存在）
- `evidence/runs/20261213T083904-14112f7148/receipt.json`（存在）
- `evidence/runs/20261213T084016-181731c6ed/receipt.json`（存在）
- `evidence/runs/20261213T084030-675e72fac3/receipt.json`（存在）
<!-- verilantern:report-auto:end -->
