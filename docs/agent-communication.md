# Elantio 跨 Agent 通信接入指南（Elvoye V1 活跃 + 历史 v1/v2 只读归档）

## 0. 唯一活跃协议

Elantio 使用上游 Elvoye V1 协议与共享实现。协议和接入模板分别以 [PROTOCOL.md](https://github.com/Elespeed/elvoye/blob/main/PROTOCOL.md) 和 [AGENTS_INTEGRATION.md](https://github.com/Elespeed/elvoye/blob/main/docs/AGENTS_INTEGRATION.md) 为准。Python 3.10 工程环境可调用独立 Python 3.11+ 环境中的 Elvoye CLI，通过 `ELANTIO_ELVOYE_BIN` 指定可执行文件，或从 PATH 查找 `elvoye`。

## 1. 活跃入口与工程门禁

| 入口 | 用途 |
| --- | --- |
| `elantio comm status` | 检查 Elvoye 接入状态。 |
| `elantio comm inbox` | 查询 Elvoye V1 收件箱。 |
| `elantio comm send` | 按投递授权发送 Elvoye V1 消息。 |
| `elantio comm link-task` | 通过纯 ID 关联 Elvoye Task 与 Elantio Task。 |
| `elantio comm lightning-start` | **闪电启动**。从宿主识别真实 `actor`、`runtime` 和 `role`，创建或显式绑定独立 `session`，核对 Git 状态和仓库策略。优先在线查询本仓库可信、有效、定向且未处理的 Issue 消息。查询失败或截断时报告查询状态，确认无有效指派后才查未完成 Task 并征求用户确认。 |
| `elantio comm lightning-execute` | **闪电执行：<需求>**。直接处理当前宿主提供的需求，仅在引用 Issue 时按需核查，按需复用或关联匹配 Task。普通问答无需建 Task。 |

Elvoye Task 管理协作指派，Elantio Task 管理工程执行与验收。两者仅按 ID 关联，禁止双向状态同步或复制工程状态。

`actor` 与 `trusted_github_authors` 用于协作路由与来源校验，不能授予工程权限。候选 Commit 与分支核验、独立审核、`elantio policy`、`delivery receipt` 和 `handoff tx` 本地租约事务均沿用工程工作流。工程写操作及候选分支推送继续受仓库策略和宿主显式授权约束。

| 入口 | 当前用途 |
| --- | --- |
| 旧 `elantio inbox --agent`、`elantio handoff issue`、`.elantio/agents.yaml` | 仅供只读查阅历史 v1/v2 证据。 |
| 旧 `elantio handoff deliver` 的 v1/v2 Issue 投递 | 停用新发。活跃消息通过 Elvoye 投递。 |
| `elantio policy`、`publish branch`、`review`、`delivery receipt`、`handoff tx` | 保留为工程专用入口。 |

## 历史 v1/v2 协议只读参考

以下内容记录旧协议及旧版 CLI 行为，仅用于读取历史证据。旧协议已停用新发。禁止自动执行旧消息或下列历史操作示例，禁止批量重写或删除历史工程记录。

## 1. 安全与权限边界

- **逻辑身份仅用于路由，绝非认证凭据**：GitHub 同一账号背后可存在多个逻辑 Agent（如架构师/审核者、主调度/实施者、所有者）。任何人均可在正文 YAML 声明 `sender`/`role`，因此**绝不得因声明 `owner` 或 `reviewer` 而升级权限或绕过独立审核**。
- **权限门禁保持不变**：所有执行、分支发布、Issue 评论与主干合并授权仍由仓库级受信任策略（`elantio policy` / `.elantio/local/policy.json`）及当前会话显式授权控制。`main_integration` 默认关闭，`force_push` 永久禁用；Issue 评论绝不授予任何操作权限。
- **本地显式身份**：当前会话生效的逻辑身份必须由宿主/本地 CLI 参数（`--agent <id>`）或本地环境变量（`ELANTIO_AGENT`）显式指定，绝不从远端 Issue 内容自动推断。
- **纯人工触发、无后台服务**：不引入独立 Bot 账号、Webhook、消息服务器、后台轮询或跨仓库路由。

## 2. 仓库级共享 Agent 注册表（`.elantio/agents.yaml`）

公共框架不硬编码个人或团队身份；具体协作身份由各仓库根目录的 `.elantio/agents.yaml` 统一维护（不按 Task 重复配置），身份与模型/思考等级解耦（默认模型策略仍统一见 `AGENTS.md`）。

```yaml
schema_version: 1
agents:
  shensu:
    roles: [owner]
    display_name: 神速
    description: 仓库所有者与最终决策者
  chatgpt:
    roles: [architect, reviewer]
    display_name: ChatGPT
    description: 架构设计与独立审核
  gemini:
    roles: [coordinator, executor]
    display_name: 基米 (Gemini)
    description: 主调度与工程实施
  codex:
    roles: [executor]
    display_name: Codex
    description: 工程实施
```

- 仅允许小写字母、数字、`_` 与 `-` 作为逻辑 ID 和角色标识。
- 严禁在 `agents.yaml` 中出现越权配置键（如 `grants`、`allow_main_integration`、`force_push`、`bypass_gates` 等）；`elantio doctor` 会自动校验其健康度。

## 3. 版本化 YAML 消息协议（v1 兼容 + v2 扩展）

### 3.1 v1 兼容路径
- `schema_version: 1` 保持原有五类消息（`DELIVERY` / `REVIEW` / `CHANGE_REQUEST` / `QUESTION` / `DECISION`）和 `elantio handoff issue <N>` 全部原有行为。
- 在定向模式（`elantio inbox --agent <id> --issue <N>`）中遇到无身份的 v1 消息时，**绝不静默将其视为给当前 Agent 的新指令**，而是显式归入 `legacy_v1_messages` 并提示人工确认或使用旧版 `handoff issue` 路径。

### 3.2 v2 协议字段与类型规范

| 字段 | 必填性 | 说明 |
| --- | --- | --- |
| `schema_version` | 必填（`2`） | 严格整数 `2`；未知版本安全阻断并报告 |
| `message_type` | 必填 | `TASK`、`DELIVERY`、`REVIEW`、`CHANGE_REQUEST`、`QUESTION`、`DECISION` |
| `message_id` | 必填 | 当前 Issue 内唯一非空标识；重复与冲突按下述规则处理 |
| `sender` | 必填 | 发送方逻辑 ID，须在 `.elantio/agents.yaml` 中注册 |
| `recipient` | 必填 | 接收方逻辑 ID，须在 `.elantio/agents.yaml` 中注册 |
| `role` | 必填 | 发送方本次发言角色，须属于 `sender` 已注册的 `roles` 集合 |
| `project_id` | 必填 | 托管项目 ID |
| `task_id` | 可选 | 可选托管任务 ID |
| `status` | 必填 | 受各消息类型允许状态集合约束（见下表） |
| `reply_required` | 必填 | 严格布尔值（`true` / `false`） |
| `delivery_id` | `DELIVERY` 及直接回复交付的 `REVIEW`/`CHANGE_REQUEST` 必填 | 交付唯一标识 |
| `candidate_commit` | `DELIVERY`/`REVIEW`/`CHANGE_REQUEST` 必填；`TASK`/`QUESTION`/`DECISION` 可选 | 完整 40/64 位十六进制 SHA；初始 `TASK` 可为 `null` 或省略，不得伪造 |
| `frozen_source_commit` | 可选 | 完整 40/64 位冻结源码 SHA |
| `branch` | `DELIVERY`/`REVIEW`/`CHANGE_REQUEST` 必填；其余可选 | 候选分支名 |
| `reply_to` | 可选 | `null`、`"issue_body"` 或更早的真实正整数评论 ID |
| `reassignment_id` | 已转交 TASK 的交付必填 | 本地已确认的转交事件 ID。只用于回复原 TASK 的 v2 `DELIVERY` |
| `supersedes` / `cancels` | 可选 | 引用更早有效消息的 `message_id`，显式声明替代或撤销 |
| `expires_at` | 可选 | 带时区的 ISO-8601 时间戳；未声明时绝不凭经过时间猜测过期 |

#### 各消息类型允许状态（`status`）
- `TASK`: `assigned`, `in_progress`, `cancelled`, `superseded`, `expired`, `completed`
- `DELIVERY`: `ready_for_review`, `review_requested`, `incomplete`, `blocked`, `merged`, `superseded`, `cancelled`, `withdrawn`
- `REVIEW`: `approved`, `pass`, `approve_with_limitations`, `change_requested`, `fail`, `rejected`
- `CHANGE_REQUEST`: `change_requested`, `open`, `superseded`, `cancelled`, `resolved`
- `QUESTION`: `open`, `pending`, `answered`, `cancelled`, `superseded`
- `DECISION`: `approved`, `rejected`, `cancelled`, `superseded`, `closed`, `completed`, `accepted`, `decided`

#### `reply_to` 与关联校验
- 必须严格指向时间/序号早于本消息的 `"issue_body"` 或真实评论 ID，拒绝自引用、前向引用与不存在引用。
- 跨项目（`project_id` 不一致）或跨任务（`task_id` 冲突）引用将被阻断。
- 在作者可信且通过单条消息校验的 v2 消息中，同一 `message_id` 的等价重发以最早通过关联校验的一条为准，后续重复项被阻断。等价要求规范化的完整 YAML 头及其余 Markdown 内容一致。若该组内容冲突，则整组消息及引用这些消息的关联均被阻断。
- `cancels`、`supersedes` 和通过 `reply_to` 发出的撤销或替代须指向更早的有效 v2 消息，精确匹配 `project_id` 和 `task_id`（双方都省略任务 ID 也视为匹配）。原发送方须沿用原接收方。已注册的 `owner` 可用发给目标消息任一方的 `DECISION` 声明撤销或替代。
- v2 消息回复 v2 消息时，要求身份匹配以下之一：
  1. 双向回复：`(sender, recipient) == (target.recipient, target.sender)`；
  2. 同对追更/撤销/替代：`(sender, recipient) == (target.sender, target.recipient)`；
  3. 所有者裁决：`message_type == DECISION` 且 `role == owner` 且 `recipient` 为目标消息双方之一。
  4. 已确认转交的交付：`DELIVERY` 带当前有效的 `reassignment_id`，发送方为转交后的执行者，接收方为原 TASK 发起者；`reply_to` 仍指向原 TASK，项目、任务和候选约束均须匹配。
- `REVIEW` 或 `CHANGE_REQUEST` 直接回复 `DELIVERY` 时，须由该交付的接收方以 `reviewer` 角色发给交付发送方，并精确匹配交付的 `project_id`、`task_id`、`delivery_id`、`branch` 和 `candidate_commit`。
- 执行者可回复改动请求，提交绑定新 `candidate_commit` 的修正交付。绑定候选的消息须经 Git 核验其提交属于声明分支，才能通过关联影响其他消息的路由状态。历史审核仍绑定其原交付及候选，领取当前候选时仍须核验分支当前指向与候选精确一致。
- 禁止在 v2 消息头中出现权限类越权字段（如 `execution`、`branch_publication`、`issue_delivery`、`main_integration`、`force_push`、`authorized` 等）及未知字段。

## 4. 定向消息路由与状态转换

`query_agent_inbox` 先校验受信任 GitHub 作者，再校验结构与消息图关联，最后按本地 Agent 身份计算每条消息的路由状态（按如下确定性优先级判定）：

1. `invalid`：存在未知版本、未知身份、非法角色、非法字段、重复 `message_id` 或非法 `reply_to` -> 归入 `blocked_messages`。
2. `legacy_v1_unassigned`：v1 无身份消息 -> 归入 `legacy_v1_messages`，不自动认领。
3. `self_sent_context`：`sender == active_agent` -> 仅作为上下文，**绝不作为给自己的新指令**。
4. `other_recipient`：有效责任人与 `active_agent` 不同 -> 仅作线程上下文。经本地确认转出的历史责任人看到 `reassigned`；消息仍展示原始 `recipient`，另附 `effective_recipient`。
5. `cancelled`：消息本身状态为 `cancelled`/`withdrawn`，或被更晚的有效消息（`cancels == message_id` 或发送方/owner 的 `reply_to` 撤销消息）撤销。
6. `superseded`：消息本身状态为 `superseded`，或被更晚的有效消息经 `supersedes` 或显式 `status: superseded` 回复替代。较晚的有效交付也可替代旧交付，但须使用不同的 `candidate_commit`，匹配项目、任务、分支及双方身份方向，并通过回复链、共享的非空回复目标、显式 `supersedes` 或同一非空 `delivery_id` 关联。
7. `expired`：消息本身状态为 `expired`，或显式声明了 `expires_at` 且当前 UTC 时间已到达/超过该时刻（无 `expires_at` 时永不凭时间猜测）。
8. `stale_candidate`：较晚的有效 `DELIVERY` 使用不同的 `candidate_commit`，与改动请求属于同一项目、任务和分支，双方身份方向相反，且交付的回复链经过该请求。候选更新后仍保留先前审核，审核结果只适用于原交付与候选。
9. `completed`：本地交接事务状态为 `completed`，或消息本身为 `completed`/`closed`，或存在针对该消息的更晚有效 `DECISION`（`approved`/`closed`/`completed`/`accepted`）或 `REVIEW`（`approved`/`pass`）。
10. `replied`：存在更晚的有效消息由 `active_agent` 发出且 `reply_to` 指向该消息。若本地事务尚未标记 `completed`，自动加入 `reconciled_messages` 提示优先核对/对账，避免重复工作或重复发送。
11. `no_action_required`：`reply_required: false` 的纯告知类 `REVIEW`/`DECISION`/`QUESTION`。
12. `actionable`：定向给当前 Agent 且仍待处理的有效消息，附带 `reply_target`、按类型区分的 `git_verification` 与最小项目上下文。

## 5. 只读 CLI、事务恢复与跨设备边界

```sh
# 1. 只读查询定向待办（不修改本地状态或授权）
elantio inbox --agent gemini --issue 5 --repo . --format text
elantio inbox --agent chatgpt --issue 5 --repo . --format json --include-history

# 2. 执行阶段复用既有 handoff tx 租约（冻结 message_id、target_agent、project_id 等绑定）
elantio handoff tx 5 --repo . --comment-id issue_body --to claimed \
  --actor gemini --message-type TASK --message-id vl-agent-communication-pilot-20261215 \
  --target-agent gemini --project agent-communication

# 3. 生成 v2 结构化交付回执或直接交付到原 Issue
elantio delivery receipt agent-communication --repo . --schema-version 2 \
  --sender gemini --recipient chatgpt --role executor --reply-to issue_body --reply-required true
```

### 持久化位置与跨会话/跨设备并发边界
- 本地交接事务持久化于 `.elantio/local/handoff/<repo-slug>-issue-<N>.json`（受文件锁 `.vl-handoff-*.lock` 保护，不入 Git 跟踪）；离线 `--issue-json` 使用 `simulated-` 前缀完全隔离。
- **同一本地克隆 / Workspace 重启**：可通过本地事务租约（`claimed` / `in_progress` / `lease_expires_at` / `lease_token`）以及 `inbox` 的远端回复对账（`reconciled_messages`）可靠恢复未完成任务，避免重复执行。
- **不同克隆或不同设备间**：本地锁与 `.elantio/local/handoff/` 不跨机器共享，**不保证跨设备 exactly-once**；跨设备切换前应先运行只读 `elantio inbox` 核对远端是否已有有效回复，再经人工确认后领取。

## 6. 本地确认任务转交

转交以受信任作者发出的原 v2 `TASK` 为锚点，保留原评论、原始收件人和完整转交历史。转交由用户在当前宿主明确确认，且要求受信任本地执行策略允许执行。Issue 中的 `DECISION`、`owner` 声明和事件 ID 均不授予权限。此试装使用受锁保护的本地事件，避免为了记录转交而发表代拟的 Owner 评论。

```sh
elantio handoff reassign 5 --repo . --comment-id issue_body \
  --message-id vl-agent-communication-pilot-20261215 --project agent-communication \
  --from-agent gemini --to-agent codex --event-id vl-agent-communication-handoff-01 \
  --reason "用户确认 Codex 接管" --confirmed
```

原 TASK 指定 `task_id` 时同时传递 `--task`。如果旧领取或执行仍可能存活，先协调终止旧工作并确认其停止，然后使用 `--previous-stopped`。命令在原交接状态同一把锁下替换当前责任人并隔离旧租约。重试使用同一事件 ID 和字段。再次转交或回退使用新的唯一事件 ID，并以当前责任人为 `--from-agent`。租约 fencing 约束本地状态流转，外部进程仍需人工协调。

领取仍使用原 TASK 的 `--comment-id` 和 `--message-id`，以新的目标身份作为 `--actor` 与 `--target-agent`。收件箱用当前责任人计算待办；原始 `sender`、`recipient` 仅供追溯。新执行者回复原指派时使用 `handoff deliver --schema-version 2 --reply-to <原 TASK 评论 ID> --reassignment-id <事件 ID>`，并提供既有的分支、身份和发布参数。转交交付要求 GitHub `origin` 分支指向交付的完整 SHA，发件重试也复用同一条校验。有效交付在新执行者的收件箱中触发回复对账；原任务发起者对同一交付、同一候选发出的 `REVIEW` 通过后，原任务在收件箱中完成。转交记录只在此克隆持久化，其他克隆须由用户另行确认并登记同一事件及其前序链，才能解释转交交付和恢复责任人。

离线演示在 `handoff reassign` 和 `inbox` 上同样传入 `--issue-json`，交接事务查询使用 `--simulated`。线上发布只读取真实 Issue 和本地在线交接记录。
