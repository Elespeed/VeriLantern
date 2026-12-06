# V1 设计协议

摘自 [V1 历史实施输入](../prompt.md)，保留原章节编号。

具体 CLI 实现与此设计的差异见 [运行时兼容性审计](runtime-compatibility.md)。

## 4. Workspace、Project、Task、记忆仓库

### 4.1 Workspace 布局

Workspace 是本地管理数据目录，与被管理的工程 Git repo 分开。多个 Project 可以指向同一 Git repo 的不同 scope；V1 一个 Project 关联一个 repo。源代码只有一个事实来源，不复制成多套独立工程。Workspace 自身可以由用户单独纳入 Git 管理，但运行期间不自动向远端上传日志/私有源码。

```text
workspace/
  workspace.yaml
  config/models.yaml
  config/policies.yaml
  projects/
    lpu/
      project.yaml
      inventory.yaml
      memory/
        accepted-facts.jsonl
        task-index.json
      tasks/
        t001-softmax-uvm/
          prompt.md
          task.yaml
          plan.yaml
          state.json
          spec/requirements.md
          spec/architecture.md
          research/sources.md
          artifacts/             # 计划、诊断、测试映射等非源码产物
          attempts/<node>/<attempt-id>/
          evidence/<run-id>/
          reports/final.md
          result.json            # 任务最终结果，区别于 simulator result.json
        t002-norm-verify/
    aru/                         # 可指向同一个 repo 的 ARU 子范围
  worktrees/                     # 临时独立 checkout，不进入管理仓库
  locks/                         # 运行锁、仓库锁
  knowledge/                     # 已审核的跨任务知识（V1 先本地文件）
```

RTL、TB、UVM 源码始终写入任务 Git worktree，不在管理 Task 目录另存一份权威源码。管理目录只保存产物引用、快照或报告。用户可通过 Task 路径定位 worktree 和最终提交。

Project 示例：

```yaml
schema_version: 1
id: aru
domain: digital_ic
repository:
  path: /path/to/lpu
  base_ref: main
scope:
  read: [rtl, verification, sim]
  write: [rtl/design/aru, verification/aru, sim/aru]
related_projects: [lpu]
domain_config:
  config_paths: [verilantern.toml]
  default_simulator: auto
```

路径仅为示例；实际按工程扫描和用户授权确定。规范化 repo common-dir 作为仓库身份；scope 不能自动扩大，符号链接或路径逃逸必须拒绝。Project 之间可关联但不要求构造复杂层级树；记录影响提示，不自动对关联 Project 作出验收结论。V1 同一 repo 只允许一个活跃写 Task（即使 scope 不同）；Task 内 Agent 可并行。不同 repo 可并行，受资源限制。

### 4.2 记忆分层

| 类别 | 内容 | 维护规则 |
|---|---|---|
| Task Memory | Prompt、计划、尝试、失败、决策、证据 | 每次运行持续写入；推测标明 hypothesis |
| Project Memory | 已确认的接口、环境、版本、任务结论 | 只通过 acceptance/delivery 或明确审核写入 |
| Domain Knowledge | 协议、验证规范、设计模式 | 版本化 Skill/reference；不自动吸收未经核实的模型结论 |
| Global Knowledge | 通用错误模式、工具方法 | V1 只预留目录与检索接口，不做自动学习 |

V1 通过结构化文件、标签、路径及关键字检索。Project facts 包含 source task、evidence refs、verified commit/tree、状态、时间、适用范围；代码变化时提示失效，不允许旧记忆覆盖当前 Spec。Index 可由 TaskResult 重建；禁止把 Project Memory 当成秘密仓库。大体积波形与日志默认本地保存，支持保留策略但不得删除仍被有效验收引用的证据。

## 5. 用户交互与 CLI

保留 `verilantern`，可新增 `vl` 作为同一入口别名。下列为 V1 目标命令（参数细节可由实现完善，但须统一文档与测试）：

```bash
vl workspace init ./vl-workspace
vl project create aru --workspace ./vl-workspace --repo /path/to/lpu --domain digital_ic --scope rtl/design/aru --scope verification/aru
vl project scan aru
vl project status aru
vl task create aru softmax_verify
vl task edit aru softmax_verify              # 打开 prompt.md，或手动编辑文件
vl task plan aru softmax_verify              # 仅发现、规划、校验，不修改工程源码
vl task run aru softmax_verify               # 自动 plan（若缺失）+ execute
vl task status aru softmax_verify --json
vl task resume aru softmax_verify
vl task run aru softmax_verify --from evaluation
vl task report aru softmax_verify
vl task cancel aru softmax_verify
vl task integrate aru softmax_verify         # 明确授权的集成操作，必须再检查目标分支
```

