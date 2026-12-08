# Git 基线整合验收

## 提交与档案

前次审计见原聊天第 196 行。它记录清理前共有 8 个工作树、无 stash、本地和远端 main 均在 `27f8d4f`。本次以新增整合工作树后的真实 Git 清单为准。

- 原始用户 Prompt 已从 2026-12-07 的 Codex 聊天逐字恢复。源记录行号和文本 SHA-256 见 [交接证据](evidence/handoff.json)。
- 代码整合提交为 `00203ba4ccce9d5528ad91a4868bd7c0645403f4`，父提交为 `97e39dab287ee40cae5def3b54bb24e9618cea7e` 和 `a6b0ab3b610ec87c11107061f8dd3842bac9d790`。`d3c67ea`、`f5c0d2f` 和 `a6b0ab3` 均为其祖先。对被拒绝的 `05444dd` 执行 `git merge-base --is-ancestor` 返回 1。
- [候选 bundle](artifacts/pilot-candidates.bundle) 为 272,364 字节，SHA-256 为 `0d22dc423001774a9310ef3549a758bf21f550dd729bc48b7544f2331bfa7b25`。用 `git bundle verify` 核对完整历史，再从 bundle 克隆独立裸仓库，`git fsck --full --no-dangling` 成功。四个提交均由该裸仓库解出。
- 原试点的 Prompt、规划、测试、结论及拒绝原因继续使用 [试点档案](../runtime-self-hosting-pilot/report.md)；完整检查点及软件回执保存在各 Workspace 的 `projects/*/tasks/runtime-self-hosting-pilot/software/`。
- V1 的 P4–P7 状态保留为 `pending_acceptance`。此次真实仿真是开发回归。

## 门禁

- Windows：交接记录证明在 `00203ba` 上全套 pytest 为 180 通过、19 跳过，跳过条件是 Verilator 或 UVM 不可用。[命令与审核](evidence/handoff.json) · [测试输出](evidence/windows-pytest.txt)
- Windows：补跑波形及冻结用例，7 通过。使用 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`，避开本机 xonsh 插件在无控制台时的初始化错误。[输出](evidence/windows-wave.txt)
- 独立 Codex 审核对比 `97e39da` 与 `00203ba`，退出码 0，未发现可操作的回归。[命令、基线和原始结论](evidence/handoff.json)
- WSL 的候选回归见 [真实 Verilator/UVM 输出](evidence/wsl-uvm-pytest.txt)。初次使用 Accellera UVM 2020.3.1（`78c06547`）为 194 通过、5 个 UVM 用例失败。随后定位到项目 README 指定的本机 2020.3.2 库，并在独立的提交快照上重新执行。该轮真实运行 198 项通过、1 项失败，五个 UVM 测试均通过。唯一失败项 `test_top_level_workspace_lifecycle` 依赖当前为 Git 仓库，`git archive` 快照没有 .git。用同一提交的干净 Git checkout 复跑 `tests/unit/test_activation_cli.py`，三个用例全部通过。两次结果覆盖全部 199 个用例。[完整 JUnit](evidence/wsl-uvm-junit.xml) · [Git checkout 复跑](evidence/wsl-git-context-pytest.txt) · [真实仿真日志和回执](evidence/wsl-uvm-simulation-evidence.tar.gz)

## 运行时与清理

- 使用 `PYTHONPATH=src python -m verilantern`。两套外部 Workspace 的 doctor 均返回 `ready`。对维护任务显式给定任一 Workspace 时，`task start` 均返回退出码 3「托管任务尚未绑定运行时任务」。按原授权在现有托管任务记录下执行维护。
- 通用 `task status` 输出 `created`。软件域的 `software/latest.json` 显示首轮为独立审核拒绝，修订轮已完成。当前锁探测成功，运行时设计保留锁文件供以后同步使用。两套 Workspace 仍从 `codex/self-hosting-oracle` 解析注册基线，并在重放时校验或复用候选和集成工作树。
- [Git 清理前清单](evidence/git-before.txt) · [工作树、忽略文件、磁盘和锁](evidence/resources-before.txt) · [运行时依赖](evidence/runtime-dependencies.txt)

主线推送和清理结果见后续记录。
