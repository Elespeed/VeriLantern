# 阶段 B 真实新会话跨会话端到端闭环试点报告

- **试点状态**：`completed`
- **独立会话模型**：`gpt-6.2-sol (medium)`（零旧聊天历史注入，仅提供隔离仓库路径、Issue #42 快照与显式会话授权）
- **引擎源码基线**：`0cb715bffda0431c4d09d38e6c9fa3f37aea21c4`（试点期间由 `1633024` 推进至 `0cb715b`；最终冻结源码 `6ea13d8585c600f7e8865a0001ecdfde6d46a883` 仅额外修复 `test_review_protocol.py` 与 `test_publication.py` 测试用例，零 `src/` 改动）
- **沙盒仓库 / 裸远端**：隔离临时目录（离线 Issue 快照 + 本地裸远端 `origin.git`；未向真实 GitHub 仓库发测试评论）

## 闭环实测结果

1. **Issue #42 交接恢复与事务状态机**：
   - 自动跳过已有效完成的 `t-done`，定位待办 `t-todo` 并构建最小脱敏上下文。
   - `handoff issue 42 --ack` 登记 `tx_state=received`（非 `completed`）；`handoff tx` 按 `claimed -> in_progress -> completed` 推进并强制 `lease_token`。
2. **受控小任务端到端实施、验证、审核、发布与回执**：
   - 使用仓库级受信任策略进入 `running`（未重复传 `--authorized`），实现 `clamp(value, low, high)` 及单测并提交冻结源码 `f8db4d117c2710be47e68a03095ea96d4eb35db7`。
   - L2 受控回归 **7/7 通过**，结构化审核登记为 `pass`，`t-todo` 标记 `completed`，`capabilities.json` 重建与校验通过。
   - 通过 `publish branch --write-evidence` 非强制发布 `feat/pilot-task` 至裸远端，核验 `remote_sha == local_sha == 83c7c35cead855167b8a3d84b95fb8a951d58240`；`main_integration` 与 `force_push` 全程保持禁用。
   - 生成确定性 `delivery receipt`（YAML 协议块、发布核验与 `local_ledger_verified` 均通过；项目级因跳过旧 `t-done` 保留历史候选绑定而准确标 `incomplete`）。
3. **三项异常边界实测通过**：
   - **3a 中断恢复与重复指令**：`9001` 完成后重复恢复返回 `already_processed` 且拒绝 `--force-recover` 重复领取；`9002` 过期租约由接管者恢复并颁发新令牌，旧令牌被拒绝。
   - **3b 远端分叉冲突**：本地与远端分叉时 `publish branch` 返回 `status=conflict` / `reason=remote_branch_diverged`，远端引用 `e177c7558de3cd7a24726d58f0026c04fa123ce1` 未被覆盖。
   - **3c 跨机器新克隆信任边界**：无 `.verilantern/local/` 的独立新克隆拒绝自声明账本并降级为 `unverified_portable_claim`（`trusted_as_engine_executed=False`）；本机重跑 L2 后新回执升级为 `local_ledger_verified`。
