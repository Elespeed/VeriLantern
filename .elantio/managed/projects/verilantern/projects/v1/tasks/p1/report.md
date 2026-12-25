# P1 通用最小核心

`vl` 与 `verilantern` 使用同一入口。工作区、Project 和 Task 各有版本化记录。CLI 示例见 README。Project 从 Git 解析基线提交及 common-dir，多个 Project 的写锁共享该仓库身份。使用 Windows 或 WSL 运行同一个受管仓库时，应统一使用一端的 Git 和锁实现。跨宿主文件系统的混合锁互通尚无验证证据。

计划采用严格 YAML/JSON 解码，拒绝重复字段、YAML 别名、未知节点和 gate，并验证 DAG 闭包。状态写入经同目录临时文件和替换。计划冻结 Prompt、Project 信息和方案的 hash。P1 中显式选择 `--backend fake` 运行固定的规划及审核用例，报告保留模拟门禁与证据引用，工程验收为 `unknown`，集成为 `not_ready`。真实规划、领域注册与进程调度按后续阶段交付。

审核覆盖输入指纹、归档重用、同仓库锁、目录穿越、结构化候选与门禁。复核时补充候选产物内容校验、Project 注册信息冻结，以及重复运行、Prompt 变更和证据篡改的测试。跨文件崩溃对账和定向重跑归入 P5。

| 环境 | 命令 | 结果 |
|---|---|---|
| Windows Python 3.13.5 | `$env:PYTHONPATH=(Resolve-Path src)`，设置 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`，执行 `python -m pytest -q -ra` | 66 通过，6 个 EDA 用例因原生环境缺工具或依赖而跳过 |
| WSL Python 3.10.12 | 用 P0 的 Verilator 5.052 / UVM 2020.3.2 环境执行 `python3 -m pytest -q tests/integration/test_run.py` | 6 通过，零跳过，含真实 UVM |

开发工作树本地 `.verilantern/evidence/p1-windows.xml` 和 `p1-legacy.xml` 保存原始测试报告，SHA-256 分别为 `733d9520c10be2d87b8868fb7d39dcb1aaf7991b3e6cb13bf1e6358e4110cb05` 和 `9b6ac1e06a4b102b6ed1c6fc16243284d32b26f7bf1d021df349bfb5e6077c1e`。
