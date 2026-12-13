# global-policy 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 仓库级统一配置，默认不重复设置 Task 级授权。
- 区分候选配置（仓库内受版本控制、不可自行扩大权限）和受信任授权（仓库外/本地隔离存储，按仓库指纹隔离）。
- 禁止候选分支自行扩大权限；检测到候选配置越权声明时显式告警/拦截。
- 用户明确允许未来正常开发分支发布与关联 Issue 交付，但不授权阶段 B 自动合并 `main`。
- 配置与实际门禁（`scheduler`、`lifecycle`、`branch-publication`、`github-handoff`、`doctor`）完全一致。
