# P4 从零设计闭环 · 历史输入摘录

原始来源为 [V1 实施输入 §17](../../prompt.md#17-实施路线与建议提交)。以下保留原路线表及此前任务记录中的需求摘录。

- 实施内容：冻结 Spec、RTL 与 Verification 独立、普通 TB/UVM、混合 stage、集成
- 退出条件：counter/FIFO 端到端，UVM 能力检测及真实环境测试
- 既有任务需求摘要：冻结公共契约，隔离 Design 与 Verification，串行集成并执行普通 TB、UVM 与注册商业工具。
