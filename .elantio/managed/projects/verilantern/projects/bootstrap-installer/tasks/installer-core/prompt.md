# Issue #6 — Task 1: Installer Core

来源：https://github.com/Elespeed/VeriLantern/issues/6

## 用户指令摘录

启动 VeriLantern，接收 https://github.com/Elespeed/VeriLantern/issues/6，按照要求完成安装器开发与真实工程试点。

## 目标与范围

本轮仅开发 VeriLantern Bootstrap / Installer（标准化工程接入与既有项目纳管），并将 `Elespeed/dsp` 作为首个真实新项目安装试点。不实现自动升级、跨仓库同步、AI Bug/功能上报、遥测或后台网络服务；不重构核心引擎。

### 入口
- `vl install --repo PATH [--profile general|software|digital_ic] [--workspace PATH]`：为指定 Git 仓库安装/接入当前受信任的固定版本 VL。默认当前仓库、通用配置；有歧义时显式报出，不猜测用户权限或工程类型。
- `vl install --repo PATH --dry-run`：完全只读预览目标路径、变更计划、冲突、前置条件及版本。
- `vl install --repo PATH --adopt`：无损纳管已接入 VL 的项目，识别当前记录和版本；版本冲突/历史不明时报阻塞，不伪造归属，不隐式执行升级。
- `vl install --repo PATH --check`：只读检查安装完整性、实际 CLI/Skill 同源性、注册记录、配置/工作区/版本一致性；异常退出码明确。
- 保留现有 `vl init --repo` 的行为与向后兼容，复用 `storage`/`init`、`workspace`、`policy`、`doctor`/`status` 等现有实现。

### 安装模型与文件所有权
1. 核心代码/官方 Skills 统一来自仓库外的一份完整固定版本官方检出（或能证明包含完整 Skills 与必要引用文档的发行包）；明确首次无 `vl` 命令时的最短启动方式（Windows PowerShell 与 Linux/WSL）；不以包版本号 `0.1.0` 代替真实提交身份。
2. 记录 `.verilantern/install.yaml`（`schema_version`、官方 `source`、精确 Git `commit`、`profile`、必要的可移植元数据）；本机绝对路径/venv/workspace 定位信息放本地忽略区或外部 Workspace，不把秘密、私有路径、凭据写入共享记录。验证实际安装 CLI 与 Skill/文档来源一致；未知/脏源不能冒充发布的固定提交；禁止静默升级/远程执行。
3. 复用 `init --repo`、根 Project 建档、候选默认策略等合理初始化；已有 `managed.yaml`、`projects`、`agents`、`policy`、身份、任务/验收历史不得被重置。工作区默认位于仓库外且不混用其他工程；按真实 Git 仓库身份绑定。未经单独授权不授予 `execution`、`issue_delivery`、`branch_publication`、`main_integration`；`force_push` 永久禁用。可生成有明确边界且幂等的 `AGENTS.md` 激活区与必要 `.gitignore` 忽略规则；不覆盖用户原文/项目既有规则，冲突先报告。
4. Profile 预设：`general`、`software`、`digital_ic`，是预设而非三套框架。不得宣称自动支持尚无 adapter 的语言或运行时；非 IC 项目不要求 Verilator、Make、UVM。
5. 只读 plan、冲突检查、最小安全写入、失败回滚本次创建/改动、重复运行零无意义 Diff。预防符号链接/reparse point 越界、异常路径/空仓、部分已有安装、并发与失败中断；不要求清理用户工作树，不擅自 reset/clean 或提交/push。
6. 文档写明首次安装、已有项目纳管、运行环境、profile 的能力与限制、未来版本升级预留、最简 Agent 新会话启动提示词。

### 验收
- 隔离临时仓库覆盖全新项目、已有 `AGENTS.md`/`.gitignore`/业务文件的软件项目、具备既有 VL 配置的 Electrix-3D 风格 fixture。
- 预览零写入；新安装与二次安装（幂等）；既有历史保留哈希/ID；冲突、拒绝越界、故障注入回滚、版本不一致、Windows 有空格路径及 Linux/WSL 兼容性；权限默认不扩张、版本固定与 Skill 链接可达；真实 CLI 启动、`status`/`doctor` 与最小任务/上下文恢复验证。
