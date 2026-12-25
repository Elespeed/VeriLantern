# delivery-receipt 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- Python 引擎从现有 Task 状态、受控运行回执、审核协议与 Git 发布记录生成紧凑、结构化交付信息（JSON 与 Markdown/YAML 协议块）。
- 客观事实（任务状态、版本 SHA、测试 passed/failed/skipped、信任等级、环境、审核结论、发布回执、预算用量）完全自动生成，Agent 仅补充语义分析。
- 未知用量记 `unknown`，跳过（skipped）与通过（passed）严格分开，绝不混淆。
