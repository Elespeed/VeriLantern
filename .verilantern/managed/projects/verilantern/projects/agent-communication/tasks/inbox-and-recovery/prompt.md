# inbox-and-recovery

来源：GitHub Issue #5（`[V1.1 Pilot] Agent Communication：逻辑身份、定向消息路由与跨会话恢复`）。

## 原始要求
4. inbox-and-recovery：实现轻量只读 CLI（建议 verilantern inbox --agent gemini --issue N，具体参数可依据现有 CLI 设计调整），支持 JSON/可读输出、待办/阻断原因、最小上下文及回复目标。查询不能改变处理状态或授权；执行阶段继续使用已有 claim/lease/ack 机制，验证目标身份、消息 ID、任务和候选绑定；明确状态持久化位置与重启/新会话恢复的边界。同一 Workspace 重启应能恢复；不同 clone/设备间的 exactly-once 不得无证据宣称。若远端已存在有效交付回复但本地确认缺失，应优先核对/恢复，避免重复工作或重复发送。保持现有 GitHub origin/受信任策略校验，不引入后台服务。
