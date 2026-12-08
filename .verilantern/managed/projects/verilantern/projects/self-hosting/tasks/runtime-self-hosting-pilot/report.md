# VeriLantern 自举试点

本次由 VeriLantern 自身对 VCD 畸形时间戳诊断执行结构化规划、候选代码提交、pytest 和独立审核。候选修改仅涉及 `src/verilantern/wave.py`，测试文件在基线预先冻结。

1. 基线 `d3c67ea` 的新增测试复现旧实现错误。候选 `05444dd` 通过两个已冻结用例，独立审核发现 `#1_0` 仍被接受，因此拒绝交付。保留了[首轮 Prompt](evidence/initial-prompt.md)和[拒绝审核](evidence/initial-review.json)。
2. 将 `#` 后必须为非空 ASCII 数字串加入冻结条件，基线更新为 `f5c0d2f`。`task start` 生成规划及候选后遇到 Windows 工作树路径长度限制。修复受管 Git worktree 的长路径和残留分支重试后，`task resume` 延续原修订并通过七个测试及独立审核。再次执行 `task start` 返回原结果。

通过候选为 `a6b0ab3b610ec87c11107061f8dd3842bac9d790`，Git tree 为 `0e83ad04bc2571a8cbe061e7f3f79ffad3663314`。
试点运行时记录 `integration_status: not_requested`，当时的候选分支为 `vl/self-hosting-refinement/runtime-self-hosting-pilot/python-a108182099294833331`。可通过上面的提交 ID 或[完整候选归档](../git-baseline-consolidation/artifacts/pilot-candidates.bundle)追溯；后续主线整合见[维护任务](../git-baseline-consolidation/report.md)。

[修订 Prompt](evidence/refined-prompt.md) · [计划](evidence/refined-plan.json) · [pytest 输出](evidence/refined-pytest.log) · [独立审核](evidence/refined-review.json) · [版本与证据摘要](evidence/pilot.json)
