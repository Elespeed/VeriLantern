# 集成与资源生命周期验收

从远端与本地主线一致的 `0982981f50151d732925bb6e598f41a7aaac8707` 创建 `codex/resource-lifecycle`。保留[用户原始 Prompt](prompt.md)、[任务计划](plan.yaml)和[状态检查点](state.json)。托管 CLI 已建档。当前维护任务没有绑定自动执行 Workspace，`task start --repo .` 返回 `runtime_workspace_required`，实施和验收沿用托管维护方式。

## 交付与复现

- Python 运行记录分别绑定不可变源码提交、目标引用、候选提交、候选 tree 和长期归档引用。集成沿用受锁保护的本地快进门禁。历史状态与报告验证归档回执和证据哈希，支持按运行版本查询。`--fresh` 使用当前已配置的交付目标，旧注册保留原文件，并兼容以 `base_ref` 作为历史默认目标的读取规则。
- CLI 的 Execution、Acceptance、Integration 和 Resources 维度与运行时总览共用同一查询。资源预演核对运行和交付回执、任务与仓库锁、所有权、Git 绑定及依赖。工作区私有构建、仿真、缓存、测试、日志、波形和验收证据可以登记。受证据依赖的文件继续保留。
- 临时 Git 仓库实际通过 pytest、快进集成和长期归档。移除候选与集成工作树、临时分支和旧注册分支后，CLI 可查询报告并复用旧验收。新一次验收之后仍可按旧运行版本查询。中断恢复用例重新创建工作树，切换 Agent 执行入口仍复用已校验的规划、候选和测试证据。测试中的模型响应为固定输入，Git、文件系统、pytest 和恢复操作均实际执行。
- 失败尝试显式终止时默认保留检查点和评审证据。完整归档提供可独立验证的 Git bundle。临时仓库测试删除工作树和候选分支、使 reflog 到期并回收候选对象，按历史版本恢复精确源码。测试另外移走原仓库后通过 CLI 恢复，并验证被修改的 bundle 无法恢复。

## 测试与审核

- Windows Python 3.13.5、Git 2.50.1。设置 `PYTHONPATH=src` 和 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`，运行 `python -m pytest -q -rs`，185 项通过，19 项因本地 Verilator 或 UVM 不可用跳过。[全套输出](evidence/windows-pytest.txt)
- WSL Python 3.10.12、Git 2.34.1。用 Verilator 5.052 和 Accellera UVM 2020.3.2 在 Linux 临时 Git checkout 全套运行。201 项通过，首次的三个失败均来自新增资源测试，其中包含旧 Git 不支持 `-z` 及测试夹具与新增输入指纹不同步。修正后在 Windows 和 WSL 分别复跑软件工作流、资源、任务存储、Git 与 CLI 专项，各 45 项通过。[全套输出](evidence/wsl-pytest.txt) · [WSL 专项](evidence/wsl-lifecycle.txt) · [Windows 专项](evidence/windows-final-lifecycle.txt) · [WSL 复现脚本](evidence/run-wsl-tests.sh)
- 独立 Agent 审核了检查点连续性、集成版本约束、资源所有权、完整恢复，并复核了试点和 WSL 暴露的修复。[独立审核](evidence/review.md)

## 真实仓库只读预演

审核后运行 `PYTHONPATH=src python <本任务目录>/evidence/preview_real.py`。候选 bundle 的 SHA-256 与基线记录一致，四个运行时工作树的源码均可由该基线 bundle 验证。两个 Workspace 的原注册文件和预演前后的 Git 工作树清单校验一致。表中字节来自 NTFS 文件数据分配量，排除 Git 公共对象库和目录元数据。Workspace 行已排除各自工作树，避免重复统计。

| 资源 | 逻辑字节 | 分配字节 | 依赖与归档情况 | 可回收 / 预计释放 |
| --- | ---: | ---: | --- | --- |
| 首轮自举 Workspace | 29,516 | 62,048 | 保留首次拒绝回执、历史注册和运行配置 | 否 / 0 B |
| 修订自举 Workspace | 48,580 | 135,688 | 保留已验收的软件回执、独立审核和运行配置 | 否 / 0 B |
| 首轮 Integration Worktree `d3c67ea` | 552,277 | 736,992 | 源码在 main 与 bundle 中。无可验证的运行时终止回执 | 否 / 0 B |
| 首轮候选 Worktree `05444dd` | 552,441 | 737,008 | 被拒候选在 bundle 中。运行时尚未登记终止归档 | 否 / 0 B |
| 修订 Integration Worktree `f5c0d2f` | 552,422 | 737,136 | 源码在 main 与 bundle 中。旧运行时没有集成交付回执 | 否 / 0 B |
| 修订候选 Worktree `a6b0ab3` | 552,606 | 737,152 | 候选已在 main 和 bundle 中。旧回执的集成状态为 `not_requested` | 否 / 0 B |
| 四个运行时临时分支 | — | — | 各分支仍绑定上述同名工作树 | 否 / 0 B |
| 历史 oracle 分支 `f5c0d2f` | — | — | 两份旧注册的隐式集成目标，源码在 main 中 | 否 / 0 B |
| 旧 V1 detached Worktree `2cd6998` | 13,640,250 | 15,248,624 | 保留 P4–P7 原始证据和嵌套 Workspace | 否 / 0 B |

每个分支与文件资源的所有权、依赖和测量结果见[只读预演回执](evidence/real-read-only-preview.json)。原始历史回执保持原样。真实资源预计可释放 **0 B**，实际清理 **0 B**。V1 P4–P7 的原验收状态均为 `pending_acceptance`。
