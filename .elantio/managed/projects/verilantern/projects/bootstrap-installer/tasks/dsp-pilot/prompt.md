# Issue #6 — Task 2: DSP Real Repository Pilot

来源：https://github.com/Elespeed/VeriLantern/issues/6

## 用户指令摘录

安装器通过验收后，将 VeriLantern 安装到用户指定的本地 `Elespeed/dsp` 仓库目录（私有本机绝对路径不写入公开记录），保留所有原有代码及配置，并完成安装检查。按照现有工作流提交候选成果并回复 Issue。

## 目标与要求

目标仓库：`Elespeed/dsp`（浙江大学数字信号处理综合实验，Visual Studio C++/MFC，Win32，工具集 v145，Windows SDK 10.0.26100.0）。
默认选择 `software` profile（通用软件管理 + 现有原生 C++ 工具适配），不强行套用 Python 测试/RTL 仿真；如实标明专用 C++ runtime 未支持。

1. 先只读核对 Git root、origin URL、HEAD、分支、用户未提交/未跟踪文件。
2. 先在隔离的 DSP 副本/独立工作树执行新安装器 `dry-run`、`install`、`check`、重复安装及 VL `status`/`doctor`；通过后再向用户指定真实本地仓库安全接入同一已验证的精确候选版本。
3. 创建或沿用 DSP 根 Project，保存既有开发规则；新建最小安装/接入验收 Task 并检查新会话能依据 `AGENTS.md` 发现官方 Skills、Project/Task、身份/权限与上下文。不迁移或伪造此前的课程实验历史。
4. 在实际环境按 README 识别可用的 MSBuild/Visual Studio `Debug|Win32` 构建及既有离线 BMP/视频检查工具，执行可复现的最小构建或离线 smoke，尽可能接入前后同源比较。不自动启动摄像头，不上传原始人像视频、私人素材、密钥、日志或本机生成物。
5. DSP 仅本地安装，不自动提交或推送 DSP 分支、创建远程 Issue 或扩大该仓库策略；清楚标记候选版本身份。
