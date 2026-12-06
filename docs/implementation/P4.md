# P4 从零构建与混合验证

`task design --contract FILE --trusted-local` 冻结公共接口、时钟复位、需求、文件路径和测试目标。Design 与 Verification 从同一提交创建角色工作树，按 profile 并发限额调用独立会话。仅共同契约交给两个会话，验证会话不读取新生成的 RTL。引擎校验角色的要求追踪及写入文件，按计划顺序产生候选提交并串行更新集成分支。遇到重叠路径保留原提交和冲突回执。新模板需要实际仿真日志包含唯一正数 `VL_CHECKS` 记录。

`task verify --matrix FILE --trusted-local` 按矩阵依赖在同一 Git tree 执行测试，汇总所有必需 target × seed。矩阵可以指定已授权的本地 Verilator 输入或工作区管理者注册的商业命令。UVM 复用现有 runner，`--external-read` 需要给出本机对应的 UVM_HOME 根目录，归档外部库指纹、实际运行类及报告计数。注册命令用固定 argv 不经过 shell，工作目录位于该次证据目录，引用范围由程序校验。VCS 与 Questa 需各自在有相应许可证的环境完成实测。

本阶段使用手工冻结契约和离线角色夹具做新增设计端到端测试。公开 counter、FIFO 具有真实 RTL 和独立 testbench，均经临时工作树、候选提交、集成和真实 Verilator 通过。默认命令路径可调用真实 Codex 角色后端。本阶段初验采用角色夹具，获授权后的真实角色复验见下文。已有项目的结构化规划与新设计契约的自然语言转换也尚未接成一条入口。

## 实测与审核

- Windows 完整回归 136 通过、15 项原生 EDA 条件不足而跳过。角色工作树及集成 Git 测试在两端各 12 通过。
- WSL Verilator 5.052 实测从零 counter 与 FIFO 夹具均通过，`p4-design.xml` 保存结果。
- WSL 混合 SV + UVM 的验证矩阵实测通过，两阶段绑定同一 tree，seed 分别为 42 和 43。UVM 正/负例实际运行，报告错误数分别为 0 和 1。原始 JUnit 见 `.verilantern/evidence/p4-mixed.xml`、`p4-uvm-wsl.xml`。
- Windows ModelSim SE-64 2020.4 通过管理目录注册的 vlib/vlog/vsim 命令执行原 counter，40 ns 输出 PASS。三步骤真实退出码均为 0。日志 SHA-256 为 `3d79c759c029cdc8d7b376c751a774d42b722730446635ccba69142cd78a4b6d`。原始 manifest、配置及日志见开发树 `.verilantern/evidence/p4-modelsim/`。
- 审核与自动测试覆盖被冻结路径、伪候选 SHA、冲突回执与中断恢复。商业工具探测和运行的有效证据与能力声明分别记录。有效比较次数与独立需求审核分别作为后续门禁输入。

## 真实角色复验

经授权在临时公开 counter 工作区运行两个独立 Codex 会话。120 秒尝试超时，240 秒尝试成功返回 Design/Verification 候选并分别提交。一次构建保留了 `TIMESCALEMOD` 失败证据。将 1ns/1ps 固定为两类角色的共享时间尺度后，在新任务中重放真实候选，评价与回归通过。原始候选、失败日志、回放状态及工具证据见 `.verilantern/evidence/p7-bridge/`。回放路径复用已归档候选，完整新会话与审核单次连跑另行验收。
