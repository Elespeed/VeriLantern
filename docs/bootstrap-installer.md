# Elantio 引导安装

选择官方仓库 [Elespeed/Elantio](https://github.com/Elespeed/Elantio) 中包含本安装器的完整提交，以 40 位 SHA 固定版本。将下列命令中的占位符替换为实际 SHA。把 Elantio 检出到目标仓库之外，使用可编辑安装，让 CLI 与 Skill 来自同一检出。

**Windows PowerShell**

```powershell
git clone https://github.com/Elespeed/Elantio.git
git -C Elantio checkout --detach PINNED_COMMIT
py -m venv Elantio/.venv
.\Elantio\.venv\Scripts\Activate.ps1
python -m pip install -e ./Elantio
```

**Linux / WSL**

```bash
git clone https://github.com/Elespeed/Elantio.git
git -C Elantio checkout --detach PINNED_COMMIT
python3 -m venv Elantio/.venv
. Elantio/.venv/bin/activate
python -m pip install -e ./Elantio
```

目标须为 Git 工作树根目录，刚执行过 git init 的空仓库也可以安装。安装允许目标中存在未提交的工作。Elantio 源码检出须干净，`origin` 须指向官方仓库，且当前提交须包含安装器要求的 Skill 和文档。仓库改名前，安装器也接受 Elespeed/VeriLantern，并记录来源类型。与本地的 `refs/remotes/origin/main` 完全一致的提交记为 `official`，其他提交记为 `candidate`。

```text
elantio install --repo <目标仓库> --dry-run
elantio install --repo <目标仓库> --profile general
elantio install --repo <目标仓库> --check --format text
```

默认目标是当前目录，输出为 JSON。使用 `--project` 指定根工程 ID，有多个根工程时必须指定。使用 `--workspace` 指定仓库外的工作区。首次安装默认创建同级的 `<仓库名>-elantio-workspace`，后续安装默认沿用本机绑定。对于已有内容的工作区，安装器要求有效的仓库绑定。已有 .elantio/ 托管资料时使用 `elantio install --adopt`，保留已登记的工程、历史与权限，并补齐引导记录。尚无共享安装清单的旧仓库须在 `AGENTS.md` 中固定与运行版本一致的 40 位 Elantio 提交 SHA。版本不一致时安装会阻止写入。`elantio init --repo PATH` 仍可单独初始化托管文档。

| 配置 | 能力 |
| --- | --- |
| general | 通用工程、任务和证据管理，构建和测试使用项目工具。 |
| software | 增加软件 Skill 和 Python 运行时支持。C++、MFC 等继续使用原生构建与测试工具，并通过托管工作流记录。 |
| digital_ic | 增加数字 IC 和调试 Skill，按工程配置使用 Verilator 或 UVM。 |

非 IC 工程无需安装 Verilator、Make 或 UVM 即可使用引导和通用工作流。

- `software` 配置声明 Python 支持。使用 `elantio project create <runtime-project> --domain python` 登记运行时工程，创建运行时任务后，在工作区的 `config/python/<runtime-project>/<runtime-task>.json` 配置测试文件、允许修改的实现文件与运行预算。参见 [Python 配置示例](../README.md#工作区与任务)。
- `digital_ic` 配置声明数字 IC 支持。使用 `elantio project create <runtime-project> --domain digital_ic` 登记运行时工程，在项目的 `elantio.toml` 中配置验证目标。可以用 `elantio run <target> --config elantio.toml` 单独运行目标，也可以将运行时任务绑定到托管任务。参见 [Verilator 示例](../examples/counter/elantio.toml)和 [UVM 示例](../examples/uvm_counter/elantio.toml)。
- .elantio/install.yaml 记录团队共享的提交、配置和根工程。AGENTS.md 与 .gitignore 仅有标记中的区块由安装器管理。
- .elantio/local/install.json 保存本机路径与仓库绑定，由 Git 忽略。仓库外的工作区保存运行状态与证据，repo-binding.json 防止其他仓库复用同一工作区。安装后，`elantio status` 和 `elantio doctor` 自动读取本机绑定，也可通过 `ELANTIO_WORKSPACE` 指定工作区。
- dry-run 和 check 只读取。退出码 0 表示成功或就绪，1 表示冲突或检查失败，2 表示参数或路径有误，3 表示前置条件阻塞。

安装时分别锁定 Git common-dir 和工作区路径。进程退出后操作系统会释放锁，锁文件会保留供后续安装复用。每个文件写入前会核对计划时的字节。若安装捕获到异常，回滚仅恢复摘要仍与本次写入匹配的文件，以保留并发修改。如果进程被强制终止或系统掉电，已经完成的单文件写入可能保留。此时先运行 `elantio install --check` 并检查已写入的共享清单、引导区块和工作区绑定，再重试安装。若检查报告冲突，根据原有记录处理冲突后再重试。

## 新会话定位固定 CLI

在目标仓库根目录读取本机的 .elantio/local/install.json。
elantio_cli_executable 是控制台程序路径，缺少该程序时为 null。
python_executable 指向安装时的 Python，cli_entrypoint_kind 表示入口类型，
cli_invocation 保存完整参数数组。缺少控制台程序时，该数组记录 Python 模块入口。

PowerShell

```powershell
$r = Get-Content -Raw -Encoding UTF8 .elantio/local/install.json | ConvertFrom-Json
$exe, $rest = $r.cli_invocation
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Pinned CLI is missing: $exe" }
& $exe @rest install --check
if ($LASTEXITCODE -ne 0) { throw "Pinned CLI check failed" }
```

Linux/WSL（Bash，需 jq）

```bash
mapfile -t vl_argv < <(jq -er '.cli_invocation[]' .elantio/local/install.json)
test -x "${vl_argv[0]}" && "${vl_argv[@]}" install --check
```

确认输出中的 source.commit 与共享安装清单和 AGENTS.md 的固定提交一致，
并核对 source.skills_root 指向该检出的 Skills 目录，再读取其中的 elantio/SKILL.md。
校验通过后，用同一参数数组运行 status 和 doctor。
若记录来自其他操作系统、路径失效或仍为旧版记录，请用当前平台固定检出的
Python 运行 python -m elantio install 刷新本机记录，再校验。
若没有本机控制台入口，使用安装记录里的 Python 模块命令。

旧版 .verilantern/ 元数据在 T03 迁移前可通过 status、doctor、policy show 和 inbox 只读查询。需要写入托管状态时，先完成 T03 迁移。新仓库使用 .elantio/ 和 elantio.toml，运行目标可通过 ELANTIO_CONFIG 指定配置文件。
