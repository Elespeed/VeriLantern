# protocol-extension

来源：GitHub Issue #5（`[V1.1 Pilot] Agent Communication：逻辑身份、定向消息路由与跨会话恢复`）。

## 原始要求
2. protocol-extension：制定并文档化版本化 YAML 消息协议，保留 v1 原字段和行为；v2 新增 sender、recipient、role、message_id、reply_required，沿用 project_id、delivery_id、candidate_commit、reply_to 等既有语义。支持 TASK 以及原有五类消息。明确各类型必填字段、状态与回复语义；初始 TASK 可尚无候选 commit，交付/审核仍必须严格绑定候选版本。规定 reply_to 使用现有 issue_body 或实际评论 ID，拒绝自引用、前向、跨任务/错误身份引用及重复/冲突 message_id。未知版本、未知身份、非法字段须安全阻断/报告。
