# V1 产品需求

摘自 [V1 历史实施输入](../prompt.md)，保留原章节编号。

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
