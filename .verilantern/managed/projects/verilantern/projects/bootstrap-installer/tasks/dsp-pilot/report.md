# Task 2 Report — DSP Real Repository Pilot

## 1. 目标仓库只读核对（本机私有绝对路径已脱敏）

- 目标仓库：`https://github.com/Elespeed/dsp.git`（`Elespeed/dsp`）
- 当前分支：`jaw-line`（跟踪 `origin/jaw-line`），`HEAD`：`5b276a4`（`test: archive jaw-line regression evidence`）
- 接入前工作树状态：保留用户未提交修改 `VFWCapture vs2022_includeDll - 20221121/PlugIns/FaceLocator/FaceLocator.cpp` 及全部既有未跟踪实验目录与归档文件；未执行任何 `git reset`、`git clean`、`git commit` 或 `git push`。
- Profile 选择：`software`（`declared_domains: ["python"]`，诚实声明 C++/MFC 使用原生构建与测试工具及托管工作流，不强行套用 Python 测试或 RTL 仿真，不要求 Verilator/Make/UVM）。

## 2. 隔离 DSP 副本演练（先于真实仓库）

使用基于干净候选提交 `9a4803109b76506fd8dfcda13c727257ac6ab249`（分支 `feat/bootstrap-installer`，`release_status: candidate`）的 `vl` CLI，在临时隔离克隆（同分支 `jaw-line` 并复制当前未提交的 `FaceLocator.cpp`）上完成全流程验证：

- `vl install --repo <isolated-dsp> --profile software --dry-run --format text`：退出码 `0`，零写入（`.verilantern/` 未创建）。
- `vl install --repo <isolated-dsp> --profile software --format text`：退出码 `0`。
- `vl install --repo <isolated-dsp> --check --format text`：退出码 `0`（`就绪`）。
- 二次重跑 `vl install --repo <isolated-dsp> --profile software`：退出码 `0`，全部操作均为 `unchanged`（幂等零 Diff）。
- 无 `VERILANTERN_WORKSPACE` 环境变量运行 `vl doctor <isolated-dsp>`：退出码 `0`，`status: ready`，`healthy: true`，所有特权策略授权均为 `false`。
- `FaceLocator.cpp` 与 `README.md` SHA256 在安装前后字节级一致。

## 3. 真实本地 DSP 仓库安装与核验

在隔离副本全部通过后，向用户指定的本地 `Elespeed/dsp` 仓库安全接入同一精确候选提交 `9a4803109b76506fd8dfcda13c727257ac6ab249`（候选身份，非正式 `main` 发行版）：

- `vl install --repo <local-dsp> --profile software --project dsp --dry-run --format text`：退出码 `0`，确认仅涉及引导接入文件。
- `vl install --repo <local-dsp> --profile software --project dsp --format text`：退出码 `0`。
- `vl install --repo <local-dsp> --check --format text`：退出码 `0`（`就绪`）。
- 二次重跑 `vl install --repo <local-dsp> --profile software --project dsp`：退出码 `0`，全部 8 项操作 `unchanged`（幂等零 Diff）。
- 最小接入验收任务：在根工程 `dsp` 下创建 `bootstrap-acceptance` 任务，`vl status <local-dsp> --write` 退出码 `0`，无环境变量 `vl doctor <local-dsp>` 返回 `status: ready` / `healthy: true`（全部 6 项特权授权为 `false`），`vl task context dsp bootstrap-acceptance --repo <local-dsp> --format text` 成功恢复任务上下文。

### 变更与保留清单（DSP 仓库仅本地接入，未 commit/push）
- 新增：`AGENTS.md`（仅含边界引导区）、`.verilantern/install.yaml`（无本机私有路径）、`.verilantern/policy.yaml`、`.verilantern/managed.yaml`、`.verilantern/managed/projects/dsp/`（含 `bootstrap-acceptance` 最小任务）。
- 追加边界忽略块：`.gitignore`（忽略 `.verilantern/local/`、`.verilantern/runs/` 等）。
- 本机忽略与外部工作区：`.verilantern/local/install.json`（Git 忽略）与仓库外同级 `<repo>-vl-workspace/`（含 `workspace.yaml` 与 `repo-binding.json`）。
- 原有文件字节级保留确认：
  - `FaceLocator.cpp` SHA256（安装前后一致）：`FE0EFCAF899370AE67AA1E20A9F2FA5A9D062C0A5A5F217F5C725DC1EBF08D8C`
  - `README.md` SHA256（安装前后一致）：`293B3200DA7DE3404936E5D19F41BBBF6B38FDDED8D5FDEA582654136F9DD1C0`
  - 全部既有未跟踪目录/归档文件保持原状。

## 4. 原生构建前后同源对比（未启动摄像头）

- 构建命令：`MSBuild.exe "VFWCapture vs2022_includeDll - 20221121\VFWCAPTURE.sln" /p:Configuration=Debug /p:Platform=Win32 /m /nologo /v:minimal`（Visual Studio MSVC `v145` / Windows SDK `10.0.26100.0`）
- 安装前结果：退出码 `0`（成功构建 `VFWCAPTURE.exe` 与 `ImageProc`/`FinalProc`/`TraceFeature`/`ImagePrepare`/`FaceLocator`/`BlinkEyeCheck`/`TraceObject`）。
- 安装后结果：退出码 `0`（与安装前同源一致，零新增告警或错误）。
- 说明：本轮未启动摄像头，未上传任何原始人像视频、私人素材或本机编译产物；C++/MFC 专用运行时自动执行器当前未支持，已如实标注于 `.verilantern/install.yaml`。

## 5. 新会话最短启动提示词（DSP 仓库）

> 在仓库根目录运行 `vl install --check`。检查通过后按 `AGENTS.md` 引导区读取固定检出的 VeriLantern Skill，再运行 `vl status`。
