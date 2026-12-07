# P2 Git 与真实执行 · 历史输入摘录

原始来源为 [V1 实施输入 §17](../../prompt.md#17-实施路线与建议提交)。以下保留原路线表及此前任务记录中的需求摘录。

- 实施内容：worktree、diff policy、commit、provenance、Verilator adapter
- 退出条件：已有 counter 通过真实 run；失败/unknown 分类正确；越权被拒
- 既有任务需求摘要：隔离任务工作树，验证路径及冻结策略，记录源码、配置与日志的版本证据。
