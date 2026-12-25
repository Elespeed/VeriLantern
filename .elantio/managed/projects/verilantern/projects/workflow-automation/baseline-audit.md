# Workflow Automation 基线审计报告

审计日期：2026-12-12  
基线分支：`main` / `origin/main`  
基线提交：`447885cd35ac1e31500a69c172532cbd27bf17ea`（`feat: add legacy resource migration and complete lifecycle acceptance`）  
开发分支：`feat/workflow-automation`（从 `main` 切出，未改动 `main`）

## 1. 环境与基线测试结果

- **Windows**：Python 3.13.5，pytest 9.1.1，需 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`（避开用户环境 xonsh 插件无控制台崩溃）。
- **WSL Ubuntu 22.04**：Python 3.10.12，Verilator 5.048 2026-04-26 rev v5.048。
- **WSL 基线回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python3 -B -m pytest -q -p no:cacheprovider -rs` -> **209 passed, 5 skipped**（5 项需要 `UVM_HOME`）。
- **Windows 基线回归**：`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=src python -m pytest -q -rs` -> **195 passed, 19 skipped**（19 项需要 Verilator 或 `UVM_HOME`）。
- **Git 工作区基线**：工作树干净；本地 `main` 与 `origin/main` 完全一致（`447885c`）；外部存在历史只读 worktree（`VeriLantern-v1` 及 `self-hosting*` 试点工作树），本阶段不对其做破坏性操作。

## 2. 历史项目及待验收事项核查（严格只读保护）

| 项目 | 已完成任务 (`completed`) | 待验收任务 (`pending_acceptance`，严禁静默升级) |
| --- | --- | --- |
| `v1` | `p0`, `p1`, `p2`, `p3` | `p4`, `p5`, `p6`, `p7`, `self-hosting-refactor` |
| `self-hosting` | `runtime-doc-bridge`, `runtime-software-domain`, `runtime-self-hosting-pilot`, `managed-layout`, `unified-activation`, `git-baseline-consolidation`, `resource-lifecycle` | `incremental-sync` |

所有 6 项历史 `pending_acceptance` 任务均保持原状态及原文件哈希不变。

## 3. 建档前 CLI 缺口记录与受控修复

在建档前检查 `src/verilantern/core/storage.py` 和 `src/verilantern/task_cli.py`，发现以下 CLI 缺口：

1. `project create-managed` 不支持 `--parent` / `--scope`，无法在 `verilantern` 总项目下直接创建嵌套子项目并自动回写父 `project.yaml` 与 `.verilantern/managed.yaml`。
2. `task create`（托管模式）未开放 `--title`、`--depends-on`、`--objective`、`--exit-criterion`，且创建后未自动在所属项目 `project.yaml` 的 `tasks` 列表登记。
3. `_managed_repo_from` 硬编码两层路径，未优先读取 `managed.yaml` 映射。

**受控解决方式**：扩展 `storage.create_managed_project`（新增 `parent_id`、`scope`）、`storage.create_managed_task`（幂等登记至 `project.yaml["tasks"]`，不破坏既有 `task.iterdir()` 断言）以及 `task_cli.py` 参数与路径发现，经 `tests/unit/test_managed_storage.py` 与 `tests/unit/test_activation_cli.py` 验证后，直接使用 `python -m verilantern project create-managed` 和 `python -m verilantern task create` 完成本项目及 6 个任务的建档。

## 4. 功能矩阵（审计结论）

| 目标模块 | 现有实现 | 分类 | 缺口与修改范围 |
| --- | --- | --- | --- |
| `state-aggregation` | `core/task_status.py`（单任务四维状态）、`task_cli._discover_status`（扁平列表） | **部分实现** | 缺少多层级递归聚合、四维/节点/阻塞/剩余/证据统计、损坏/冲突显式报错、原子幂等与并发安全重建 `status.json` 及 README 自动生成区；需接入 `status`/`sync`/`doctor` |
| `dependency-scheduler` | `core/plan.py`（2 节点固定校验）、`core/incremental.py`（传递影响）、`core/doc_bridge.py`（运行时依赖校验）、`domains/digital_ic/matrix.py`（stage 拓扑序） | **部分实现** | 缺少通用 Task/Node DAG 校验（环/缺失/非法引用）、Ready/Blocked/Running 集合、前置条件级别（`execution`/`acceptance`/`integration`）、上游变更下游失效判定、并发领取防重租约及预算/授权联动 |
| `context-builder` | `domains/software.py` / `agents/review.py` 零散内联 JSON、`agents/codex.py` `_redact` | **尚未实现** | 缺少按需结构化上下文包生成器（需求、约束、节点/角色、设计/受保护文件、上游验收事实、检查点/失败原因、证据索引、Git 基线、剩余目标与允许操作）、JSON/紧凑文本双输出、预算裁剪、缓存及上游失效与脱敏 |
| `lifecycle-automation` | `core/engine.py`、`domains/software.py`、`domains/digital_ic/delivery.py`、`core/task_status.py` | **部分实现** | 缺少集中式确定性状态流转机、状态变更后自动触发派生聚合刷新、统一客观报告统计与证据索引生成、操作日志与中断恢复/失效节点重跑 |
| `agent-budget` | `agents/router.py`（仅 codex + 5 角色）、`core/engine.py`（calls/wall_seconds）、`domains/software.py`（硬编码 `>= 6`） | **部分实现** | 缺少供应商解耦用量模型（token/耗时/重试/可选费用/未知标 `unknown`）、任务与项目级预算、配置化角色-模型映射（无硬编码模型名与价格）、多后端适配器与超限安全停止恢复 |
| `automation-acceptance` | `tests/unit/*`、`tests/integration/*`、`self-hosting/acceptance.md` | **尚未实现** | 需覆盖 14+ 系统级场景、Windows+WSL、数字 IC+Python 兼容回归、真实任务自举试点量化对比与独立审核 |
| 历史 `pending_acceptance` | `v1/p4..p7`, `v1/self-hosting-refactor`, `self-hosting/incremental-sync` | **需要重新验收（本阶段保持只读）** | 严禁被聚合、迁移或同步工具错误升级为 `completed` |

## 5. 任务依赖与验收要求

```text
state-aggregation
  └─> dependency-scheduler
        ├─> context-builder
        └─> lifecycle-automation ──> agent-budget
                                          └─> automation-acceptance (汇聚全部 5 项前置任务)
```

每项任务均须通过：自动化单元测试/集成测试、真实命令与证据留档、不破坏既有 Git/资源/IC/Python 测试回归，以及独立审核。
