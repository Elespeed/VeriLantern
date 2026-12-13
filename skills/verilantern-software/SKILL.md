---
name: verilantern-software
description: 开发和验证 VeriLantern 自身的 Python 软件、CLI、运行时协议及领域扩展。用于软件架构变更、实现和回归验证。
---

# VeriLantern 软件开发

使用[工程管理 Skill](../verilantern-engineering/SKILL.md)记录目标、计划、状态和验收。

- 从 [CLI](../../src/verilantern/task_cli.py)、`core/`（含 `state_aggregator`、`scheduler`、`context_builder`、`lifecycle`、`verification`、`policy`、`publication`、`review_protocol`、`delivery_receipt`、`handoff`、`capability_registry`、`storage`）、`agents/`（含 `router`、`budget`）和相关 domain 入口定位行为。通用核心维护存储、策略隔离、聚合、调度、上下文、状态机、交付编排、能力地图与预算约束，领域目录负责规划和工具语义。
- 涉及配置或持久化时检查 Python 3.10 兼容性、已有状态的读取、版本校验、锁（含 `file_lock_retry`）、`safe_path` 防护、原子写和重试语义。修改接口时核对命令退出码、已有配置和受影响的调用方。
- 先运行目标模块的 pytest，再运行受影响的 CLI 集成与兼容回归。测试从隔离 Workspace 和临时仓库执行，避免修改用户工作树。涉及打包时验证 wheel 安装后的 CLI 和资源发现。
- 在报告中注明 Python、Git、工具可用性和真实或模拟路径。变更 IC 领域行为时再加载 [IC Skill](../verilantern-ic/SKILL.md)，定位仿真故障时加载 [Debug Skill](../verilantern-debug/SKILL.md)。
