# delivery-acceptance 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 真实自举验收，覆盖阶段 B 全部能力及跨平台回归（Windows + WSL），复用 `project verify` L1/L2/L3 与 `project audit`。
- 真实新会话试点使用最终阶段 B 候选版本，仅提供仓库与 Issue 编号及必要用户授权，不注入旧聊天；至少完成一次受控小任务从读取请求、恢复、实施、验证、推送到原 Issue 交付的闭环。
- 实测中断与重复指令、远端冲突及跨机器证据信任边界；未实测不得标记通过。
- 保留历史六项 `pending_acceptance`，不把 UVM skip 当 pass；同步更新 Skill 与文档并在 Issue #2 发布结构化 `DELIVERY`。