Workspace 可由 `--workspace`、环境变量或当前目录向上搜索确定，优先级必须文档化，不得猜测 repo。Task ID 唯一且分支安全；`task create` 创建不覆盖已有目录，生成 prompt 模板。`task edit` 只编辑 prompt；非交互模式允许从文件/stdin 输入。`task plan` 输出可审阅 task/plan，遇到关键歧义生成 clarification，状态 BLOCKED。`run` 默认只交付已验证的任务分支，不自动合并用户目标分支。`resume` 使用既有任务和计划版本，不静默改目标；`--from` 是重执行入口而非跳过所有必要前置条件；`cancel` 停止受管理进程并记录中断，不删除证据。

`--dry-run`（SHOULD）打印计划、工具和预期 Git 操作，不调用执行 Agent 或修改源码。新命令退出码建议 0 目标操作成功，1 已执行但验收失败，2 配置/CLI 错误，3 blocked/unknown，4 interrupted；旧命令保持原退出码。

用户只必须提供自然语言 Prompt，例如：

```markdown
ARU 已有 RTL 和一个 UVM 环境，还有普通 Softmax TB。
先用 Verilator 复用 Softmax TB 快速测试，随后用 VCS 复用并扩展 ARU UVM，
补充随机、边界和数值精度测试。保留原有 Scoreboard，不允许未经审核改变预期值。
发现 RTL 错误时自动修复；完成指定回归、独立审核并输出证据与提交记录。
```

## 6. 核心数据协议（Schema v1）

MUST：所有机器协议均具有 `schema_version`；类型、枚举、引用完整性、路径及权限由程序校验；缺失必填项、未知关键字段、重复 ID、循环依赖必须报错。通用字段与领域字段分开，领域配置由其 Schema 校验。示例均为拟定格式、非真实运行结果。

### 6.1 TaskSpec（task.yaml）——意图与约束，不是进度

Planning Agent 读取 prompt、Project、inventory、策略，提出结构化配置；程序验证、冻结并记录来源。显式用户约束优先于默认值；默认值不得覆盖更高层权限或强制验收；关键歧义阻塞。

```yaml
schema_version: 1
id: t001-softmax-verify
project_id: aru
domain: digital_ic
objective: verify                  # design | verify | debug | extend | review
entry_stage: evaluation             # auto 或生命周期阶段；具体节点由 plan 解析
summary: 验证 Softmax 并修复已确认的 RTL 错误
inputs:
  prompt: prompt.md
  references: []
acceptance:
  required_gates: [required_evaluation, regression, independent_review]
policy:
  allow_implementation_changes: true
  allow_test_changes: true          # 新增/扩展允许；已冻结测试另行保护
  protect_existing_oracles: true
  allow_spec_changes: false
  auto_integrate: false
budget:
  max_refinement_attempts: 10
  max_no_progress_attempts: 3
  max_agent_calls: 30
  max_wall_seconds: 3600
domain_config:
  target: softmax
  verification:
    stages:
      - id: smoke
        method: sv_tb
        strategy: reuse
        environment_id: softmax_tb
        simulator: verilator
        target_ids: [softmax_smoke]
        required: true
      - id: regression
        method: uvm
        strategy: extend
        environment_id: aru_uvm
        simulator: vcs
        target_ids: [softmax_random, softmax_boundary]
        depends_on: [smoke]
        required: true
```

`objective` 描述目标，`entry_stage` 描述现状入口，不等于验证方法。`method` 为 sv_tb/uvm；用户表达 auto/mixed 时 Planning 将其展开成实际阶段，不允许未解析的 auto/mixed 进入执行。`strategy` 为 reuse/extend/create；create 在 plan 中声明新环境 ID 和接口。`simulator` 必须解析成注册后端；若用户未指定可自动选择并记录理由。`target_ids` 对应 inventory 或待生成 target；在执行前绑定实际配置，禁止空测试集通过。预算默认值仅示例，可配置；时间、并发及 Agent 调用上限由程序强制。token 预算仅在后端提供可信计量时启用，否则标记未知，不假装硬限制。

### 6.2 Inventory（inventory.yaml）——当前工程资源

```yaml
schema_version: 1
project_id: aru
observed_commit: '<full git commit>'
resources:
  - id: softmax_tb
    kind: verification_environment
    status: discovered
    method: sv_tb
    top: softmax_tb
    supported_simulators: [verilator]
    targets:
      - id: softmax_smoke
        config: verilantern.toml
        target: softmax_smoke
  - id: aru_uvm
    kind: verification_environment
    status: discovered
    method: uvm
    top: aru_uvm_tb
    supported_simulators: [vcs]
    targets: []
capabilities:
  verilator:
    status: available
    version: '<actual version>'
  vcs:
    status: unknown
```

扫描优先读取真实 TOML、filelist、可信 Make target/脚本、模块与 UVM 类；启发式发现需附路径及置信度，不把文件名猜测当作可运行配置。工具检测包括 executable、version、必要依赖（UVM_HOME 等），商业许可证能否使用以受控执行为准。资源状态 `discovered/validated/unavailable/unknown`；发现并不等于验证通过。inventory 指纹和生成时间用于失效判断；运行时重新核查。

### 6.3 Plan（plan.yaml）——可执行图

