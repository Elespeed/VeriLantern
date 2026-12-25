# 仓库文档与 V1 运行时协议

以下审计以 `2de343b` 为基线。 [V1 设计协议](protocols.md)描述目标架构，当前实现以这里引用的代码为准。

| 对象 | 仓库工程文档 | V1 运行时 |
|---|---|---|
| Workspace | 记录随产品仓库和 Git 版本保存 | `vl init` 建立含 `workspace.yaml` 的独立根目录。按显式路径、环境变量或上级目录定位。注册时拒绝 Git 仓库与 Workspace 相互嵌套。 |
| Project | `project.yaml` 登记父子项目、范围说明和任务路径 | 平铺 `projects/<id>/project.yaml`。严格校验 `id`、`domain`、`repository` 和 `scope`，绑定 Git 仓库身份、基准提交和读写子路径。 |
| Task | `prompt.md` 保存输入，`task.yaml` 记录目标与任务间依赖 | 用 CLI 创建 `projects/<id>/tasks/<id>/`，初始写入 `prompt.md` 和 `state.json`。规划再生成绑定输入和执行策略的 TaskSpec。 |
| Plan | 项目计划描述 Task 依赖和验收映射。任务计划描述 Node 依赖及人工门禁。 | 通用 fixture 校验 `task_id`、`revision`、`workflow_id`、注册 handler、角色、门禁和图闭包。IC 规划写出独立版本的 `task.yaml` 和 `plan.yaml` 快照，由领域入口消费。 |
| State | 任务状态由工程记录维护。项目 `status.json` 汇总状态引用。 | 引擎以锁和原子写维护 `state.json`，校验任务 ID、revision、节点及活跃与归档输入。IC 交付另有报告与交付回执。 |
| Memory | `accepted-facts.jsonl` 保存有来源的已验证事实 | IC 交付维护 Workspace 注册项目的记忆索引，记录交付状态。 |

实现入口包括 [CLI](../../../../../../../src/verilantern/task_cli.py)、[注册和存储](../../../../../../../src/verilantern/core/storage.py)、[计划校验](../../../../../../../src/verilantern/core/plan.py)、[执行和恢复](../../../../../../../src/verilantern/core/engine.py)、[IC 规划](../../../../../../../src/verilantern/domains/digital_ic/planning.py)和 [IC 交付](../../../../../../../src/verilantern/domains/digital_ic/delivery.py)。

仓库 YAML 的 `kind: documentation-*` 标记表示工程记录。它的版本号独立于运行时 Schema。直接复制到 Workspace 或更改扩展名仍无法通过运行时校验。

后续导入先在仓库外注册 Workspace 和 Project，显式绑定源提交、文档任务 ID 和授权目录。再用受支持的领域规划器从可追溯的 Prompt 生成运行时 TaskSpec 和 Plan，经 Schema 和证据门禁后执行。输出以提交、运行 ID 和证据摘要回链文档，历史状态保持原有来源。嵌套 Project 可以先映射为不同的平铺注册 ID，保留显式映射。实际导入、软件执行与端到端试点已登记为[独立任务](../../self-hosting/README.md)。
