# Task 1 Report — Installer Core

## 1. 交付摘要

在候选分支 `feat/bootstrap-installer` 上实现了 VeriLantern Bootstrap Installer，提供标准化工程接入、只读预览、无损纳管与只读健康检查，完整保留既有 `vl init --repo` 兼容行为。

### 核心变更文件
- `src/verilantern/core/installer.py`：核心安装器（官方 `Elespeed/VeriLantern` 来源与 `HEAD` 完整跟踪校验、共享/本地元数据分离、外部工作区仓库绑定与无主工作区拦截、幂等边界区块写入、`--adopt` 既有版本固定与权威记录校验、OS 释放文件锁与防并发覆盖事务回滚、`resolve_installed_workspace`）。
- `src/verilantern/cli.py`：新增顶层 `vl install` / `verilantern install` 子命令（`--repo`、`--profile`、`--workspace`、`--project`、`--dry-run`、`--adopt`、`--check`、`--format`），并使 `vl status` / `vl doctor` 自动发现已验证的本机工作区绑定；完整保留 `vl init --repo`。
- `docs/bootstrap-installer.md`：中文引导安装文档（Windows PowerShell / Linux/WSL 首次无 `vl` 启动、fresh install / `--dry-run` / `--adopt` / `--check`、共享与本地文件边界、三类 Profile 能力与诚实限制、版本升级预留、外部 Skill 路径解析与新会话最简提示词）。
- `tests/unit/test_installer.py`：覆盖全新/空仓、已有规则/未提交改动软件仓、Electrix-3D 风格 `--adopt`、版本冲突/未知历史/多根工程歧义/损坏记录、无主工作区/跨仓库绑定、已跟踪 `.verilantern/local/`、`.gitignore` 反向否定拦截回滚、Windows junction 与 POSIX symlink 越界防护、空格路径、默认权限零扩张及故障注入回滚。
- `tests/integration/test_installer_cli.py`：基于真实干净 Git 检出与子进程调用的端到端 CLI 冒烟（零 Mock CLI/Skill 同源验证、`dry-run`、`install`、`--check`、幂等重跑、无环境变量 `status`/`doctor`、`task create`/`task context`、`init --repo` 兼容与退出码矩阵）。

## 2. 验证与独立审核记录

- **WSL（Ubuntu-22.04, Python 3.10）**：`PYTHONPATH=src python3 -m pytest -q tests/unit/test_installer.py tests/integration/test_installer_cli.py` -> **81 passed, 0 skipped, 0 failed**（含 POSIX 文件符号链接防护）。
- **Windows（Python 3.13）**：`tests/unit/test_installer.py` + `tests/integration/test_installer_cli.py` + `tests/unit/test_policy.py` -> **77+ passed, 1 skipped**（跳过项为无管理员权限的 Windows 文件符号链接用例，Windows junction 用例通过；最终修复定向回归 5/5 passed）；正式引擎受控 L2 回执在提交干净源码后生成。
- **独立审核（`gpt-6.2-sol` Medium，4 轮）**：
  - R1：`CHANGES_REQUESTED`（5 项阻断：官方来源溯源与必需文档跟踪、`--adopt` 先验版本与多根歧义/权威记录校验、无主工作区与 CLI 自动工作区发现、共享 URL 规范化与本地索引检查、OS 释放文件锁）。
  - R2：`CHANGES_REQUESTED`（5 项边界收口：`roles.md`/`planning.md`/`runtime-compatibility.md`、旧托管仓强制 `--adopt`、工作区任意残留、`resolve_installed_workspace` 的 `repo_root` 校验、写入前实时 `git check-ignore`）。
  - R3：`CHANGES_REQUESTED`（1 项：`repo_root` 为 `null` 时的 `TypeError` 防护）。
  - R4：**`APPROVE`**（全部阻断项已关闭并有回归测试覆盖）。

## 3. 委派记录（遵循 AGENTS.md）

- 代码库只读调查：请求 `gpt-6-luna` (High)，实际 `codex/gpt-6-luna` (high)，用量 `unknown`。
- 核心实现与 R1 整改：请求 `gpt-6.2-sol` (Medium)，实际 `codex/gpt-6.2-sol` (medium)，用量 `unknown`。
- 单元测试与 CLI 集成测试编写：请求 `gpt-6.2-sol` (Low)，实际 `codex/gpt-6.2-sol` (low)，用量 `unknown`。
- R1–R4 独立审核：请求 `gpt-6.2-sol` (Medium)，实际 `codex/gpt-6.2-sol` (medium)，用量 `unknown`。
