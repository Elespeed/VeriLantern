# Issue #5 真实跨 Agent 接管验收

## 恢复节点

- 用户在 Codex 会话中明确接管，原因是 Gemini 模型额度耗尽。当前执行身份为 `codex`，Issue 原指派与既有试点中的 `gemini` 保持原样。执行权限来自当前会话和本地受信任策略。
- 接管时分支为 `gemini/agent-communication-pilot`，源码提交为 `159c3910c88251f2e12980d0efe44c023d2e02d6`，基线为 `04e0cd297062277554533865fe8f5862499bfc27`。原工作树没有已跟踪改动，未跟踪内容为两个试点文件和两份运行目录。接管沿用原分支、Project 与五个 Task。
- Gemini 已实现身份注册、v1/v2 协议、定向路由、只读 inbox、既有租约复用及交付消息生成，并补充了文档、测试和试点。提交和实际测试证据表明恢复节点在 `regression-acceptance/regression`，具体是 Windows L3 已结束、WSL L3 中断、结构化证据与交付未收口。

## 核验与补做

- Windows L3（Gemini）回执 `20261215T133341-8d3d7cb38d` 通过 `verification.verify_execution_receipt`，校验本地运行账本、源码快照、日志和 JUnit 哈希。Python 3.13.3、pytest 9.2.0，426 通过、0 失败、20 跳过（Verilator、UVM 或目录符号链接权限）。复用该回执，无需重跑 Windows L3。
- WSL L3（Gemini）目录 `20261215T135120-c418dbc7bf` 的 `receipt.json` 与 `junit.xml` 均为 0 字节，日志停在部分测试，且没有本地运行账本。原始产物保留，仅用于确认中断位置。pytest 不能从该日志续跑，需要重新执行 WSL 全量回归。
- Codex 通过 `project verify agent-communication --repo . --tier l1 --task regression-acceptance --require-clean-source` 补跑 Windows 冒烟，26 通过、0 失败、3 跳过。Git for Windows 2.50.1。
- Codex 首次 WSL 重跑 `20261215T140643-29d25cf225` 的 pytest 为 441 通过、0 失败、5 跳过，但引擎报告 `isolated_worktree_git_probe_failed` 等错误，回执无效。同一 Git 仓库同时运行了 Windows L1 和 WSL L3。Windows 的 `git worktree list --porcelain` 将实际仍在运行的 WSL 工作树标为 `prunable gitdir file points to non-existent location`，与 Windows 清理阶段的 `git worktree prune` 解释一致。串行重跑以验证，首轮失败回执保留。
- Codex 在 WSL 单独执行 `PYTHONPATH=src VERILANTERN_AGENT=codex python3 -m verilantern project verify agent-communication --repo . --tier l3 --task regression-acceptance --require-clean-source --timeout 2400`，回执 `20261215T141131-cb2b579f7f` 通过本地账本、源码快照及两项产物哈希核验。Python 3.10.12、pytest 9.2.0、Verilator 5.048，441 通过、0 失败、5 跳过（未配置 `UVM_HOME`）。
- 用 `lifecycle.collect_evidence` 和 `lifecycle.generate_report` 将双环境 L3 回执绑定到五个 Task。用生命周期 CLI 将调度首项 `identity-registry` 登记到 `pending_acceptance`，操作者为 `codex`。下游待上游审核后的生命周期流转。
- `project audit agent-communication --repo . --mode strict` 退出码为 3，详见 `codex-strict-audit.json`。五个任务缺少独立审核回执，严格审计因此也未将已独立核验的双环境执行回执计入汇总。整体验收待 GPT 审核和后续状态流转。
- 只读资料核对由 T3 Code 的 Codex provider 委派给 GPT-6 Luna High，实际模型及思考等级由子会话报告为 GPT-6 Luna High，用量 `unknown`。范围为 Issue、提交、协议与交付差距，不构成 GPT 独立验收。

## 恢复能力与边界

- `codex-takeover-inbox.json` 记录清除 `VERILANTERN_*` 环境变量后的实际 Issue 查询。Codex 看到原指派属于另一接收方，Gemini 视角还能找到原指派。查询前后本地 handoff JSON 哈希一致。原 Issue 无可转移的已认领租约，未修改历史发件人或接收人。
- 五个 Task 在接管时均为 `draft`，调度推荐从设计开始，无法从工作树、日志及未归档的 pytest 运行自动推断真实节点。`task recover --reconcile-only --actor codex` 未发现待恢复的状态事务。`task start` 返回 `runtime_workspace_required`，现有托管任务未发现可用运行时绑定。逐任务验收通过引擎证据和门禁继续。
- 现有协议会拒绝 `codex -> chatgpt` 直接以 `reply_to: issue_body` 回复 `chatgpt -> gemini` 的原指派，诊断为 `reply_to_identity_mismatch`。离线验证见 `codex-delivery-routing-preflight.json`。交付使用原 Issue 上独立的 v2 消息，并在正文引用原指派。原指派不会由该消息自动关闭。如需在路由状态中关闭原指派，仍需原消息参与者或符合现有协议的 Owner 裁决。
- 人工输入实际只需本次请求提供的中断原因、接管授权、执行身份与回复目标。候选分支、SHA、已完成能力和回归中断位置均由 Git、代码与证据定位。未重复建档或开发。缺失可用回执的 WSL 回归进行了两次重跑，另执行一次恢复验证和 Windows 冒烟。
