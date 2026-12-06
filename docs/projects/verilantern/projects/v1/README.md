# VeriLantern V1 · 逐步构建

截至 2026-12-06，已推进至 P7 验收。P0–P3 已关闭，P4–P7 已有实现与证据，仍有退出条件待补齐。最近一次实施证据归档提交为 `7c659f2`。公开 counter 已获得真实独立审核并达到 `ready`。这个结果对应单项工程任务，V1 仍按 A01–A15 单独验收。

[项目状态](status.json) · [设计规范](design-spec.md) · [实施路线与依赖](plan.md) · [A01–A15 验收报告](tasks/p7/report.md)

| 任务 | 状态 | 当前进展 | 记录 |
|---|---|---|---|
| [P0 基线与审计](tasks/p0/report.md) | 完成 | 真实 WSL 基线 15 项通过，ModelSim counter smoke 通过。 | [要求](tasks/p0/task.yaml) · [状态](tasks/p0/state.json) |
| [P1 通用最小核心](tasks/p1/report.md) | 完成 | 模拟任务链路通过，旧 CLI 的 6 项真实 EDA 回归通过。 | [要求](tasks/p1/task.yaml) · [状态](tasks/p1/state.json) |
| [P2 Git 与真实 Verilator](tasks/p2/report.md) | 完成 | 真实 counter 和负例通过，源版本、日志和产物哈希可追溯。 | [要求](tasks/p2/task.yaml) · [状态](tasks/p2/state.json) |
| [P3 Codex、角色与发现](tasks/p3/report.md) | 完成 | 公开 counter 规划重试以退出码 0 归档 revision 2，默认严格模式验证为阻塞。 | [要求](tasks/p3/task.yaml) · [状态](tasks/p3/state.json) |
| [P4 从零设计与混合验证](tasks/p4/report.md) | 待补齐 | 真实角色候选重放和独立审核通过公开 counter，真实 FIFO、混合 UVM 与 ModelSim 证据已归档。 | [要求](tasks/p4/task.yaml) · [状态](tasks/p4/state.json) |
| [P5 故障修复与恢复](tasks/p5/report.md) | 待补齐 | 真实角色输出分段重放修复公开 counter，原 seed 42 和额外回归通过。 | [要求](tasks/p5/task.yaml) · [状态](tasks/p5/state.json) |
| [P6 独立审核与交付](tasks/p6/report.md) | 待补齐 | 公开 counter 的真实独立审核通过，状态 ready；临时仓库已测试本地快进和拒绝分支冲突。 | [要求](tasks/p6/task.yaml) · [状态](tasks/p6/state.json) |
| [P7 逐项验收与实施报告](tasks/p7/report.md) | 待补齐 | A01–A15 已审计。WSL 全套 179 项通过，时间尺度修正后 22 项定向测试通过。 | [要求](tasks/p7/task.yaml) · [状态](tasks/p7/state.json) |

后续集中补齐自然语言到冻结设计契约、单次真实角色闭环、完整任务与 Debug 恢复，以及缺失的基准和商业工具实机验证。任务状态以各自的 state.json 为准。本页按任务状态向上汇总。
