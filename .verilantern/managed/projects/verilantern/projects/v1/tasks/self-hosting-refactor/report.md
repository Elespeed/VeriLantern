# 自举工程工作流规范化迁移报告

基线为 `2de343b`，交付分支为 `codex/self-hosting-workflow`。本任务使用[原始请求](prompt.md)、[执行计划](plan.yaml)和[状态记录](state.json)管理。V1 原有里程碑仍由各自任务验收。

## 目录迁移

| 原记录 | 迁移结果 |
|---|---|
| V1 `design-spec.md` | 逐字节保存为[历史实施输入](../../prompt.md)。拆出[需求](../../spec/requirements.md)、[架构](../../spec/architecture.md)、[设计协议](../../spec/protocols.md)和[验收规范](../../spec/acceptance.md)。 |
| V1 `plan.md` | [项目计划](../../plan.yaml)保存 P0–P7 顺序、依赖和 A01–A15 映射。任务计划描述各自节点。 |
| P0–P7 的 `initial_request` | 各自 `prompt.md` 保留既有需求摘录及历史路线来源。既有退出条件、进度、实现提交和验收报告均保留。 |
| P0 证据索引 | 迁至 [P0 evidence](../p0/evidence/P0-results.json)，同步该任务的证据引用。原始日志仍由旧工作区归档管理。 |
| 项目状态、README | 项目状态索引直属状态文件，导航页链接到来源。各任务的 `state.json` 记载实际进度。 |
| 旧公开入口 | 早期设计规范、V1 旧规范和计划路径、两条 `implementation/` 入口及旧模板路径作为兼容索引保留。 |
| 两项新增 Skill | [工程管理](../../../../../../../../skills/verilantern-engineering/SKILL.md)定义共享规则，[软件开发](../../../../../../../../skills/verilantern-software/SKILL.md)补充运行时与 Python 工作方法。既有 IC 和 Debug 工作步骤保留。 |

V1 P0–P3 的完成记录与 P4–P7 的待验收记录均通过迁移核对。原标准、验收映射和 [P7 报告](../p7/report.md)共同决定 V1 验收范围。

## 测试与证据

- [迁移校验输出](evidence/migration-check.txt)复核历史输入、P0–P7 状态和报告、提交、A01–A15 行及映射、任务图、本地链接和路径。P0 原工作区的 26 份历史文件与索引及报告的 SHA-256 一致。
- [校验脚本](evidence/check-migration.py)从仓库根执行，依赖 PyYAML 和基线 Git 对象。可将历史 P0 证据目录作为参数附加核对。
- Windows Python 3.13.5 使用本分支 `src` 执行 `python -m pytest -q -ra`。[结果](evidence/windows-pytest.txt)为 161 通过、18 跳过，跳过原因包括 Verilator 或 UVM 环境缺失。
- WSL Ubuntu 22.04 使用 Python 3.10、Verilator 5.052、Accellera UVM 2020.3.2。环境设置见 [P7 复现记录](../p7/report.md)，本次从工作树 `src` 和本机缓存加载依赖。全套 179 项通过，用时 490.03 秒。见 [CLI 帮助与 pytest 输出](evidence/cli-pytest.txt)。
- `skill-creator` 的 `quick_validate.py` 对新增两项 Skill 均返回 `Skill is valid!`。

## 审核与后续

机械校验结果可独立复跑。独立验收审核仍待未参与实施的审核者执行，当前任务保留待验收状态。

[运行时兼容性审计](../../spec/runtime-compatibility.md)列出 Workspace、Project、Task、Plan、State 和记忆的实测代码边界。[自举运行时待办](../../../self-hosting/README.md)登记文档导入、软件领域运行时和实际软件任务试点。
