# Issue #5 R2 整改与验收对账

线上 `verilantern inbox --agent codex --issue 5 --repo . --format text` 通过 GitHub REST API 识别 [R2 整改](https://github.com/Elespeed/VeriLantern/issues/5#issuecomment-7739142852)。R2 编号为 `vl-agent-communication-r2-takeover-20261215`，唯一待办，候选绑定已验证。本地与远端 `gemini/agent-communication-pilot` 均在 `1ffadd898907f4c00ff32f972803dc37b350f7a9`。沿用原项目和五项任务，通过 `handoff tx` 将 R2 从 `claimed` 推进到 `in_progress`。原 Issue 正文仍归 Gemini，历史交付保留。

## 转交与跨系统修复

- 选择本地确认事件，不扩展远端 `DECISION` 授权。原 TASK 的消息、评论、项目、任务与内容绑定，以及旧执行者、新执行者、原因和事件 ID 记录在原交接事务。同一把锁负责换负责人、失效旧令牌与发件 fencing。用户确认与受信任的本地策略均须满足；远端逻辑身份用于路由。设备或克隆更换后需重新确认并登记事件链。
- 新执行者使用 `reassignment_id` 回复原 TASK，保留原始双方。复用 origin 核验与出站重试；交付未对账时显示 `replied`，合法审核通过后显示 `completed`。本轮 R2 的交付回复既有 GPT→Codex 的 R2 评论；原 GPT→Gemini 转交使用真实 Issue 快照离线演示。
- 历史跨系统冲突见 [首次接管记录](codex-takeover.md)。验证退出只移除创建的工作树，去除会扫描整个 Git 仓库的 `worktree prune`。回归覆盖当前宿主无法访问的另一工作树。Windows 与 WSL 的本轮冻结全量运行仍串行执行。

## 项目节点与门禁

通过 `project schedule agent-communication --repo .`、`task context`、`task start agent-communication identity-registry --repo .` 和五次 `task recover agent-communication <task> --repo . --reconcile-only --actor codex` 对账。`task start` 返回 `runtime_workspace_required`，未发现这五项任务的真实运行时记录。`task recover` 对账操作日志并刷新派生状态；托管节点没有从文件或历史日志自动补写。初始与本轮登记结果均为 `identity-registry` 待验收、其余四项草稿、节点完成数 0/20。

| Task | 可复核的设计、实现及验证证据 | 下一门禁 |
| --- | --- | --- |
| `identity-registry` | 注册表 schema、`core/agent_identity.py`、`.verilantern/agents.yaml`、身份/越权字段测试 | GPT 独立审核；后续任务依赖它 |
| `protocol-extension` | 协议文档、v2 解析及事件字段、`delivery_receipt` 生成、v1/v2 兼容用例 | 上游审核及本任务审核 |
| `message-routing` | `agent_comm` 定向路由、身份/候选/回复关联测试 | 协议任务完成与本任务审核 |
| `inbox-and-recovery` | 现有交接锁、租约与发件对账、`handoff reassign`、旧令牌和重试测试 | 路由任务完成与本任务审核 |
| `regression-acceptance` | 跨系统工作树测试、恢复演示、受控回执和严格审计 | 前置任务及独立审核 |

前四项按计划中的 `design`、`implementation`、`verification` 对应上表所指材料，`review` 等待独立审核。回归任务的 `docs` 对应协议文档与 Skill，`pilot` 对应离线复现，`regression` 对应双环境回执，`acceptance` 对应严格审计与独立审核。材料通过 `lifecycle.collect_evidence` 和 `lifecycle.generate_report` 登记，节点执行状态由原有状态机管理。

框架复现路径为对有代码和有效测试证据、且无 runtime binding 的托管 Task 执行 `task start` 与 `task recover --reconcile-only`。前者要求 workspace，后者只对账已有事务。建议后续独立 Task 增加通过显式证据引用登记节点的流程，使运行时未绑定的历史 Task 可分阶段恢复审核。

复用 Gemini 的既有设计、源代码及试装记录。历史 Windows 和 WSL 有效 L3 证明旧冻结版本，R2 以本轮冻结版本回执重新绑定。无效运行 `20261215T135120-c418dbc7bf`（中断、空回执）与 `20261215T140643-29d25cf225`（隔离工作树 Git 探测失败）保留原文件，并排除出 R2 验收。

本次人工输入为原始 R2 指派、子 Agent 模型选择与试装分支普通推送授权。原 Project、任务和候选基线通过 CLI 与 Git 恢复。本轮委派通过 Codex 原生子 Agent 接口，核心实现请求 `gpt-6.2-sol` / medium，回归测试请求 `gpt-6.2-sol` / low，只读对账请求 `gpt-6-luna` / high。实际模型、实际思考等级和用量在宿主返回中不可观测，记为 `unknown`。只读对账同时核验现有受控验证入口和历史跨系统冲突；委派结果均作为实现与自测材料。

## 冻结版本验证

冻结源码提交 `e53b0fd673f74a7c2b6ea2a522a98ce780c7e23d`，两份回执的源码 SHA-256 均为 `3f5935b0a202901c2008f8f6488c6e9e19010c0e7610221236b029ddff0470fa`。已复核本地运行账本、起止快照、JUnit 和日志 SHA-256。Windows Git 2.50.1，WSL Git 2.34.1。

Windows 命令为 `.\.venv\Scripts\python.exe -m verilantern project verify agent-communication --repo . --tier l3 --task regression-acceptance --require-clean-source --timeout 2400`。

WSL 命令为 `env -u UVM_HOME PYTHONPATH=src python3 -m verilantern project verify agent-communication --repo . --tier l3 --task regression-acceptance --require-clean-source --timeout 2400 --verilator /usr/local/bin/verilator`。WSL 初始 `UVM_HOME` 指向缺少 `src/uvm_pkg.sv` 的目录，回归仅在该进程中移除了这一无效配置。

| 系统 | Python | Verilator | UVM_HOME | 通过 | 失败 | 错误 | 跳过 | 受控回执 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Windows | 3.13.3 | 未安装 | 未配置 | 432 | 0 | 0 | 20 | [20261215T151212-c350399550](runs/20261215T151212-c350399550/receipt.json) |
| Linux | 3.10.12 | Verilator 5.048 2026-04-26 rev v5.048 | 未配置 | 447 | 0 | 0 | 5 | [20261215T152737-37a94bfa97](runs/20261215T152737-37a94bfa97/receipt.json) |

基于实际 Issue 正文和两条实际评论，在独立临时克隆中添加两条仅供离线验证的交付与审核消息。对每个视角分别启动 CLI 进程。Gemini 获得 `reassigned`，Codex 恢复原始 TASK，GPT 看到候选校验为 `verified` 的交付，Codex 先获得 `replied` 与待对账提示，再得到 `closed_by_review`。生产 Issue 未添加模拟消息。见[离线复现结果](codex-r2-replay.json)。

`project audit agent-communication --repo . --mode strict` 退出码为 3。项目结构健康、调度图有效，五项任务都缺少独立审核回执，四项下游仍受依赖门禁约束。严格审计仅累计绑定有效的任务回执，因此当前汇总为 `missing_dual_env_l3_receipts:found=[]`。本轮两份 L3 回执已独立通过引擎核验并登记到五项任务。见[严格审计原始结果](codex-r2-strict-audit.json)。