计划节点来自领域注册表，而不是让 Agent 发明任意可执行 Python 或 shell。每个节点声明依赖、处理器、角色、输入/输出、检查、写范围、资源预算。实际 plan 必须解析所有输入引用；下面为设计任务图示例。

```yaml
schema_version: 1
revision: 1
workflow_id: digital_ic.design
nodes:
  - id: planning
    handler: ic.plan
    stage: planning
    role: planning
    depends_on: []
    gates: [spec_valid]
  - id: implementation
    handler: ic.rtl
    stage: implementation
    role: design
    depends_on: [planning]
    gates: [patch_policy, implementation_artifacts]
  - id: verification
    handler: ic.verification
    stage: implementation
    role: verification
    depends_on: [planning]
    gates: [patch_policy, verification_artifacts]
  - id: evaluation
    handler: ic.evaluate
    stage: evaluation
    depends_on: [implementation, verification]
    gates: [required_evaluation]
  - id: regression
    handler: ic.regression
    stage: evaluation
    depends_on: [evaluation]
    gates: [regression]
  - id: review
    handler: ic.review
    stage: acceptance
    role: review
    depends_on: [regression]
    gates: [independent_review]
  - id: delivery
    handler: core.deliver
    stage: delivery
    depends_on: [review]
    gates: [evidence_provenance]
```

实际规划分两段：bootstrap 先执行 discovery 和 Planning Agent，生成 TaskSpec、Spec 草案与 Plan；上例 `planning` 节点用于确认冻结规范（复用 bootstrap 产物，不重复调用 Agent，必要时完善）。TaskSpec 与 Plan 的哈希在冻结时记录。反馈循环由引擎的 refinement 控制器在 DAG 外处理，不在静态图中加入环。节点注册表定义强制依赖和允许入口，Agent 不能删除 mandatory gate。重新规划必须生成新 revision，保留旧版本、原因和影响范围。

### 6.4 State（state.json）——引擎唯一权威状态

```json
{
  "schema_version": 1,
  "task_id": "t001-softmax-verify",
  "plan_revision": 1,
  "revision": 12,
  "status": "running",
  "nodes": {
    "planning": {"status": "completed", "attempt": 1, "input_hash": "<sha256>"},
    "evaluation": {"status": "running", "attempt": 2, "attempt_id": "a002"}
  },
  "git": {"base_commit": "<full sha>", "integration_head": "<full sha>"},
  "budget_used": {"agent_calls": 4, "refinement_attempts": 1}
}
```

真实状态须包含完整节点表、尝试 ID、开始/结束时间、输入与输出哈希、gate 结果、证据引用、失败分类、待执行 Git 操作、后端会话 ID（如支持）、状态修订号。只由引擎写入；Agent 提交报告，不直接勾选 completed。采用单写者锁、同目录临时文件 + fsync/原子 replace（按平台支持）；追加事件日志用于审计而非另一个权威状态库。崩溃后依据 state 与真实 Git/产物状态对账，不仅依赖日志最后一行。

### 6.5 AgentResult / Evidence / TaskResult

AgentResult 是不可信的候选输出，必须经过 Schema、路径、权限、证据和 gate 检查。例如：

```json
{
  "schema_version": 1,
  "node_id": "implementation",
  "attempt_id": "a001",
  "role": "design",
  "status": "submitted",
  "summary": "实现 Softmax 数据通路",
  "artifacts": [{"path": "rtl/design/aru/softmax.sv", "kind": "source"}],
  "claims": [{"text": "处理了边界输入", "evidence_refs": []}],
  "requests": []
}
```

`status` 可为 submitted/blocked/error；不允许 Agent 输出 completed 作为可信判定。Claims 未附证据时标注未证实。引擎自己计算 artifact hash、记录 Git diff 和权限检查结果。Agent 可请求额外资源、澄清、重新规划或变更 oracle；不能自行获得授权。

Evidence manifest 至少包含 run ID、task/node/attempt、source commit 与 tree、相关输入/配置/依赖哈希、具体工具和版本、argv/cwd、时间、seed、测试目标、exit code、原始结果和日志路径、结构化 verdict、来源（real/mock/manual）、可用性与完整性。Agent 执行记录另附 backend 版本、请求 profile、实际模型/推理强度（若可观测）、skill hash、session ID；不可观测字段使用 null/unknown，不伪造。

TaskResult 示例：

```json
{
  "schema_version": 1,
  "task_id": "t001-softmax-verify",
  "status": "completed",
  "integration_status": "ready",
  "git": {
    "base_commit": "<full sha>",
    "verified_commit": "<full sha>",
    "verified_tree": "<full tree sha>",
    "merged_commit": null
  },
  "acceptance": {"verdict": "pass", "gate_ids": ["required_evaluation", "regression", "independent_review"]},
  "evidence_refs": ["evidence/run-001/manifest.json"],
  "report": "reports/final.md",
  "limitations": []
}
```

Task completed 表示指定目标及门禁完成，integration ready 不等于 merged。实际 gate 记录应包含每个结果及引用、统计、未测需求与警告。未授权的集成不得标记 merged。
