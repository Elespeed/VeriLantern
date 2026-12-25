# V1 架构设计

摘自 [V1 历史实施输入](../prompt.md)，保留原章节编号。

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

## 19. 未来扩展原则

V1 验收完成后，可按真实瓶颈增加形式化验证、mutation testing、coverage-directed generation、静态/动态信号依赖追踪、PPA 优化、跨项目经验检索、AI Operator pack 和 ROS/Physics pack。不要提前为尚未证实的需求编写大量抽象层；新增领域必须通过自身工具、证据和安全门禁证明可用。核心 Schema 的版本迁移必须保留旧 Task 的可读取性。

**最终目标不是让 AI 自称正确，而是让一个可能犯错的 Agent 在可恢复、受约束、可追溯的工程系统中产出经过验证的结果。**
