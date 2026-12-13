# branch-publication 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 复用现有 Git 生命周期，实现安全、非强制的候选分支发布流程。
- 发布前核验完整远端 SHA、工作树状态、受保护分支禁止、敏感信息与发布范围，拒绝 force push 与受保护分支推送。
- 持久化发布回执（分支、本地/远端完整 SHA、提交范围、状态与尝试次数），支持网络失败、远端冲突与重复调用的独立安全重试。
- 严格区分候选分支发布（publication）与主干集成（integration）。
