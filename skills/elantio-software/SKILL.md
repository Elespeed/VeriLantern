---
name: elantio-software
description: 开发和验证 Elantio 自身的 Python 软件、CLI、运行时协议及领域扩展。用于软件架构变更、实现和回归验证。
---

# Elantio 软件开发

使用[工程管理 Skill](../elantio-engineering/SKILL.md)记录目标、计划、状态和验收。

- 从 [CLI](../../src/elantio/task_cli.py)、`core/`（含 `state_aggregator`、`scheduler`、`context_builder`、`lifecycle`、`verification`、`policy`、`publication`、`review_protocol`、`delivery_receipt`、`handoff`、`capability_registry`、`storage`）、`agents/`（含 `router`、`budget`）和相关 domain 入口定位行为。通用核心维护存储、策略隔离、聚合、调度、上下文、状态机、交付编排、能力地图与预算约束，领域目录负责规划和工具语义。
- 涉及配置或持久化时检查 Python 3.10 兼容性、已有状态的读取、版本校验、锁（含 `file_lock_retry`）、`safe_path` 防护、原子写和重试语义。修改接口时核对命令退出码、已有配置和受影响的调用方。
- 先运行目标模块的 pytest，再运行受影响的 CLI 集成与兼容回归。测试从隔离 Workspace 和临时仓库执行，避免修改用户工作树。涉及打包时验证 wheel 安装后的 CLI 和资源发现。
- 在报告中注明 Python、Git、工具可用性和真实或模拟路径。变更 IC 领域行为时再加载 [IC Skill](../elantio-ic/SKILL.md)，定位仿真故障时加载 [Debug Skill](../elantio-debug/SKILL.md)。

## 执行宿主

Windows 默认使用原生 Python 和软件工具。需要 Linux 工具或 Linux pytest 环境时，显式选用 WSL 后端并核验发行版与工具版本。任务状态、授权、Git 版本及证据仍由发起宿主管理。独立 Linux 可直接使用本机环境。参见[原生宿主执行](../../docs/native-host-execution.md)。
