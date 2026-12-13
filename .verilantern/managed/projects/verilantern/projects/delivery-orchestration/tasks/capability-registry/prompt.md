# capability-registry 原始需求

来源：`Elespeed/VeriLantern#1` `comment_id=7671381422`（阶段 B 指令）。

- 面向 Agent 的紧凑能力地图。优先复用 R3 `task.yaml` 的 `capability_id`/`capability_ids`、`implementation_files`/`interface_files`/`test_files`/`shared_dependencies` 与 `scheduler.resolve_task_scope`。
- 支持多能力对多任务，采用 `.verilantern/capabilities.yaml` 登记无法自动推导的语义与关联，派生索引 `.verilantern/capabilities.json` 完全可重建，不重复维护源码映射。
- 按源码、接口、测试覆盖、版本绑定、环境、审核、集成与证据新鲜度确定多维状态；无证据为 `unknown`/`planned`，旧证据为 `stale`；绝不仅凭文件存在或 `completed` 判定通过。
- 提供查询、`check`、`rebuild` 与增量刷新，接入现有 `lifecycle`/`status`/`doctor`，重复运行零无意义 Diff；README 只保留简短索引；能力地图与项目进度是不同视图，不成为新的手工状态库。
