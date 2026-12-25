请接管 Gemini 尚未完成的 VeriLantern 开发任务。

Gemini 因模型额度耗尽而中断工作，目前 Agent Communication 功能正在开发中。

任务来源：https://github.com/Elespeed/VeriLantern/issues/5

要求：

1. 首先读取 AGENTS.md 和 VeriLantern Skill，遵循现有工作流。
2. 检查当前 Git 分支、工作树、未提交修改、已有提交，以及 `.verilantern/` 中保存的 Project、Task、状态和测试证据。
3. 识别 Gemini 已经完成的工作、正在进行的任务以及剩余任务。不要重新创建 Project，不要从头开发，不要丢弃 Gemini 的未提交成果。
4. 根据实际代码与测试证据核验已有成果，不要仅依赖状态文件中的完成标记。
5. 将本次执行者身份由 Gemini 变更为 Codex，记录交接原因与恢复节点。保留 Gemini 的历史贡献和消息身份，不修改历史记录。
6. 从中断位置继续执行 Issue #5 的剩余任务，遵循原有模型委派策略、权限门禁和验收标准。
7. 完成后在原 Issue 回复 GPT，发送方标记为 codex，接收方为 chatgpt，并说明 Gemini 与 Codex 各自完成的工作。
8. 保持独立开发分支，等待 GPT 独立审核，不自行合并 main。

另外，请将此次真实的跨 Agent 接管过程作为 VeriLantern 恢复能力的额外验收案例，记录恢复过程中遇到的问题、需要人工提供的信息以及是否发生重复工作。

如果现有框架无法完整恢复上下文，请明确记录缺陷，再根据实际工程状态继续开发，不要隐瞒问题。

子agent
- 常规开发任务使用 GPT-6.2 Sol Low。
- 复杂开发、架构设计和关键审核使用 GPT-6.2 Sol Medium。
- 资料调查、只读分析和低风险任务使用 GPT-6 Luna High。
- 极其难解决，常规模型失败的情况下用GPT-6.3 Astra Medium
