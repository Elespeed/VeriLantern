# 集成与资源生命周期验收

从远端与本地主线一致的 `0982981f50151d732925bb6e598f41a7aaac8707` 创建 `codex/resource-lifecycle`。保留[用户原始 Prompt](prompt.md)、[任务计划](plan.yaml)和[状态检查点](state.json)。托管 CLI 已建档。当前维护任务没有绑定自动执行 Workspace，`task start --repo .` 返回 `runtime_workspace_required`，实施和验收沿用托管维护方式。

## 交付与复现

- Python 运行记录分别绑定不可变源码提交、目标引用、候选提交、候选 tree 和长期归档引用。集成沿用受锁保护的本地快进门禁，并拒绝将 `refs/heads/vl/` 临时任务分支用作交付目标。历史状态与报告验证归档回执和证据哈希，支持按运行版本查询。`--fresh` 使用当前已配置的交付目标；未集成已完成结果的复用和中断检查点恢复均校验运行环境与工作流指纹，同时保留跨 Agent/模型交接能力。
- 最小历史兼容迁移不修改任何既有 `project.yaml` 或历史验收证据，不重算旧证据哈希：
  - `project migrate-target PROJECT --workspace WORKSPACE --target-ref REF` 写入独立 sidecar `target.json`（校验原 `project.yaml` 的 SHA-256 及目标分支包含 `base_commit`），解除旧注册对历史 `base_ref` 的隐式集成目标依赖。
  - `task integrate --record-existing` 先只读核对目标分支已包含已验收精确提交，再补登记 `refs/verilantern/archive/...` 与 `archive/delivery.json`；若目标不包含该提交（含重复调用时目标已回退或删除），拒绝伪造并保持原历史回执不变。
  - `archive-failed` 与预演支持在基线提交已由完整归档或非 `refs/heads/vl/` 独立引用保留的前提下安全覆盖同次失败尝试的 `integration_leaf`；同时预演核对同工作区共享仓库的跨工程目标引用、符号归档引用与重复检出工作树。
- CLI 的 Execution、Acceptance、Integration 和 Resources 维度与运行时总览共用同一查询。工作区私有构建、仿真、缓存、测试、日志、波形和验收证据可登记，受证据依赖的文件继续保留。

## 最终全套回归与独立审核

首轮基线 `322ab5c` 的历史 WSL 全套记录存在 3 项失败且修复后仅复跑了 45 项专项。本次在包含最小历史迁移与全部审核修复的最终代码版本上重新执行了完整双平台回归（7 个核心源码文件的 SHA-256 在 Windows、WSL 与隔离迁移证据三处完全一致）：

