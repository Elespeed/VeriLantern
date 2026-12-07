# 统一激活与增量自举验收

2026-12-07。开发基线为 `2cd6998`，交付分支为 `codex/unified-activation`。
本次变更在 Self-Hosting 的六项任务中登记。V1 P0–P7 的既有交付、状态和验收范围按原任务保存。
旧仓库目录中的 86 项历史文件均有迁移后的对应路径。

## 验收结果

| 场景 | 观察与证据 |
| --- | --- |
| 新建工程和任务，填写 Prompt | CLI 在无运行时 Workspace 时创建托管 Project、草稿和模板，再编辑 Prompt；使用不同 Project ID 的运行时注册完成绑定。见 `tests/unit/test_activation_cli.py`。 |
| 首次规划与执行 | 实际样例由 Codex 生成结构化规划和候选，真实 pytest 和独立 Codex 审核都经过引擎门禁。见[试点](tasks/runtime-self-hosting-pilot/report.md)。 |
| 已验收任务原样启动 | 试点再次调用 CLI 返回相同的 revision、候选提交和证据回执。真实 Verilator 矩阵测试验证同输入返回同一结果。 |
| 修改已执行的 Prompt | 增量测试令旧修订失效，并验证 IC 重规划无法删除上一次批准的强制目标。旧 Prompt 和计划留在归档。 |
| 格式变化 | 只在可证明的 UTF-8 BOM 和 CRLF/LF 等价情况下复用模拟流程的原证据；真实 Verilator 验证新修订可回收仍与输入匹配的工具证据。 |
| P4 影响范围 | 在 V1 托管记录副本上变更 P4 接口验收条件，得到 P5、P6、P7 的传递影响，所有历史 state 文件哈希保持一致。对活动绑定任务会检查上游 Prompt、规范和验收记录。 |
| 局部重跑 | 真实 Verilator 矩阵修改一个阶段的 seed，未受影响的并行阶段继续使用已核验证据，变更阶段和它的下游重新运行。 |
| 中断与恢复 | 自举试点在 Windows 工作树创建失败后从原检查点恢复，复用已生成的规划和候选。重复启动返回已验收版本。 |
| 计划、权限和证据拒绝 | 测试覆盖未授权启动、削减门禁、双侧 Prompt 冲突、已完成历史导入、上游规范漂移和被篡改的证据回执。 |
| 独立的软件工程任务 | 完成 VCD 畸形时间戳诊断。首个候选经独立审核拒绝，第二个候选通过 7 个冻结测试，并取得审核批准。 |
| 兼容性 | WSL 的 Verilator 5.048、Python 3.10 全套回归为 188 通过、5 跳过。Windows Python 3.13 回归为 174 通过、19 跳过。本机工具条件和命令见下节。 |

## 真实回归命令

- WSL Ubuntu 22.04，`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python3 -B -m pytest -q -p no:cacheprovider -rs`。5 个跳过项需要 UVM。
- Windows，设置 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` 和 `PYTHONPATH=src` 后运行 `python -m pytest -q -rs`。19 个跳过项需要 Verilator 或 UVM。
- `verilantern task sync v1 p4 --repo .` 返回历史只读分析和 P5–P7 的再验收范围。
- 独立实现审核发现 seed 证据可以错绑、归档 Prompt 缺少哈希，以及软件检查点缺少外层锚点。实现已增加 seed、run ID、目标、配置及 Git 快照核对，归档 Prompt 校验和原子指向的检查点摘要。试点另外使用真实 Codex review 角色审核候选。

## 未完成事项

- V1 的 P4–P7 保留历史角色。此次进行了依赖影响和证据失效验证；原系统交付和 UVM 门禁未重跑。
- 自动启动适用于注册的 Python 工作流和已有数字 IC 验证环境。数字 IC 完整交付仍使用显式 `task review`；需要外部系统、复合工具或跨仓库写入的流程需要对应领域能力及授权。
- 纯格式证明限于 BOM 和换行编码。其他语义等价由领域规划及验收判断；下游任务按实际依赖重新检查，并在所需授权具备后执行。
- Python 试点交付为隔离候选提交。主分支未集成。
