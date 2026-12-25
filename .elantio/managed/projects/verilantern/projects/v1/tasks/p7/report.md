# VeriLantern V1 实施与验收报告

2026-12-06。在独立工作树 `D:/FPGA/VeriLantern-v1` 的 `codex/v1-engineering` 分支实施。基线 `27f8d4f424d99ce615e1b6d2cac2cb4959f0616b` 的 15 项原有测试全部通过。P0–P6 各有独立提交和证据记录，P7 复查必须项并记录仍需验证的路径。

## 验收矩阵

| ID | 状态 | 证据与限制 |
|---|---|---|
| A01 | 通过 | 旧 CLI、Make、波形、TOML 和 result v1 保留。Windows/WSL 回归及旧版真实 Verilator/UVM 用例见阶段报告。 |
| A02 | 部分 | FakeBackend 从 Prompt 生成、执行并报告。公开 counter 的真实 Codex 复验正常退出并自动归档有效 TaskSpec 与 Plan。从 Prompt 到从零设计尚需打通。 |
| A03 | 通过 | 子范围注册、同 Git common-dir 写锁、工作树与原 checkout 隔离通过。Windows 与 WSL 混用同一仓库的锁互通未验证。 |
| A04 | 部分 | 扫描已有普通 TB、UVM 和 lint，真实 SV → UVM 矩阵通过。已验证规划归档映射到矩阵，并校验 Prompt、scope、目标和基线。 |
| A05 | 部分 | 真实 Design/Verification 会话产生独立候选和提交。初版因时间尺度不一致构建失败，固定公共时间尺度后重放原始候选，真实 counter 与回归通过。真实独立审核复验通过。候选归档重放代替一次不中断链路，从 Prompt 生成冻结接口仍待接通。 |
| A06 | 通过 | Verilator 5.052 的 counter、FIFO 和 UVM 正/负例，ModelSim SE-64 2020.4 的注册命令 counter 已实跑。 |
| A07 | 部分 | 真实复现注入的 counter 故障、夹具修复后同参数复验与回归、无进展停机均通过。真实 Debug 与随后正常返回的 Design 候选重放后同 seed 修复与回归通过。早期请求超时，单次自动闭环及 FIFO 指针故障仍待验。 |
| A08 | 部分 | 越权、冻结、缺证据、empty PASS、unknown、缺工具与冲突有拒绝测试。生成模板的活动计数仍需与独立审核共同验证。 |
| A09 | 部分 | 矩阵 resume、按阶段重跑、证据失效、真进程取消和 Git 对账有测试。普通 Task 跨工作流恢复、Debug 中断续跑仍缺。 |
| A10 | 夹具通过 | 独立角色 Git worktree、候选 SHA 验证、串行集成、冲突回执和恢复均经真实 Git 测试。真实 Agent 角色生成尚待验收。 |
| A11 | 部分 | 真实独立审核复验通过，公开 counter 交付为 ready。临时 Git 测试验证显式 merged 和 Project Memory；目标变化后自动重验证未完成。 |
| A12 | 通过规划路径 | CLI 探测、五角色 profile、FakeBackend、真实结构化输出验证已测。首次调用超时，公开 counter 复验延长预算后以退出码 0 完成。 |
| A13 | 部分（SHOULD） | 通用 core 不导入 IC 领域。Python 项目执行模拟通用流程，另运行实际整数向量用例。真实非 HDL 节点调度尚未接通。 |
| A14 | 通过已测入口 | Windows wheel 包外加载原 Schema 与 IC 角色资源，CLI help 可用。示例任务与验证输入位于 examples/tasks。 |
| A15 | 已记录限制 | 区分真实工具、模拟角色与外部阻塞。真实调用和许可证覆盖仍按待验记录。 |

## 测试与复现

- Windows Python 3.13.5 全套回归 161 通过、18 项因原生 EDA 环境跳过，见 `.verilantern/evidence/p7-final-windows.xml`。
- WSL Ubuntu 22.04.5、Python 3.10.12、Verilator 5.052、Accellera UVM 2020.3.2。全套 179 项通过，零跳过，耗时 484.00 秒，见 `.verilantern/evidence/p7-final-wsl.xml`。后续公共时间尺度改动另运行从零构建、审核和矩阵定向用例。
- 真实商业工具为 Windows ModelSim SE-64 2020.4，VCS 与独立 Questa 尚未验收。配置、日志、输入和哈希见 [P4 验证记录](../p4/report.md)。
- 真实 Codex 实测仅涉及公开 counter。首次超时与后续正常退出的候选均已归档，见 [P3 验证记录](../p3/report.md)。后续授权范围仍限公开示例和临时仓库。

```bash
python -m pip install -e '.[test]'
export VERILATOR=/root/.cache/verilantern/verilator-5.052/bin/verilator
export UVM_HOME=/root/.cache/verilantern/uvm-2020.3.2
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q -ra
```

基准证据位于 `tests/integration/test_design.py`、`test_evaluate.py`、`test_mixed_matrix.py` 和 `test_debug_loop.py`。已覆盖普通 counter、FIFO、已有环境复用、普通和 UVM 混合、注入 counter 故障、增量失效、超时和冲突。规范的 C03 arbiter、C06 FIFO 指针缺陷、C07 错 oracle 审批及 C08 全任务恢复尚无完整端到端基准。已取得真实规划、角色候选、独立审核和修复证据，其中构建设计和修复使用经归档输出重放。尚缺两条从各自入口一次执行到交付的完整真实任务；其余 MUST 缺口见矩阵。

## 提交与集成

| 阶段 | 提交 |
|---|---|
| P0 | ff5b5fc |
| P1 | 59c45a5 |
| P2 | 967f354 |
| P3 | 2967c8d |
| P4 | 672444c |
| P5 | fd11f01 |
| P6 | 517a42e |
| P7 | bed34e3 |

开发交付保存在本地分支。真实 fast-forward 测试仅更新临时仓库的目标引用。用户原仓库仍位于基线 main，V1 变更尚未集成至 main。

## 真实证据索引

| 链路 | 本地证据与结果 |
|---|---|
| 规划 | `.verilantern/evidence/p3/retry-attempt/`，Codex 退出 0，TaskSpec/Plan revision 2 |
| 新设计 | `.verilantern/evidence/p7-bridge/public-design.eh74Le/` 保存真实角色候选和原始构建失败。 `fixed-timebase-replay/` 保存统一时间尺度后的真实仿真、回归及独立审核 |
| 独立审核 | `fixed-timebase-replay/workspace/projects/counter/tasks/counter/result.json`，结果 `completed/ready`，提交 `703f234b9586e29caaf417780c8f5e0e6fc0ca76`，tree `812cc2005db2ad9c39d025455d638f6507a74409`。独立 Luna high 复核再次核对了两项冻结需求和同版本的三份原始工具证据 |
| 修复 | `.verilantern/evidence/p7-real-debug/` 保存真实模型诊断、原生 CLI 的真实候选和修复引擎回放。提交 `546be3c386655270c3435524b08a44f0ad6b23a3`，同 seed 42 复验和额外回归通过 |
| 全套与追测 | `p7-final-wsl.xml` 为 179 项通过。时间尺度修正后的 `p7-timebase.xml` 另有 22 项定向测试通过。最终代码的 wheel 在仓库外成功加载 CLI 和打包资源 |