- **Windows 全套回归**（Python 3.13.5、Git 2.50.1.windows.1）：设置 `PYTHONPATH=src` 与 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`，运行 `python -m pytest -q -rs`，**195 passed, 19 skipped in 201.40s**；19 项跳过均为本地无 Verilator 或 UVM 环境。[Windows 全套输出](evidence/windows-pytest.txt)
- **WSL 全套回归**（Python 3.10.12、Git 2.34.1、Verilator 5.052、Accellera UVM 2020.3.2）：在 Linux 临时隔离 Git checkout 上运行 [WSL 复现脚本](evidence/run-wsl-tests.sh)，**214 passed, 0 failed, 0 skipped in 309.87s**（覆盖全部真实 Verilator 与 UVM 集成用例）。[WSL 全套输出](evidence/wsl-pytest.txt)
- **独立审核**：使用独立 Codex `gpt-6.2-sol` (medium) 针对 `0982981` 全量 diff 执行多轮严格只读审阅与复核，覆盖全部实现、测试、双平台全套回归哈希及真实预演结果，各轮发现的问题均已修复并补充回归用例。[独立审核回执](evidence/review.md)

## 历史资源不可释放原因调查与兼容性验证

针对 [真实仓库只读预演](evidence/real-read-only-preview.json) 中每项不可回收资源的逐项核查结果如下：

| 资源 | 逻辑 / 分配字节 | 具体阻塞条件与代码逻辑 | 真实依赖 / 协议与回执缺口 | 是否可安全迁移解除 / 保留结论 |
| --- | ---: | --- | --- | --- |
| 首轮自举 Workspace（不含 worktrees） | 29,516 / 62,048 | `preview_real.py` 固定保留；`resources.py` 无条件保留 `software/`、`state.json`、`prompt.md` 证据目录 | 持有 22 个原始拒绝回执、审阅与配置（未复制到托管区）；旧 v0 `latest.json` 缺 `checkpoint` 与终止回执 | Workspace 轻量证据目录不可删除，**需永久保留**以支持历史状态/报告/恢复查询 |
| 修订自举 Workspace（不含 worktrees） | 48,580 / 135,688 | 同上，`resources.py` 保留验收证据目录 | 持有 41 个原始验收、pytest、审核与检查点；旧 `project.yaml` 缺 `target_ref`，缺 `delivery.json` | Workspace 轻量证据目录不可删除，**需永久保留** |
| 首轮候选 Worktree & 分支（`05444dd`） | 552,441 / 737,008 | `resources.py:_git_inventory` 要求 `resources/failed.json` 匹配尝试和提交；未登记故返回「尚无验证通过的集成归档或终止回执」 | 无活跃运行依赖；`05444dd` 未合入 `main`（已拒），虽在基线 bundle 中但运行时缺少 `failed.json` 与自包含 bundle | **可安全迁移解除**：执行 `task resources archive-failed --full` 后转为可回收；无需永久保留 |
| 首轮 Integration Worktree & 分支（`d3c67ea`） | 552,277 / 736,992 | 缺 `resources/failed.json`；且旧版 `resources.py` 失败回收未覆盖 `integration_leaf` | 无活跃运行依赖；`d3c67ea` 已在 `main` 与失败 bundle 中 | **可安全迁移解除**：代码补齐失败尝试 `integration_leaf` 保护检查并执行 `archive-failed --full` 后转为可回收；无需永久保留 |
| 修订候选 Worktree & 分支（`a6b0ab3`） | 552,606 / 737,152 | `resources.py:_delivery_pin` 要求 `integration.status == merged`、`refs/verilantern/archive/...` 与 `delivery.json`；旧 `result.json` 为 `not_requested` | 无活跃运行依赖；`a6b0ab3` 已在 `git-baseline-consolidation` 合入 `main`（`00203ba`），仅因旧协议缺 `target_ref` 与 `delivery.json` | **可安全迁移解除**：执行 `project migrate-target ... --target-ref main` + `task integrate --record-existing` 后转为可回收；无需永久保留 |
| 修订 Integration Worktree & 分支（`f5c0d2f`） | 552,422 / 737,136 | 同上，`_delivery_pin` 未满足导致阻断 | 无活跃运行依赖；`f5c0d2f` 为 `a6b0ab3` 父提交且已在 `main` 中 | **可安全迁移解除**：同上迁移后转为可回收；无需永久保留 |
| 四个运行时临时分支（`vl/*`） | — | 各分支 `requires` 绑定同名 Worktree，并受同一归档/交付门禁阻断 | 随对应 Worktree 一并解除依赖 | **可安全迁移解除**：完成上述迁移归档并移除 Worktree 后全部可删 |
| 历史 oracle 分支（`codex/self-hosting-oracle`，`f5c0d2f`） | — | `git_manager.py:project_target` 在无 `target_ref`/`target.json` 时隐式回退到 `base_ref` | 源码历史已在 `main` 中；唯一依赖是两套旧 `project.yaml` 的隐式集成目标 | **可安全迁移解除**：两套工程执行 `project migrate-target --target-ref main` 后零运行时依赖，可安全删除 |
| 旧 V1 detached Worktree（`D:\FPGA\VeriLantern-v1`，`2cd6998`） | 13,640,250 / 15,248,624 | 非运行时 Workspace 托管对象；包含 gitignored `.verilantern/evidence/`（940 文件 / 12.09 MB 逻辑 / 13.34 MB 分配）与 4 个嵌套 Workspace | **存在真实未归档依赖**：V1 P4–P7 仍处于 `pending_acceptance`，其报告引用本地原始证据路径且未完整归档至托管区 | **不可在不降低 V1 验收要求的前提下迁移释放，需继续保留** |

### 隔离历史副本端到端验证与真实仓库只读预演

- **隔离历史副本验证**（[验证脚本](evidence/verify_legacy_migration.py) · [验证证据](evidence/isolated-legacy-migration.json)）：在隔离克隆仓库与两套真实历史 Workspace 副本中复现迁移前 0 可回收状态；依次执行 `project migrate-target`、`archive-failed --full` 与 `task integrate --record-existing` 后，既有 27 + 46 个历史注册与验收文件 SHA-256 **全部原样保留**；预演将全部四个工作树（预计释放 **2,948,408 B** 分配空间）与四个 `vl/*` 分支标为可回收；实际删除四个工作树、四个 `vl/*` 分支与 `codex/self-hosting-oracle` 并执行 `git reflog expire` + `git gc --prune=now`（确认被拒提交 `05444dd` 已从副本对象库清除）后，WS1 可正常查询状态/报告并从完整归档 bundle 精确恢复 `05444dd`，WS2 可正常查询状态/报告、`--revision 1` 并直接复用历史已集成结果而不重建工作树。
- **真实仓库只读预演**（[预演脚本](evidence/preview_real.py) · [只读预演回执](evidence/real-read-only-preview.json)）：在未对真实仓库、真实分支、两套真实自举 Workspace 及 `D:\FPGA\VeriLantern-v1` 做任何写入的前提下重跑只读预演；`preview_real.py` 校验前后工作树清单与两套历史注册字节完全一致，`verify_legacy_migration.py` 与第 13 轮独立复核同时验证全部 68 条 Git 引用（`git show-ref`）无任何变化。当前未授权迁移前真实可释放空间仍保持 **0 B**，实际破坏性清理 **0 B**。V1 P4–P7 的原验收状态全部保持为 `pending_acceptance`。

## 正式交付与未完成事项

- 代码、测试与工程记录将在 `codex/resource-lifecycle` 提交后，通过 `--ff-only` 安全快进集成到 `main`（基线 `0982981f50151d732925bb6e598f41a7aaac8707`）并正常推送至 `origin/main`（禁止 force push），随后仅以 `git branch -d` 清理已安全集成的本地开发分支 `codex/resource-lifecycle`。
- **明确未执行（待显式授权后执行）**：两套真实自举 Workspace 的历史目标迁移、失败归档、已合入历史补登记及 4 个运行时工作树（约 2.95 MB 分配空间）/ 4 个 `vl/*` 分支 / `codex/self-hosting-oracle` 的实际清理；`D:\FPGA\VeriLantern-v1` 因承载 V1 P4–P7 未归档原始证据，继续完整保留。
