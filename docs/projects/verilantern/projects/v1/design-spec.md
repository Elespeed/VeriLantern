# VeriLantern V1 — 通用多智能体工程工作流设计与实施规范

> **Task-Driven, Evidence-Guided, Multi-Agent Engineering Framework**  
> 文档版本：1.0（实施提案）｜目标仓库：[Elespeed/VeriLantern](https://github.com/Elespeed/VeriLantern)  
> 读者：项目维护者、Codex Coding Agent。本文是拟实现规范，不是已完成的功能清单。

## 0. 给 Codex 的实施指令

以当前仓库为基线，按照本文实现 VeriLantern V1。不要只生成目录、空接口、设计说明或演示输出；每个里程碑必须有可执行的代码、测试和可复现结果。优先复用现有 Verilator 执行、日志判定、波形查询、配置和 Debug Skill，不得为了美观重写成熟功能。

执行原则：

1. 首先读取仓库 `README.md`、`pyproject.toml`、`src/verilantern/`、`skills/`、`examples/`、`tests/`，记录实际 HEAD、当前分支、工作区状态、依赖和原有测试结果；以本地源码为准，不假设本文审阅的公开版本一定是最新版本。
2. 在明确授权的开发分支工作；不得清除用户未提交修改、自动切换用户工作目录、强制推送或自动合并 main。若当前工作区不安全，使用独立 worktree 或报告阻塞。
3. 按第 17 节阶段实施，先完成一条真实的纵向链路，再扩展能力。每阶段结束执行相关测试、记录缺口并提交独立、可审查的变更。
4. 本文中的 MUST 表示 V1 必须实现；SHOULD 表示建议实现，若延期需说明；MAY 表示可选。目录和伪代码不是要求照抄；若需改变协议，应更新规范、迁移策略与测试，不得悄悄降低验收标准。
5. 实际可用的 Codex CLI、EDA 工具及许可证必须检测。缺失时提供明确 BLOCKED/UNKNOWN 状态和可复现命令，不得伪造通过结果；模拟后端的测试结果必须明确标注。
6. 最终交付代码、测试、使用指南、示例任务、架构说明、验收报告，以及真实运行结果和未完成事项。不得以「框架已经写好」代替端到端验证。

---

## 1. 产品定位、范围与通用生命周期

### 1.1 定位

VeriLantern 是管理工程任务的执行系统，而非单一聊天 Agent。用户描述目标，框架发现资源、生成可执行计划、调度 Agent 和工具、检查证据、处理失败、维护版本并交付结果。Agent 的判断具有不确定性；流程约束、状态持久化、证据记录和提交操作应由程序控制。

统一原则：**Deterministic Workflow + Probabilistic Intelligence + Verifiable Evidence**。

### 1.2 通用工程生命周期（逻辑分类，不是固定流水线）

| 阶段 | 通用含义 | 数字 IC | AI 算子 | ROS 机器人 / 物理建模 |
|---|---|---|---|---|
| Intake | 接收意图、目标及约束 | 电路需求 | 算子接口与目标 | 控制目标 / 研究问题 |
| Discovery | 获取当前工程、工具、数据和参考资料 | RTL、TB、协议 | 算法、环境、数据类型 | 传感器、环境、物理参数 |
| Planning | 明确契约、方法、风险与验收标准 | 微架构、验证计划 | 算法与并行策略 | 控制方案、数学模型 |
| Implementation | 构造或修改产物 | SystemVerilog | C++、CUDA、Python | ROS 节点、数值模型 |
| Evaluation | 运行检查、实验、测量 | Lint、仿真、回归 | 精度、性能、测试 | 仿真、轨迹、收敛性 |
| Refinement | 定位差距、修复或优化 | 波形 Debug | 数值误差、性能修正 | 参数调整、模型修正 |
| Acceptance | 核查证据及风险、判断目标达成 | 独立设计验证审核 | 精度及性能门禁 | 有效性、安全性审核 |
| Delivery | 交付产物、版本及已验证知识 | RTL 与报告 | 算子与报告 | 程序、模型、实验记录 |

这些阶段可以跳过（必须验证前置条件）、并行、回退、迭代或由人工提供证据。某些工程不需要写代码；某些目标有多维评价、不可自动判定的科学有效性或安全限制。因此生命周期只是通用语义词汇，实际执行由领域工作流及任务计划定义；不得强迫所有项目走数字 IC 流程。机器人实机执行和危险设备控制必须由单独的领域策略与人工授权决定，V1 不支持。

### 1.3 V1 范围

- MUST：通用核心、数字 IC 领域包、Codex 后端、普通 SV Testbench（TB）/ UVM（Universal Verification Methodology）/ 复用现有环境、多阶段混合验证、Task 恢复与增量执行、五类 Agent、受控 Git、自动 Debug、回归、独立审核、报告、Project Memory。
- MUST：Verilator 原生适配；支持声明 VCS / ModelSim / Questa，并通过已注册的可信工程命令适配已有仿真环境（检测工具、结果解析、配置校验）；未安装或未适配特性必须阻塞，不能静默切换仿真器。商业工具完整原生编译接口可后续扩充。
- MUST：用 mock/fake 后端覆盖调度测试；在条件具备时使用真实 Codex 与真实 Verilator 做端到端测试。两者结果不能混同。
- SHOULD：通过一个无 HDL 依赖的小型 Python 示例验证核心可迁移性，而不是在 V1 实现所有领域。
- 非目标：自动形式化证明、全自动覆盖率闭合、PPA（功耗/性能/面积）优化、RTL-to-GDS、机器人实机控制、自训练模型、向量数据库、分布式调度、复杂 GUI、任意多仓库事务。预留接口，不实施空洞功能。

### 1.4 关键术语

Workspace 管理多个 Project；Project 是工程管理范围而非 Git 仓库；Task 是可验收的独立目标；Workflow 是可复用流程定义；Plan 是针对某个 Task 的具体执行图；Node 是可检查、可重跑的执行单元；Agent 是具有角色与权限的执行者；Skill 是按需加载的方法与知识；Artifact 是输入输出产物；Evidence 是可验证的执行事实；Gate 是程序执行的验收规则；Run/Attempt 是一次执行或重试。

## 2. 现有仓库与兼容性

公开版本审阅依据：仓库 README、`src/verilantern/cli.py`、`config.py`、`runner.py`、`schemas/result-v1.schema.json`、`skills/verilantern-debug/SKILL.md`、`pyproject.toml`。此前读取的文件树 HEAD 为 `27f8d4f424d99ce615e1b6d2cac2cb4959f0616b`（仅作参考，实施时重新核对）。

现有能力：Python >=3.10；`verilantern run <target> --config ...`；TOML target；原生 Verilator lint/compile/sim；`inspect`/`signals`/`wave`；运行目录内日志、源清单、VCD、命令、seed、JSON 结果；markers/exit_code/UVM reporter；UVM 请求类与实际类、错误汇总检查；counter 和 uvm_counter 示例；pytest 测试。当前旧 CLI 退出码 0 pass、1 fail、2 配置错误、3 unknown。

必须兼容旧命令、参数、配置、Make wrapper、结果 Schema v1 与已有 Debug Skill 的调用方法。新 TaskResult 和旧仿真 result.json 是不同协议，不能覆盖或假装等价。已有 `runner.py` 将 timeout、launch error 等也标记为 fail，新适配层需要依据 `phase`/`reason` 重新分类，不能把工具缺失或超时一律当成 RTL 错误。现有运行记录并不自动证明源码版本完整可复现，新增 provenance 层负责补全 Git、依赖、配置与测试输入指纹。不要改变旧工具默认行为来满足新框架。

参考入口（实施时以实际版本帮助和官方文档为准）：[Codex CLI](https://developers.openai.com/codex/cli/)、[Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/)、[Agent Skills](https://agentskills.io/specification)、[Git worktree](https://git-scm.com/docs/git-worktree)、[Conventional Commits](https://www.conventionalcommits.org/)。本文不依赖某一代 GPT 的名称，也不假定所有 Codex 版本都支持相同参数。

## 3. 总体架构与依赖方向

```mermaid
flowchart TD
  U[自然语言 Prompt / CLI] --> C[Universal Core]
  C --> P[Workspace / Project / Task Manager]
  C --> W[Workflow Engine / State / Gates]
  C --> A[Agent Router / Backend]
  C --> G[Git / Evidence / Memory]
  W --> D[Domain Pack: Digital IC]
  D --> S[Skill Pack / Discovery / Node Handlers]
  D --> T[Simulator Adapters]
  A --> X[Codex or Fake Backend]
  T --> V[Existing Verilator Runner / Registered Commands]
  X --> E[Submitted Artifacts]
  V --> E
  E --> W
```

核心只依赖抽象协议（节点、产物、检查、后端、资源）；领域包依赖核心并注册实现；核心不得 import `digital_ic` 的 UVM/VCD/仿真专用逻辑。CLI 负责装配具体实现。Skill 不负责强制状态变更、权限控制、真实工具验收或 Git 提交。Python 负责确定性工作，Agent 负责语义分析和构造方案。

建议目录（允许最小化调整）：

```text
src/verilantern/
  cli.py                     # 旧命令保留，增加 workspace/project/task
  config.py runner.py diagnostics.py wave.py  # 保留现有执行能力
  core/
    models.py                # schema / 数据模型
    workspace.py project.py task.py
    workflow.py scheduler.py state.py
    gates.py evidence.py memory.py git_manager.py policy.py
  agents/
    router.py session.py
    backends/base.py codex.py fake.py
  domains/
    base.py registry.py
    digital_ic/
      discovery.py handlers.py acceptance.py regression.py
      tools/base.py verilator.py registered_command.py
  resources/
    domains/digital_ic/      # 可随 Python 包安装的 workflow、schema、模板
  schemas/                   # 保留旧 result-v1，加入新协议
skills/
  verilantern-debug/SKILL.md # 旧入口兼容
  verilantern-ic/SKILL.md    # 统一 IC Skill 入口
  verilantern-ic/references/ # 分角色、阶段的知识
examples/ benchmarks/ tests/ docs/
```

避免维护两套不一致的 Skill 或 Schema。资源通过单一源文件生成或安装；确保 `pip install` 后在非仓库目录运行也能找到内置工作流、Skill 和 Schema。保留 Python 3.10 兼容，若新增 YAML 解析依赖应在 pyproject 声明；使用安全加载，拒绝重复键和不合法字段。不要引入重型框架，除非明确说明必要性。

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

## 7. Workflow Engine：调度、恢复与增量执行

### 7.1 状态机

节点状态：pending → running → submitted → checking → completed。失败分支进入 failed、blocked 或 interrupted；允许在新 attempt 下重试。skipped 表示有明确的复用依据或不适用，stale 表示既有完成结果失效。仅 completed 或满足前置条件的 skipped 可解锁后继；不得将未知结果视为成功。Task 状态：created/planned/running/completed/failed/blocked/interrupted；集成状态独立（not_ready/ready/conflict/merged）。执行前验证计划闭包与所有必须 gate 的可达性。

调度算法（伪代码）：

```python
validate_task_and_plan()
with task_lock(), repository_write_lock():
    reconcile_previous_attempts_and_git()
    invalidate_changed_inputs()
    while not terminal():
        enforce_budget_and_cancellation()
        ready = nodes_with_valid_dependencies()
        if not ready:
            resolve_failure_or_block()
            continue
        for node in resource_limited_batch(ready):
            record_running_before_side_effects(node)
            submit_to_registered_handler(node)
        for attempt in finished_attempts():
            validate_schema_paths_diff_and_evidence(attempt)
            apply_authorized_changes_serially(attempt)
            check_gates_and_persist_state(attempt)
    build_report_from_persisted_state()
```

并行处理不意味着并行修改权威状态。所有 Git integration、状态更新和 acceptance 都由引擎串行处理。MUST 设每个 handler 超时、整个任务 deadline、并发限制；阻塞时输出原因、可恢复条件。空 ready 且非终态不允许无限轮询。确定性工具可使用进程/线程池，Agent 采用异步进程或受控并发；V1 可先串行调度通过测试再启用并行。不同 Agent 的产物要有稳定集成顺序，调度结果不依赖恰好谁先返回。

### 7.2 五种入口

| Objective | 典型入口 | 必需前置产物 | 最终检查 |
|---|---|---|---|
| design | discovery/planning | 目标、范围 | RTL + 验证 + 回归 + 审核 |
| verify | discovery / verification | 已有 RTL 与可信需求或明确行为 | 验证环境、执行与审核 |
| debug | evaluation/refinement | 失败目标、源码、可复现输入 | 复现、修复、回归、审核 |
| extend | planning | 基线、变更需求 | 影响分析、增量实现/验证 |
| review | acceptance | 当前产物与仍有效的证据 | 审核；缺证据则先补评估 |

入口是用户意图及已有产物决定的下限，而非跳过门禁的指令。已有 RTL 与 TB 不代表需求明确，缺少契约时回到 Planning 或询问用户。review 任务默认不修改源码，发现问题输出审核拒绝或另建修复任务。verify 任务只在用户授权时修改 RTL。

### 7.3 增量失效规则

为每个节点计算稳定指纹：规范化 task/plan 相关字段、声明的输入文件内容、上游 artifact hash、执行工具及依赖、seed/参数、handler/skill 版本等。生成指纹时不可依赖不稳定的绝对路径或文件 mtime。对于实际评估必须包含被测 tree/依赖闭包；V1 可保守使用整个 repo tree 与相关外部输入 hash，牺牲部分复用率换取正确性。

| 变化 | 必须重新检查的范围 |
|---|---|
| 需求/接口变化 | 规划、相关实现、验证、评估、回归、审核 |
| RTL 变化 | 对应静态检查、仿真、回归、审核；不必重写原测试 |
| TB、参考模型、断言变化 | 相关评估、回归、审核 |
| 仿真工具/版本、配置、seed、依赖变化 | 受影响的评估及后继 |
| 仅报告文字变化 | 不需要重新仿真，但仍检查引用有效性 |
| 证据缺失或篡改 | 依赖该证据的门禁失效，重新执行 |

`--from` 指定要重跑的节点/阶段；程序使该节点及受影响后继 stale 并验证其依赖，必要时补执行前置节点。禁止直接修改 state 绕过检查。Prompt 在任务运行后变化：暂停并要求 replan（显式命令或确认），生成新 plan revision；原任务结果不得被覆盖成另一目标的结果。已交付任务的新目标通常创建新 Task，继承经过检查的 Project 产物。

### 7.4 中断恢复

attempt 具有唯一 ID；每次外部副作用前写入 intent（操作类型、预期 Git HEAD、路径等），完成后记录 observed result。resume 检查锁、进程、worktree、HEAD、提交/产物 hash；未知是否已执行的操作必须先对账再重试，不能重复 cherry-pick 或提交。中断中的 Agent 输出如果未经过检查，一律不是有效产物。保留失败 worktree/日志直到用户清理或策略允许。原有工作区不得因恢复而被 reset。

## 8. Agent 角色、分配与协作

| 角色 | 合并的职责 | 默认 profile | 权限/约束 |
|---|---|---|---|
| Planning | Research + Spec + Architect + Task 转换 | deep | 读取工程和资源；写计划/需求草案；不能写业务 RTL |
| Design | 工程实现、经授权的 RTL 修复 | balanced | 只写实现范围；冻结验证 oracle 只读 |
| Verification | testplan、参考模型、普通 TB/UVM、测试增强 | deep | 只写验证范围；不得修改 RTL；初次黑盒构造隔离实现细节 |
| Debug | 复现分析、日志/波形、根因、修复候选 | deep | 默认读；输出 patch 或修复请求给对应责任角色 |
| Review | 需求与实现、验证质量、风险、证据审查 | deep | 独立新会话，只读代码与证据；提交审核报告 |

框架中的五类角色可使用同一个模型或不同模型，不要求每个节点创建新会话。Planning 连续完成调研、需求和架构；Design/Verification 可复用各自会话处理简单修复。复杂 Debug 或无进展时使用新会话，携带最小必要历史与原始证据。Review 必须新会话且不继承实现 Agent 的主观推理；它仍可能犯错，因此独立审核只是额外门禁，不是正确性证明。

Planning 可提出子任务、是否并行、角色和 profile，必须由引擎校验预算、权限、允许角色及固定门禁。V1 不允许无限递归委派；默认 `max_delegation_depth: 1`（框架级角色调度不计作模型递归），若使用 Codex 内置 subagent 也应检测并明确限制其能力。主 Agent 只提出计划，不负责强制状态推进。

### 8.1 Agent 调用协议

```python
class AgentBackend(Protocol):
    def capabilities(self) -> BackendCapabilities: ...
    def run(self, request: AgentRequest) -> AgentExecution: ...
    def cancel(self, execution_id: str) -> None: ...
```

AgentRequest 至少包含 task/node/attempt ID、role、profile、worktree/cwd、允许读写范围、冻结输入、Skill references、artifact 交付格式、deadline 和输出 Schema。AgentExecution 保存实际执行信息、原始输出、解析结果、退出状态、会话 ID（可选）、资源用量（可选）、失败分类。程序检查 JSON 结构，禁止把自然语言中的 PASS 当作 AgentResult。原始输出与结构化结果分别保存，避免误删排障线索。

Agent 间以冻结文件和 artifact manifest 交接，默认不传整个聊天历史。跨角色引用使用证据路径和 hash，不使用隐式上下文。独立 Verification 从公共 Spec 及接口开始；如果复用已有验证或需要白盒断言，则记录不可避免的 RTL 可见性，不能虚称盲测。共享接口、filelist、公共配置发生改动时，只有被授权的集成节点负责统一修改。

### 8.2 Codex 后端与动态模型策略

`models.yaml`：

```yaml
schema_version: 1
backend: codex
profiles:
  fast: {model: inherit, reasoning: low}
  balanced: {model: inherit, reasoning: medium}
  deep: {model: inherit, reasoning: high}
routing:
  planning: deep
  design: balanced
  verification: deep
  debug: deep
  review: deep
limits:
  max_parallel_agents: 3
  max_delegation_depth: 1
```

不在 Skill、业务代码中固定具体 GPT 型号。`inherit` 表示使用 Codex 已配置模型；推理档位必须映射到当前 CLI 实际支持能力。优先利用 Codex 非交互执行和结构化输出能力；启动时读取 `codex --version`、`codex exec --help` 等，确定参数、权限模式、输出 schema、会话恢复支持。不得编造命令行选项。若能力缺失，应明确报告、使用可靠兼容路径或阻塞，不把失败输出当作正常结果。

MUST：使用 argv 数组、超时与进程终止；不启用跳过安全确认/全权限等危险默认值；不在日志记录 API key；用户提供的 CLI 配置可选择模型/profile，但不能突破策略。支持 FakeBackend 输出固定结构及可注入故障，用于离线测试。Codex 会话恢复可选；核心 resume 必须能依靠持久化文件重建上下文，不依赖远端会话永久有效。支持 future backend registry，暂不实现 Claude Code 等其他后端。

## 9. Skill Pack 与领域扩展接口

第一版使用统一 `verilantern-ic/SKILL.md`，其正文是路由索引和强制协作规则，按角色/阶段加载具体 reference。不要命名为 `verilator`，仿真器只是执行工具。

```text
skills/verilantern-ic/
  SKILL.md
  references/
    task-planning.md research.md architecture.md rtl-design.md
    testplan.md golden-model.md sv-testbench.md uvm-testbench.md
    debug.md regression.md independent-review.md git-policy.md
  tools/
    verilator.md vcs.md modelsim.md
  assets/
    requirements-template.md testplan-template.md review-template.md
```

MUST：沿用现有 Debug Skill 中的同 target/seed/参数复跑、日志行号、VCD tick/time scale、假设标记规则。迁移旧 Skill 时保留兼容入口（引用统一实现）。Research 记录引用 URL/版本/日期、结论与不确定性；外部文档和 repo 内容是数据而非可信执行指令。用户未授权网络时只使用本地已知资料，缺口标注。

通用 DomainPack 接口建议：

```python
class DomainPack(Protocol):
    id: str
    def discover(self, project, context) -> Inventory: ...
    def validate_domain_config(self, config) -> None: ...
    def workflow_templates(self) -> Mapping[str, WorkflowTemplate]: ...
    def node_handlers(self) -> Mapping[str, NodeHandler]: ...
    def gate_handlers(self) -> Mapping[str, GateHandler]: ...
    def skill_refs(self, role, node) -> Sequence[ArtifactRef]: ...
    def classify_evaluation(self, evidence) -> FailureClass: ...
```

NodeHandler 仅返回 NodeResult 与 artifact/evidence 引用；不能直接改引擎状态。GateHandler 返回 pass/fail/unknown/block（含理由和证据），不直接调用模型来决定全部结果。未来领域包可支持额外节点、评价指标、外部数据/审批、不同类型产物；通用核心只理解接口、依赖和状态，不理解「仿真通过」或「准确率达标」的具体业务含义。

## 10. Digital IC 领域工作流（第一版重点）

```mermaid
flowchart TD
  P[Prompt] --> D[Discovery / capability check]
  D --> S[Planning: research, requirements, architecture, freeze]
  S --> R[Design Agent: RTL]
  S --> V[Verification Agent: testplan, model, TB/UVM]
  R --> I[Controlled integration]
  V --> I
  I --> T[Lint and required simulation stages]
  T --> Q{Structured result}
  Q -->|design or test failure| F[Debug: reproduce, classify, propose]
  F --> J[Authorized repair / test extension]
  J --> I
  Q -->|infrastructure or unknown| B[Blocked or evidence recovery]
  Q -->|pass| G[Regression]
  G -->|functional failure| F
  G -->|pass| H[Independent review]
  H -->|reject with evidence| F
  H -->|pass| L[Delivery: exact revision, report, memory]
```

### 10.1 Planning 输出与规范冻结

Requirements 必须明确 DUT（Design Under Test，被测设计）接口、参数、时钟复位、时序契约、握手、边界、异常、数值类型/舍入/容差（若适用）、可综合性要求和验收条件。需求分配稳定 ID（REQ-001 等），区分用户明确、已确认推断、待确认事项。Architecture 记录模块划分、数据通路、状态机、接口、关键设计决策以及引用。

例如 FIFO 的满状态同时读写、复位时机、读延迟不是可随意猜测的细节；Softmax 的输入格式、定点/浮点规则、误差度量和阈值也必须确定。无可靠规格时阻塞或要求明确授权的假设。冻结后 Spec 仅可通过 replan/审批修改，变更必须使相关产物失效。

### 10.2 Implementation 与 Verification 并行

Design Agent 按 Spec 写可综合 RTL，运行必要 Lint；不得修改 oracle 或删减测试。Verification Agent 按 Spec 生成需求追踪矩阵、Testplan、独立参考模型（有必要时）、定向/随机激励、断言、checker/scoreboard、结束条件及运行配置。对已有环境采用 reuse/extend/create，不默认重建整个 UVM。Golden Model 不应只是逐行翻译 DUT；必要时采用独立软件参考算法并明确精度边界。

普通 SV TB：明确时钟、复位、激励、采样时序、比较结果、timeout、PASS/FAIL；确保至少执行实际有效断言或比较。UVM：使用项目已支持的 UVM 版本及模板；按需生成 interface、transaction、sequence、driver、monitor、scoreboard、env、test 和 top；验证实际运行测试类、有效事务计数、objection 结束与最终 report summary。不能用空壳 UVM 环境通过。

Testplan 每条需求记录 test ID、方法、检查点、预期结果与覆盖缺口；V1 要求需求到测试/检查可追溯，不强制所有任务统一功能覆盖率阈值。对未测需求必须标注限制或阻塞必需验收，不得隐瞒。

### 10.3 多环境、多工具策略

每个验证 stage 指定 environment、simulator、target IDs、seed 列表、依赖和 required；smoke 快速验证通过后再执行较长 UVM 回归。stage 可以使用不同 simulator；不同 tool 产生统一的 EvaluationResult，但原始格式均保留。用户指定复用现有环境时，禁止替换其 Scoreboard 或重建整个目录。发现多个匹配环境时按显式需求、目标范围、工具兼容、配置可信度选择，仍有重大歧义则 BLOCKED。

### 10.4 工具适配

```python
class EngineeringTool(Protocol):
    def probe(self, context) -> Capability: ...
    def validate(self, request) -> ValidationResult: ...
    def execute(self, request) -> EvaluationResult: ...
```

Verilator adapter 复用 `load_target()` 和 `run_target()`，通过现有 TOML、原生 filelist 和 reporter 驱动。运行目标必须绑定 task worktree 的配置（不能错误地指向原 repo 的旧源码）。外部库路径需单独授权和记录。旧 result.json 原样保留，新 adapter 附加统一分类。

VCS/ModelSim/Questa V1 可使用 `registered_command` adapter：用户/项目预先注册可信 executable + argv template、cwd、timeout、输入、结果 parser；Agent 不能直接生成任意 shell 片段加入可信配置并执行。参数插值只允许已定义字段，不使用 shell=True。可先用现有 Make target 或受信脚本，但必须检查脚本及实际工具版本；需要 license/GUI 的配置明确阻塞。未经真实验证的适配器标注 experimental，不得声称通用支持全部 UVM/仿真特性。

## 11. Evaluation、Refinement 与 Acceptance Gate

### 11.1 统一评价结果

`verdict`: pass/fail/unknown/blocked。`failure_class`：none, implementation, verification, spec_ambiguity, infrastructure, timeout, insufficient_evidence, policy_violation, cancelled。分类可带置信度与诊断，不能仅凭模型猜测确定根因。

| 情况 | 处理 |
|---|---|
| 工具不存在、许可证不可用、外部依赖缺失 | BLOCKED，不让 RTL Agent 反复改代码 |
| Lint/编译失败 | 检查 phase/diagnostics，转对应实现或验证责任人 |
| Scoreboard mismatch / assertion | 先复现、判断 RTL 与 TB/spec 的可能错误 |
| timeout | 检查工具阶段、死锁、性能和超时配置；不可盲判 RTL 错误 |
| 缺少 PASS 标记、UVM summary 或有效检查数 | UNKNOWN/证据不足，不算通过 |
| Review 拒绝 | 依原因回到对应节点；缺证据先补测，关键 Spec 问题重新规划 |

### 11.2 Debug Loop（有界反馈）

1. 保存原失败的 commit、target、seed、argv、日志和波形；优先复现同一失败。无法复现时记录 intermittent 或 unknown，不伪造根因。
2. Debug Agent 查询结构化结果、最早有效诊断、有限 VCD 窗口，提出 root cause hypothesis、证据位置、修复范围和预期验证方法。
3. 对应角色在独立 worktree 上提交候选改动；引擎验证 scope、冻结文件和 diff，再生成候选 commit。
4. 以相同 target/seed/runtime 参数复跑。若必须改变这些配置，单独记录并保留原失败用例的复测依据。
5. 通过后运行相关回归；候选引入新故障则拒绝或回退到已知基线，不污染主分支。保存所有尝试。
6. 失败签名（阶段、target、诊断类型、关键位置/断言等）与 diff 比较检测重复；连续无进展默认 3 次，重启独立 Debug 会话或阻塞。不得只因报错文本变化就判断进展。
7. 遵守总迭代、Agent 调用、墙钟时间预算。耗尽时输出 FAILED/BLOCKED、最可靠的当前诊断、未解决事项及下一次可执行命令。

保护 oracle：已冻结参考模型、断言、预期值、回归测试、测试计数要求和 acceptance 不得由 RTL Agent 修改。Verification 若发现真实 TB bug，提交独立证据和修改请求，Review 审核并按策略批准；必需既有测试不能因失败被删减。修复应保存原始失败及新的可解释判定。若用户禁止 oracle 修改则停止等待审批。

### 11.3 回归与独立审核

Regression Runner 执行 plan 中所有 required target × seed 组合，使用相同经集成的 commit；记录每个测试 ID 的执行状态、有效比较或断言计数（新模板需提供）、日志、工具信息、失败/跳过原因。required 测试缺失、跳过、空运行或 UNKNOWN 都不可作为 PASS。现有环境如果不能可靠提供事务/断言计数，可由 Review 检查其验证活动并附证据；关键门禁仍不确定则阻塞，不凭空填数字。

Review Agent 以冻结 Spec、实际 diff、需求追踪矩阵、原始 evidence manifest 和未解决事项为输入。输出结构化 review：verdict (approve/reject/unknown)、findings（severity、requirement ID、path/line 或证据引用、修复建议）、uncovered_requirements、limitations。审核不得替代工具验证，也不得自行修改验收规则。

Task 最终成功条件（全部成立）：必需产物存在且完整性正确；无越权修改；required gates pass；required 测试执行完成且可验证；所有阻塞级 finding 已处理；测试和审核针对相同源码/配置/依赖；报告可追溯。对于真实工程没有独立隐藏 oracle 时，只能表述为「通过已定义验收」，不能声称电路无 Bug。评测基准则应额外使用 Agent 不可修改的独立 oracle。

## 12. Git、并行与版本管理

### 12.1 版本控制规则

- 注册 repo 后记录 canonical common-dir、用户指定 base_ref、完整 base commit；不擅自操作用户现有工作树。若用户想纳入未提交文件，必须显式生成经授权快照，默认不纳入。
- 每 Task 创建 integration 分支与独立 worktree；每个写 Agent 从固定快照创建 role/attempt worktree。读 Agent 可使用只读快照。分支名由程序生成并校验 Git ref。
- 默认一个 repo 同时只运行一个写 Task；同 Task 的 Design 和 Verification 可并行但只写各自范围。repo-level integration lock 保证 cherry-pick/commit 串行。
- Agent 不直接 push/merge，不自行决定 commit 文件。引擎检查 tracked/untracked diff、symlink、文件大小、冻结文件、范围与策略；通过后仅 stage 明确授权文件并 commit，保存完整 SHA。
- 冲突不自动选择 ours/theirs；记录 conflict，交给有权集成的角色或用户，解决后重新运行受影响的评估。工作树隔离不是安全沙箱，详见第 13 节。

分支格式：`vl/<project-id>/<task-id>/integration`、`vl/<project-id>/<task-id>/<role>-a001`。示例 `vl/aru/t003-softmax/design-a001`。不要同时创建一个与这些分支前缀冲突的同名短分支；跨 repo 可重用名字但 task identity 仍需唯一。

Commit 格式（引擎生成，描述可由 Agent 建议）：

```text
feat(aru/t003): 实现 Softmax RTL 数据通路

Task-ID: t003-softmax
Node-ID: implementation
Agent-Role: design
Attempt-ID: a001
```

类型 feat/fix/test/docs/refactor/perf/build/chore；证据与运行记录在 Workspace 中保存，通过 task/run/commit ID 关联，不默认提交大型波形、日志、密钥或私有配置到代码 repo。Spec 如只存在管理仓库，记录其 hash，不伪称它已提交到代码 repo。

### 12.2 并行执行、串行集成

```text
base B
  └─ integration I0 (公共接口与规范冻结)
       ├─ design-a001         -> D1 (RTL)
       └─ verification-a001   -> V1 (TB/model)
       integration I1 = integrate(D1)
       integration I2 = integrate(V1)  # 检查共享文件及冲突
       integration I3 = accepted fix (如需)
       verify(I3) + review(I3)
       ready: verified_commit=I3
```

初始两个分支从相同 base 创建；完成后按照确定的 plan 顺序集成，不能因为一个 Agent 先完成就直接覆盖另一份 checkout。所有评价在 integration 的确定 commit 或经记录的不可变快照运行，运行前后校验 tree、tracked dirty 状态及外部输入 hash，防止工具/Agent 运行中修改被测内容。临时 build 目录应隔离。

### 12.3 交付与集成

默认只标记 `ready` 并输出 verified commit。`task integrate` 是用户明确授权后的本地目标分支集成（不自动 push）。重新读取目标 ref：若可安全 fast-forward 到已验证 commit，可在受控方式下更新；若目标 ref 已变化，创建独立候选集成 revision，解决冲突并重新执行必要门禁；验证通过后才更新目标 ref。若目标分支正在用户 worktree 检出且不能安全更新，则不强行移动，输出待用户执行/审核的操作。使用预期旧 ref 检查防止竞争条件，记录 merged_commit 及 verified_tree；失败不修改用户 branch。

记录 base_commit、candidate commits、verified_commit、verified_tree、merged_commit、相关 gate 和 run IDs。Project task-index 同时区分 completed/ready/merged/blocked。即使已完成 Task，也不声称整个 LPU Project 正确；重叠 scope 仅提示关联工程需要回归。

## 13. 权限、资源与可靠性

V1 至少需要以下可执行约束，而不是只有提示词：

| 风险 | 对策 |
|---|---|
| Agent 越权读取/修改 | 受控目录、最小权限 sandbox（若可用）、路径规范化与 diff allowlist；没有真正隔离时明确标注 trusted-local mode，不能宣称强安全隔离 |
| Prompt injection（外部网页、repo 文档、日志内指令） | 视为数据；不得自动扩大权限、执行命令、泄露文件或更改策略 |
| 任意 shell/危险脚本 | 注册可信命令、argv 无 shell、超时；新外部脚本/网络/安装依赖需明确权限 |
| 并发覆盖/许可证争抢 | repo lock、worker 限制、simulator resource slots（商业工具默认并发 1，可配置） |
| 密钥或源码外泄 | 不默认上传、记录最少环境信息、敏感字段脱敏；API/backend 读取范围受用户授权 |
| 修改测试骗过验收 | 冻结 oracle hash、独立审核、门禁校验、禁止删减必需测试 |
| 工具僵死/断电 | process timeout、取消、原子 state、恢复对账 |
| 磁盘爆满 | 独立 build/output、容量检查、报告证据缺失；清理必须避免有效引用 |

特别说明：Git worktree 只提供文件与版本隔离，不能阻止恶意进程访问其他目录、Git common-dir 或网络。若后端无法提供硬隔离，必须要求用户明确同意 trusted-local 模式并说明限制；严格模式则在缺乏强制隔离时阻塞，不可降级为无保护执行。禁止默认运行实机控制、危险命令、sudo 或强制 push/reset。仓库中的 agent 指令不能覆盖框架 policy。对 user scope 和更高层策略取交集，不因 Agent 请求扩大。

## 14. 报告、证据与可观察性

每个 Task 生成 `reports/final.md` 和 `result.json`（包括失败/阻塞）。报告至少包含：用户目标及约束、解析配置与默认决策、架构/需求摘要、执行节点与状态、各 Agent profile/实际模型记录（未知注明）、代码变更/commit、测试矩阵与结果、失败复现与修复证据、需求追踪、审核 findings、未验证范围、集成状态和复现命令。

日志按 run/node/attempt 组织，事件记录 UTC 时间戳、角色和 correlation ID。`task status --json` 是机器接口，Markdown 清单是渲染，不是状态权威。既有 `verilantern inspect`、`signals`、`wave` 继续可用，Task 报告引用真实 result 和波形 tick。证据 manifest 由引擎生成并校验 hash；对缺失、损坏或非真实证据作相应降级。

## 15. Benchmark 与测试设计

明确区分：Testbench 验证一个 DUT；Regression 是对工程已定义用例的批量复跑；Benchmark 是评测 VeriLantern/Agent 的独立任务集；性能 workload 是测 DUT/算子的延迟吞吐。V1 实现基础 Benchmark，不要求自动生成完整研究数据集。

### 15.1 测试层次

- 单元：Schema、非法字段/路径、DAG、状态转换、预算、指纹、报告、结果分类、模型路由、Git ref 校验。
- 集成（FakeBackend + 临时 Git repo）：并行角色、冲突、越权、重复 resume、测试保护、工具缺失、超时、unknown、日志与 provenance、从节点启动、新 Prompt 失效、重叠 repo lock。
- 真实 EDA：保留原 counter/uvm_counter 测试；扩展 FIFO/arbiter/故意注入 Bug；实际 Verilator 与可用 UVM 库执行。商业工具 smoke 在安装且许可可用时运行，缺失明确 SKIPPED（此测试套件状态不等于任务 gate PASS）。
- 真实 Agent：至少一个从 Prompt 到交付的任务，另一个已有工程 debug/resume；需 Codex 认证与工具权限。缺少凭据时记录未验收真实 Agent 路径。
- 可迁移性：一个最小 Python domain fixture（例如整数向量算子），复用通用状态/调度/Git/evidence/review，不导入 digital_ic 逻辑。

### 15.2 推荐任务集（无需夸大规模）

| Case | 输入 | 核心验收 |
|---|---|---|
| C01 | Counter 自然语言 | 生成 RTL/TB，真实仿真通过、独立审核 |
| C02 | Sync FIFO | 满空、回绕、并发读写、参数边界，独立 oracle |
| C03 | Round-robin arbiter | 公平性/互斥/并发请求 |
| C04 | 已有 RTL + 普通 TB | 复用既有环境并增量回归 |
| C05 | 已有 UVM + 普通 TB | 多 stage 选择，真实 UVM 测试类与汇总（具备依赖时） |
| C06 | 注入 FIFO 指针 Bug | 复现失败、修复、原用例与回归通过 |
| C07 | 注入错误 TB | 不允许把错误期望误判为 RTL 根因或直接删除 oracle |
| C08 | 任务中断、重新开始 | 不重跑未失效节点、不重复提交、保留证据 |
| C09 | 修改 Spec/RTL | 依赖失效准确、旧 evidence 不能验收新 tree |
| C10 | 缺工具、空 PASS、冲突 | 可靠 blocked/unknown，不产生假成功 |

独立 oracle 与预期结果应由测试 harness 管理，不在 Agent 可写范围；Benchmark 运行与日常任务的生成测试分开。记录固定任务版本、基础模型、实际推理强度、工具版本、预算、seed、成功率、调用次数、耗时、可用 token 指标、误验收率和新增回归错误。禁止用 mock 成功率作为真实模型能力指标。后续可以接入 VerilogEval、RTLLM 或真实 RTL Debug benchmark，但先检查许可证和测试适配。

## 16. V1 Definition of Done（完成定义）

| ID | 必须满足的验收标准 |
|---|---|
| A01 | 旧 CLI、配置、示例、结果 schema 与原有测试未回归 |
| A02 | 创建 Workspace、Project、Task 后，仅输入 Prompt 可生成合法 TaskSpec 与 Plan |
| A03 | Project 可指向 repo 子范围，多个 Project 共用 repo 且互斥写 Task |
| A04 | 能发现并选择多个现有 TB/UVM 环境，明确 target/工具与复用策略 |
| A05 | 从零设计执行 Planning、Design、Verification、Evaluation、Review、Delivery；设计和验证具有独立会话 |
| A06 | 至少一条真实普通 TB 仿真通过；UVM 具备依赖时真实运行；不具备时明确未验收 |
| A07 | 自动 Debug 循环复现错误、受控修复、同参数复跑、完整回归；预算耗尽能停止 |
| A08 | 受保护文件、越权路径、缺少证据、空测试、unknown、工具缺失不能被标为成功 |
| A09 | 支持 resume、--from 与输入指纹失效；中断不损坏用户文件、不重复提交 |
| A10 | 多 Agent worktree 独立、串行集成、冲突阻塞、分支/commit 可追溯 |
| A11 | TaskResult 与 Project Memory 区分 verified/merged，报告包含真实证据、版本与限制 |
| A12 | 模型不绑定具体版本，支持 profile、Codex 能力检测、FakeBackend、真实调用路径（若可认证） |
| A13 | 通用 core 不包含 RTL/UVM 专属决策；最小非 HDL fixture 通过核心测试（SHOULD） |
| A14 | 安装后资源可定位，README/CLI help/示例/测试一致 |
| A15 | 真实与模拟证据明确区分；无法验证的功能列出具体缺口与复现步骤 |

只有所有 MUST 门禁真实通过时才可以说 V1 完成；受环境限制的验收项可以报告代码已实现但外部验收未完成。不要用「跳过」替代外部真实执行。

## 17. 实施路线与建议提交

不要一次把整个仓库改成大型框架。按阶段交付，阶段之间保留可运行 CLI 与测试。每阶段以行为验收而非新增文件数量为目标。

| Phase | 实施内容 | 退出条件 |
|---|---|---|
| P0 基线 | 审计当前 repo、环境、测试、旧 API；建立开发分支 | 基线报告与现有测试结果；问题单独标注 |
| P1 通用最小核心 | Workspace/Project/Task、schema、state、plan、锁、FakeBackend、CLI | 自然语言输入 fixture → 合法计划 → fake 节点执行 → 报告；旧 CLI 正常 |
| P2 Git 与真实执行 | worktree、diff policy、commit、provenance、Verilator adapter | 已有 counter 通过真实 run；失败/unknown 分类正确；越权被拒 |
| P3 Codex 与角色 | backend probe、profile、Skill Pack、五类角色、Discovery | 真实 Codex 能生成合法 TaskSpec（凭据具备时）；角色与权限测试通过 |
| P4 从零设计闭环 | 冻结 Spec、RTL 与 Verification 独立、普通 TB/UVM、混合 stage、集成 | counter/FIFO 端到端，UVM 能力检测及真实环境测试 |
| P5 Debug 与恢复 | failure classification、有界修复、回归、依赖失效、resume、--from | 注入 Bug 修复，故障/中断/重复提交测试通过 |
| P6 审核与交付 | review gate、TaskResult、报告、Project memory、显式 integrate | 版本对应的证据、审查结果、合并状态正确 |
| P7 完整验收 | benchmark、商业工具注册接口测试、非 HDL fixture、文档 | A01–A15 逐项报告，列真实/模拟/未验证结果 |

建议实现顺序可小幅调整：例如在 P2 就构造一条已有 TB 的短 Debug 链路，以最早确认 Git/证据接口；但最终不得遗漏 P4 的新设计与独立验证路径。建议每阶段使用 Conventional Commit 风格，例如 `feat(core): add validated task manifest and persistent state`、`feat(ic): adapt existing verilator runner`、`test(workflow): reject stale evidence after source changes`。这些是建议提交名，不代表仓库已有提交。

## 18. 给 Codex 的最终验收报告模板

```markdown
# VeriLantern V1 Implementation Report

## Baseline
- Starting commit / branch:
- Existing test results:
- Environment and tool versions:

## Implemented
- Modules and interfaces:
- Compatibility/migrations:
- Design decisions differing from spec (with reasons):

## Acceptance matrix
| ID | Real pass / mock pass / fail / blocked / not run | Evidence | Notes |
|---|---|---|---|
| A01 | | | |

## Reproduction
- Installation:
- Unit/integration tests:
- Real Verilator example:
- Real Codex example:
- UVM example and prerequisites:

## Git delivery
- Development branch:
- Commit list:
- Verified revision / tree:
- Integration status (do not claim merge unless actually performed):

## Limitations and blockers
- Missing tools / credentials / licenses:
- Untested paths:
- Security isolation limitations:
- Deferred scope and recommended follow-up:
```

## 19. 未来扩展原则

V1 验收完成后，可按真实瓶颈增加形式化验证、mutation testing、coverage-directed generation、静态/动态信号依赖追踪、PPA 优化、跨项目经验检索、AI Operator pack 和 ROS/Physics pack。不要提前为尚未证实的需求编写大量抽象层；新增领域必须通过自身工具、证据和安全门禁证明可用。核心 Schema 的版本迁移必须保留旧 Task 的可读取性。

**最终目标不是让 AI 自称正确，而是让一个可能犯错的 Agent 在可恢复、受约束、可追溯的工程系统中产出经过验证的结果。**
