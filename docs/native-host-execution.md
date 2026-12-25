
# 原生宿主执行

Windows 是 Elantio 的主要宿主。默认 `native` 直接调用 Windows 工具及 Python。
独立 Linux 安装同样使用 `native`，由 Linux 进程独立运行工具并管理本地 Workspace。
`windows` 和 `linux` 只接受对应的当前宿主。在 Windows 上如需 Linux 工具，显式选择
`wsl`，并可指定 `wsl_distro`。未指定时使用 Windows 配置的默认发行版。

## Workspace 与执行边界

发起任务的宿主拥有唯一权威的 Workspace、Project、Task、策略、授权、Git 版本和证据。
Windows 调用 WSL 时，WSL 只在已有的盘符挂载路径上执行工具。Elantio、工作流状态、
Git 操作和交付均由 Windows 侧管理。WSL 发行版中无需安装 Elantio，也无需另建
Workspace、克隆副本或同步一套任务状态。独立 Linux 安装由 Linux 侧完整管理自己的
Workspace。

适配器把 `D:\工程 文件\repo` 映射成 `/mnt/d/工程 文件/repo`，并显式传递
`--cd` 与 `--exec`。UNC 路径及非标准盘符挂载会被阻断。若调用方提供 `repo_root`，
工作目录必须在该根目录内。验证工作树指针及已有的反向指针时，以发起宿主可见的路径
为准。注册仿真和软件验收的证据目录继续遵循现有工作流的目录与版本绑定。

WSL 只接收通过 `env` 显式声明并通过 `WSLENV` 转发的 Windows 环境变量。
WSL 自身的环境仍由发行版管理。命令参数按数组传递。嵌在参数中的路径应由调用方
按对应工具的参数语义转换。

## 调用与探测

Python API `run_host_command` 返回目标、宿主、映射后的工作目录、退出码、超时和阻断诊断。
`detect_wsl_availability()` 探测配置的默认发行版，传入名称可验证指定发行版。
`probe_host_tool("verilator", target="wsl", wsl_distro="Ubuntu-22.04")` 检查发行版中是否有
可执行的 Verilator。工具探测只确认存在性，版本与许可证由工作流的实际执行证据确认。

仿真运行器、注册仿真命令和 Python 验收入口接受 `execution_target` 与 `wsl_distro`。
为 WSL 注册仿真时，使用 Windows 可读取和校验摘要的挂载盘上的 Linux 可执行文件。
软件工作流在 WSL 模式下使用发行版中的 `python3` 和 pytest 运行验收测试，Agent 调用
与 Git 操作留在发起宿主。

超时或取消时，适配器停止本地进程树。使用 WSL 的工具应避免启动脱离前台的持久进程，
因为终止 Windows 启动器无法保证清理发行版内已经脱离的任务。
