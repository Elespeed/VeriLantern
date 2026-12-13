# 阶段 A R3：workflow-automation 收尾与自举重验收原始要求（摘自 Issue #1 Comment `7668294117`）

- 对应交付 Issue：[VL][DELIVERY] workflow-automation (#1)
- 上游评论 ID：`7668294117`（`reply_to: 7655011049`，`delivery_id: workflow-automation-stage-a-r3`，`reviewer: chatgpt`）
- 基线候选提交：`647aaff35e0f1238c48770e212c4faf5d5288322`（冻结源码：`5f40d57a8fbb27bc9aa467e2bc1ed76e33e08f36`，分支：`feat/workflow-automation`）
- 发布者：`Elespeed`（2026-12-13T07:36:00Z，项目负责人已确认）

## 原始 CHANGE_REQUEST 全文

### F001 [major]：使用新框架重新验收自身
- `dependency-scheduler` 等 Task 仍保存 `head_commit=2446c893...`、`clean=false` 的旧审核回执；新规则不允许这些记录作为新验收依据。旧 `upstream_fingerprints` 亦可能与新版算法不匹配。
- 对真实 `workflow-automation` 的全部 6 个 Task 执行 `status`/`doctor`/`project schedule`、证据版本校验及状态一致性检查，记录实际输出，不能仅以临时 fixture 测试代替。
- 通过现有生命周期和真实重验收刷新有效记录；保留原始历史，不伪造旧快照、不直接手改 pass 或指纹。可在合理的证据覆盖映射下复用同一冻结版本的真实测试运行；不要要求每个 Task 重复跑全量回归。解决证据更新、上游指纹及最终交付之间的循环依赖。
- 原有 6 项历史 `pending_acceptance`（`v1/p4..p7`、`v1/self-hosting-refactor`、`self-hosting/incremental-sync`）保持只读，不能为通过检查而升级其状态。

### F002 [major]：真实源码作用域映射
- 当前 `dependency-scheduler/task.yaml` 未登记具体源码作用域，`automation-acceptance/collected.json` 的 `scoped_source_sha256` 为空。
- 为本 Project 的 6 个 Task 建立必要且实际有效的实现、测试、接口与共享依赖映射，优先复用现有 `task.yaml`、`binding` 和 Git 作用域机制；说明系统验收的覆盖范围。
- 证明实际 Task 的相关源码变更（在隔离副本中进行）可触发相应证据失效及下游阻断，而无关修改不会无意义地使整个工程失效。
- 为阶段 B `capability-registry` 预留复用这些映射的方式，不重复登记相同路径；本轮不提前实现能力地图。

### F003 [major]：区分真实执行回执与外部报告导入
- `collect_evidence` 采集 JUnit 的时间戳、哈希和历史记录，并不能单独证明报告由当前快照的测试执行产生。首次导入旧报告时尤其如此。
- 优先复用已有 Python/Verilator 执行器及运行回执，增加最小必要的受控执行证据链：冻结源码、执行命令、环境、起止版本/状态、实际退出码、原始产物哈希、运行 ID。区分 `engine_executed` 与 `imported`/`unverified` 等证据来源；外部报告可保留，但不能仅凭 mtime 和 hash 冒充引擎执行证据。明确本地信任边界，不要求在本轮新增外部签名或复杂证明系统。
- 增加针对旧报告首次导入、执行期间源码漂移、失败或全部跳过等场景的测试。不得伪造真实运行或历史记录。

### F004 [验收增强]：旧功能冒烟与分层回归（项目负责人新增要求）
- 将“框架升级不得破坏旧功能”作为持续验收门禁，优先复用现有测试套件、运行入口与领域验证目标；不要另造重复测试框架。
- L1 smoke：快速、确定性地覆盖核心既有功能（Git/资源生命周期、Project/Task 建档、状态/调度、上下文/恢复、预算、已有仿真及调试入口）；明确可执行条件及跳过原因。
- L2 targeted regression：覆盖本轮修复和影响的旧功能，在 Task 验收前运行。
- L3 full regression：阶段/Project 最终交付前针对冻结源码在 Windows 与 WSL 运行现有全量回归，记录基线、通过/失败/跳过、命令、环境、候选版本及原始结果。`UVM_HOME` 等不可用应明确报告，不把 skip 当 pass。
- 将分层测试入口与 self-hosting gate 写入现有工程管理 Skill/验收流程，确保以后新增功能也使用同一机制；日常冒烟保持轻量，避免每个小改动都重复全量回归。

### F005 [验收增强]：跨 Agent 全新会话恢复与 Issue 交接
项目负责人希望关闭旧 Agent 窗口、新开 Gemini/Codex 窗口后，只需输入“VeriLantern，继续 Issue #1”，无需复制旧对话或完整交付报告，即可继续。
- 先审计当前 Skill、托管状态、context builder、Git 分支与 Issue 的能力。当前尚未实现完整的 `github-handoff`，因此不要假设会自动发现 Issue 或后台唤醒。
- 本轮仅补最小可行的人工触发入口：新会话依据仓库和 Issue 编号读取 Issue 正文与评论（可复用已安装的 `gh` CLI/授权连接器；无工具或权限时显式报错），核验 repo/project、最新有效 `DELIVERY`/`CHANGE_REQUEST`、完整候选 SHA、远端分支与本地工作树状态，检查消息来源与用户已授予权限。不要把任意 Issue 评论当作授权。
- 通过现有 `status`/`doctor`/`task context`/恢复流程重建必要上下文，优先读取未完成 Task 和证据，不盲读全仓，不重复执行已完成且仍有效的节点；若分支冲突或版本不符，停止并报告。记录已处理评论 ID 或等价持久化交接标识以防重复执行；本轮可用简洁的持久化记录，阶段 B 再统一为正式协议。
- 更新现有激活 Skill 的最小使用说明，并进行真实独立新会话/新 Agent 进程试点：只提供仓库位置、必要授权与 Issue #1，不注入本次聊天全文、不共享旧会话隐藏上下文；验证其可以识别 R3 请求、定位正确版本及待办、恢复状态。保留可核查的输入/输出与执行记录。如果只能模拟，标记 `simulated`/未真实验收，并说明缺口，不声称真实跨会话通过。
- 不新增后台轮询、Webhook、消息服务器或自动唤醒；完整 `github-handoff` 仍属于阶段 B。

### R3 发布与退出条件
1. 先验证以上发现是否成立，实施最小必要修复并说明取舍。通过真实工程自举门禁：新框架也必须能管理和验收自身。
2. 处理冻结源码、真实执行证据、各 Task 审核/指纹与交付提交的版本一致性，保留历史，独立审核最终实际候选；执行 L1/L2/L3 必要测试。可在后续交付阶段迭代非阻塞优化，不无限扩展 A。
3. 正常提交并非强制推送 `feat/workflow-automation`，核验远端 SHA；在本 Issue 下追加 `DELIVERY`（R3，`reply_to` 指向本评论），报告 F001–F005 的处理情况、实际测试与跨会话试点证据、冻结源码/交付 SHA、残留限制。不得将未实现或未验证事项写为完成。
4. 本次授权仅限该开发分支提交、正常推送及本 Issue 评论；禁止合并/直接推送 `main`、force push、删除分支。阶段 B 仍待外部审核及用户显式集成授权。
5. 聊天最终仅返回 Issue 链接、分支、候选 SHA、当前状态及必要授权；不要重复粘贴完整报告。
