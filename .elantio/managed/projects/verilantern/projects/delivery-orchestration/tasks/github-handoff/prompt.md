# github-handoff 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 复用现有手动触发 `handoff issue` CLI 与 Skill，补齐关联 Issue 自动创建/查找/发布与评论协议。
- 固定标题 `[VL][DELIVERY] <project>[/<task>]`；统一解析 `DELIVERY`/`REVIEW`/`CHANGE_REQUEST`/`QUESTION`/`DECISION` 及稳定 ID、版本、`reply_to` 关系。
- 明确 `received`/`claimed`/`in_progress`/`completed`/`failed` 交接事务状态，区分 `ack` 与任务完成，支持崩溃恢复且重复评论不会重复执行。
- 校验可信来源、仓库策略授权、候选 SHA 与本地状态；Push 成功但 Issue 发布失败时支持独立重试。
- 禁止把 Issue 评论本身当成操作权限；保持人工唤起，不开发后台轮询、Webhook、消息服务器或自动 Agent 唤醒。
