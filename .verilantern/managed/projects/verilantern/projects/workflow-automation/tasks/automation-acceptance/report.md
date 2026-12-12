# automation-acceptance 系统级独立验收报告

## 验收范围与双环境全量回归结果

- **验收基线**：`main`（`447885cd35ac1e31500a69c172532cbd27bf17ea`），开发分支 `feat/workflow-automation`。
- **WSL Ubuntu 22.04（Python 3.10.12 + Verilator 5.048）全量回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python3 -B -m pytest -q -p no:cacheprovider -rs` -> **246 passed, 5 skipped**（5 项需要 `UVM_HOME`，与基线完全一致，零失败、零回归；详见 `evidence/wsl-full-pytest.txt` 与 `evidence/wsl-full-junit.xml`）。
- **Windows（Python 3.13.5）全量回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python -m pytest -q -rs` -> **231 passed, 20 skipped**（19 项需要 Verilator/UVM，1 项为 Windows 非管理员无目录符号链接权限跳过，零失败、零回归；详见 `evidence/windows-full-pytest.txt` 与 `evidence/windows-full-junit.xml`）。
- **系统级 14 项验收场景**：由 [test_workflow_automation_acceptance.py](../../../../../../tests/integration/test_workflow_automation_acceptance.py) 覆盖并在 Windows 与 WSL 均全部通过：
  1. 修改 Task 状态后父项目及多层祖先自动更新；
  2. 重复执行更新操作零 Git Diff；
  3. 删除全部派生 `status.json` 后可从子级权威记录完全重建；
  4. 真实仓库副本全量重建验证历史 6 项 `pending_acceptance` 状态（`v1/p4..p7`、`v1/self-hosting-refactor`、`self-hosting/incremental-sync`）文件哈希零变化且绝不升级；
  5. 损坏/冲突/缺失状态由 `status`/`doctor` 显式报错（退出码 3）；
  6. 多 Agent 并发状态更新与并发任务领取零丢失、互斥正确；
  7. 任务环、节点环、缺失依赖与非法引用全部识别；
  8. 上游变更引发下游及孙级证据传递失效；
  9. Agent 可仅凭按需上下文包恢复中断/阻塞任务；
  10. 上游变更令上下文缓存与语义摘要自动失效重建；
  11. 预算耗尽后安全停止并阻断调度/恢复，扩容后安全恢复；
  12. 既有 Git 与资源生命周期功能全量回归无回归；
  13. Windows Python 3.13 与 WSL Python 3.10 + Verilator 5.048 双环境实测通过；
  14. 数字 IC 与 Python 双领域托管绑定、上下文、聚合、调度兼容验证通过。

## 真实任务自举试点量化对比（详见 `evidence/self-hosting-pilot.json`）

试点对象：真实任务 `workflow-automation/dependency-scheduler`。所有数值均由仓库实测脚本采集，不虚构任何未观测指标：

| 指标 | 升级前（手工/全量扫描） | 升级后（确定性 Python 引擎） | 说明 |
| --- | --- | --- | --- |
| 上下文加载规模（对比全托管目录） | 151 文件 / 260,178 字符 | 紧凑文本 1,169 字符（JSON 3,046 字符） | 紧凑文本体积减少 99.55% |
| 上下文加载规模（对比本子项目目录） | 32 文件 / 31,769 字符 | 紧凑文本 1,169 字符 | 紧凑文本体积减少 96.32% |
| 单任务完成需手工维护的派生文件数 | 4 处（`state.json` + 2×`status.json` + `README.md`） | 0 处手工派生编辑（1 次确定性 `transition_task`） | 祖先 `status.json` 与 README 自动区原子更新 |
| 状态同步所需 Agent 调用次数 | 每次流转需 Agent 手工编辑 | 0 次 Agent 调用 | 全部确定性下沉至 Python |
| Token 用量 | `unknown` | `unknown` | 当前 Harness 未暴露底层 Token 计数，按规则诚实记为 `unknown` |
| 状态一致性与幂等性 | 依赖人工对齐 | `healthy=true`，`issues=0`，二次同步 `written=[]` | 零冗余 Git Diff |

## 已知限制、未完成事项与后续建议

1. **历史待验收任务保持只读**：`v1/p4..p7`、`v1/self-hosting-refactor` 与 `self-hosting/incremental-sync` 均保持原 `pending_acceptance` 状态及原文件哈希，未在本次升级中静默变更。
2. **Git 主分支集成待显式授权**：全部提交位于本地开发分支 `feat/workflow-automation`，本地 `main` 与远程 `origin/main` 均未改动，待用户显式授权后再执行合并或推送。
3. **UVM 实机门禁**：本机 WSL 未设置 `UVM_HOME`，5 项 UVM 集成用例按基线跳过；后续配置 `UVM_HOME` 后可补充 UVM 全量复测。
4. **后续建议**：可进一步为长时运行的 `task start` 增加后台租约心跳续租（heartbeat），并在更多真实第三方模型后端接入时补充对应 `usage_parser` 适配器以获得完整 Token/费用统计。

<!-- verilantern:report-auto:start -->
## 客观状态与证据统计

- 任务：`workflow-automation/automation-acceptance` — 系统级独立验收
- 执行状态：`completed`（修订：3）
- 验收结论：`pass`（门禁：system-tests, cross-env-regression, self-hosting-pilot, independent-review）
- 集成状态：`unknown`
- 资源状态：`unrecorded`
- 操作日志记录数：4（未提交异常：0，已按修订对账：0）
- 独立审核回执：verdict=`approve` reviewer=`codex:gpt-6.2-sol+gpt-6-luna`
- Git 基线：branch=`feat/workflow-automation` head=`2446c893240834015ef52c1e45c7cab82fc6966a` clean=`False`
- 自动化测试：total=251 passed=246 failed=0 errors=0 skipped=5 all_passed=True（来源：`wsl-full-junit.xml`）

### 执行节点

- `cross-env-regression`: `completed`
- `docs-and-skills`: `completed`
- `independent-review`: `completed`
- `self-hosting-pilot`: `completed`
- `system-tests`: `completed`

### 证据索引

- `report.md`（存在）
- `evidence/wsl-full-pytest.txt`（存在）
- `evidence/wsl-full-junit.xml`（存在）
- `evidence/windows-full-pytest.txt`（存在）
- `evidence/windows-full-junit.xml`（存在）
- `evidence/self-hosting-pilot.json`（存在）
- `evidence/collected.json`（存在）
- `evidence/review.json`（存在）
<!-- verilantern:report-auto:end -->
