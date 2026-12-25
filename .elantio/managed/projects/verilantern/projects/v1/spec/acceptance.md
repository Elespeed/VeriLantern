# V1 验收规范

摘自 [V1 历史实施输入](../prompt.md)，保留原章节编号。

[项目计划及验收映射](../plan.yaml) · [现有 P7 验收报告](../tasks/p7/report.md)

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
