# Elantio

Elantio 是一套 Verilator 自动化运行与 AI 辅助调试工具。每次运行都会保存实际命令参数、工具版本、源文件清单、日志和结构化的 JSON 结果。配套的调试 Skill 根据这些记录定位问题，并用相同参数复跑来验证修复。

## 快速开始

需要 Python 3.10 或更高版本、GNU Make、支持协程的 C++ 编译器，以及 Verilator 5.048 或更高版本。示例可以在 Linux 或 WSL 中运行。UVM 示例使用 Verilator 5.052 或更高版本和 Accellera UVM 2020.3.2 参考实现。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'

elantio run smoke --config examples/counter/elantio.toml
elantio run lint --config examples/counter/elantio.toml
make -f make/elantio.mk TB=smoke ELANTIO_CONFIG=examples/counter/elantio.toml run-batch
```

计数器示例中的 `bad_expectation` 会故意触发断言失败。运行结果会指出断言内容及其在仿真日志中的行号。

```sh
elantio run bad_expectation --config examples/counter/elantio.toml
```

## 接入已有工程

### 工作区与任务

仓库内的 `.elantio/managed.yaml` 和 `.elantio/managed/` 保存 Project、Task、Prompt 和可跟踪的验收记录。外部 Workspace 使用独立的 `workspace.yaml`，运行证据和 Git 工作树保存在 Workspace 内。`.elantio/runs/` 继续保存独立 Verilator 运行产物。

```sh
export ELANTIO_WORKSPACE="$(dirname "$PWD")/elantio-workspace"
elantio init --repo "$PWD"
elantio init "$ELANTIO_WORKSPACE"
elantio project create-managed product --repo "$PWD"
elantio task create product verify-counter --repo "$PWD"
elantio task edit product verify-counter --repo "$PWD" --prompt-file requirements.md
elantio project create counter --repo "$PWD" --domain digital_ic --scope examples/counter
elantio task create counter verify-counter
elantio task bind product verify-counter --repo "$PWD" --runtime-project counter --runtime-task verify-counter
elantio status
elantio doctor
elantio task sync product verify-counter --repo "$PWD"
elantio task start product verify-counter --repo "$PWD" --trusted-local
```

数字 IC 启动根据注册的验证目标规划并运行矩阵。独立审核继续通过 `task review --requirements FILE` 执行。
Python 工程使用 `--domain python`，由操作者在 Workspace 的
`config/python/<runtime-project>/<runtime-task>.json` 预先登记受保护的测试文件、允许编辑的文件和运行预算。
例如 `{"schema_version":1,"tests":["tests/test_api.py"],"implementation":"src/api.py","timeout":180}`。
路径必须位于已授权范围，`implementation` 可设为 `null` 以仅做验证。引擎使用 pytest 和独立 Codex 审核作为强制门禁，通过后保留候选提交。

[统一激活 Skill](skills/elantio/SKILL.md) · [工作流自动化架构与迁移](docs/workflow-automation.md) · [自举交付和验收](.verilantern/managed/projects/verilantern/projects/self-hosting/acceptance.md)

### 确定性工作流自动化命令

仓库托管状态聚合、依赖调度、上下文构建、生命周期流转与预算监控已下沉至 Python 工作流引擎（详见[架构与迁移指南](docs/workflow-automation.md)）：

- `elantio status . [--write] [--rebuild] [--update-readme]`：递归聚合多层级 Project/Task 四维状态并按需原子刷新派生 `status.json` 与 README 自动区。
- `elantio project sync PROJECT --repo . [--rebuild] [--update-readme]`：沿父子链向上刷新当前项目及全部祖先派生索引。
- `elantio project schedule PROJECT --repo . [--authorized] [--max-parallel N]`：校验 Task/Node DAG 环与非法引用、计算 `Ready`/`Blocked`/`Running` 集合、检测上游变更导致的下游失效并按授权/预算门禁输出候选。
- `elantio task context PROJECT TASK --repo . [--format json|text] [--max-chars N]`：按需构建脱敏且带上游失效校验的 Agent 上下文包。
- `elantio task transition PROJECT TASK --repo . --to STATUS` / `elantio task recover PROJECT TASK --repo .`：经确定性状态机、门禁与操作日志更新任务状态或执行中断/失败/失效节点恢复，并自动刷新祖先索引。
- `elantio project budget PROJECT --repo . [--task TASK]`：查询与供应商解耦的 Agent 用量（未知项标 `unknown`）及任务/项目级预算门禁状态。
- 跨 Agent 通信统一接入 Elvoye V1。使用 `elantio comm status|inbox|send|link-task|lightning-start|lightning-execute`，支持“闪电启动”和“闪电执行：<需求>”。详见 [通信接入指南](docs/agent-communication.md)、[Elvoye V1 协议](https://github.com/Elespeed/elvoye/blob/main/PROTOCOL.md)和[上游接入模板](https://github.com/Elespeed/elvoye/blob/main/docs/AGENTS_INTEGRATION.md)。
- 工程工作流继续独立管理授权门禁、候选分支发布、交付回执、本地租约及独立审核，沿用 `elantio policy`、`elantio publish branch|retry`、`elantio delivery receipt`、`elantio handoff tx` 和 `elantio review record|resolve|history`。
- `elantio capability list|query|check|rebuild --repo .`：面向 Agent 的紧凑能力地图（定义见 [capabilities.yaml](.verilantern/capabilities.yaml)，派生索引 `.elantio/capabilities.json`）。

安装后可用 `elantio`。工作区保存任务记录，工程源码由注册的 Git 仓库管理。先在包含至少一个提交的仓库根目录执行以下示例（Linux / WSL）。

```sh
export ELANTIO_WORKSPACE="$(dirname "$PWD")/elantio-workspace"
elantio workspace init "$ELANTIO_WORKSPACE"
elantio project create counter --repo "$PWD" --domain digital_ic --scope examples/counter
echo '审核 counter 的同步复位约定，并记录验收依据。' | elantio task create counter review-reset --prompt-file -
elantio task plan counter review-reset --backend fake
elantio task run counter review-reset --backend fake
elantio task status counter review-reset --json
elantio task report counter review-reset
```

工作区解析优先使用命令的 `--workspace` 参数，然后使用 `ELANTIO_WORKSPACE`，最后从当前目录向上查找。使用 `task edit` 编辑需求，也可用 `--prompt-file` 从文件或标准输入写入。修改已规划任务的 prompt 后，使用 `task plan ... --backend fake --replan` 冻结新版本。

`fake` 显式运行离线调度用例，检验计划、节点执行、证据及报告。其完成状态只表示模拟工作流执行完毕。真实 EDA 基线和各阶段交付记录见[开发任务清单](.verilantern/managed/projects/verilantern/projects/v1/README.md)。

对于已提交的普通 SV 目标，可以在独立任务工作树运行真实 Verilator。

```sh
elantio task evaluate counter review-reset --config examples/counter/elantio.toml --target smoke --trusted-local
```

`--trusted-local` 授权在本机执行已知可信的配置和 HDL。运行使用 Project 注册时的提交并在任务目录保存原始 simulator result 和证据清单。CLI 返回本次工具评价结果，任务整体验收继续保持 `unknown`。包含外部库、UVM 或复杂 filelist 的工程可使用以下旧入口。

已注册的工程可用 `elantio project scan counter` 发现提交中的仿真目标。对于复用现有验证环境的任务，`elantio task plan counter review-reset --backend codex` 支持生成受校验的 TaskSpec 和计划，归档于任务的 `planning/`。当你明确授权在本机 Codex 处理提示和授权目标清单时，可添加 `--trusted-local`。当前 Codex 规划归档后的执行状态为 `pending`，真实仿真可用前述评价命令。

后续工程操作通过版本化输入执行。

| 命令 | 输入与产物 |
| --- | --- |
| `task design PROJECT TASK --contract FILE --trusted-local` | 冻结模块、端口、需求和角色输出路径，建立独立 Design/Verification 工作树并运行初次仿真 |
| `task verify PROJECT TASK --matrix FILE --trusted-local` | 在绑定的 Git tree 上运行有依赖的 target × seed 矩阵。外部 UVM 库使用 `--external-read` 显式授权 |
| `task resume PROJECT TASK --trusted-local` | 复用已核验的矩阵证据。可用 `--from STAGE` 重跑该阶段及后继。运行可用 `task cancel` 中断 |
| `task debug PROJECT TASK --repair-spec FILE --trusted-local` | 复现已知目标、保护原测试、验证单个 RTL 文件的修复，再运行指定回归 |
| `task review PROJECT TASK --requirements FILE --trusted-local` | 核验真实评价和回归证据并调用独立审核，再生成任务结果与报告 |
| `task integrate PROJECT TASK` | 对已验收版本重新校验并尝试本机快进，供显式调用 |

当前命令范围与验收缺口见 [V1 开发任务清单](.verilantern/managed/projects/verilantern/projects/v1/README.md)。

### Verilator 工程配置

将 `elantio.toml` 放在工程根目录，或者通过 `--config` 指定配置文件。每个运行目标都有自己的名称，多个用例可以共用同一个 testbench，并传入不同的运行参数。

```toml
version = 1

[targets.fifo_smoke]
top = "fifo_tb"
filelists = ["sim/fifo.f"]
include_dirs = ["rtl/include"]
run_args = ["+TRANSACTIONS=100"]
seed = 24
run_timeout = 30
```

| 字段 | 用途 |
| --- | --- |
| `mode`、`top` | 默认模式为 `simulation`，需要指定顶层模块。使用 `mode = "lint"` 执行静态检查。 |
| `filelists`、`sources` | 分别指定已有的 Verilator 源文件清单和按编译顺序列出的源文件。已有清单通过原生 `-F` 传入，清单内的相对路径以该清单所在目录为基准。 |
| `include_dirs`、`library_dirs` | 分别指定头文件和 Verilog 模块的搜索目录。 |
| `build_args`、`run_args` | 分别传入额外的 Verilator 构建参数和仿真运行参数。数组中的每个元素对应一个参数。 |
| `runtime_files` | 将内存初始化文件等运行时输入从工程复制到运行目录，并保持原有的相对路径。 |
| `trace_file` | 指定相对于运行目录的 VCD 路径。testbench 负责设置对应的输出文件名并调用波形导出任务。 |
| `reporter` | `markers` 根据行首的 `PASS` 或 `FAIL` 判定结果。依赖进程退出状态的用例可选 `exit_code`，UVM 用例可选 `uvm`。 |
| `uvm_test`、`seed` | 可选的 UVM 测试类与 Verilator 随机种子。指定测试类后，默认启用 UVM 结果判定。 |
| `jobs`、`build_timeout`、`run_timeout` | 构建并行任务数、构建超时和仿真超时。超时以秒为单位。 |

TOML 中的源文件路径以配置文件所在目录为基准，也可以包含 `${UVM_HOME}` 这样的环境变量。构建在配置文件所在目录执行，仿真则在各自的运行目录中执行。这样即使多个用例并行运行，也能使用相同的相对输出文件名。通过环境变量 `VERILATOR` 或命令行参数 `--verilator` 可以指定 Verilator 可执行文件。

## 查看运行结果

CLI 会输出一行 JSON 摘要，其中包含 `result.json` 的路径。默认情况下，运行产物保存在配置文件所在目录下。

```text
.elantio/runs/<target>/<run-id>/
├── result.json
├── resolved.f
├── build.log
├── sim.log       # 仿真启动后生成
├── trace.vcd     # 配置并成功导出波形时生成
└── build/
```

`result.json` 记录格式版本、运行状态、执行阶段、带日志行号的诊断信息，以及各阶段的命令参数和工作目录。其中的产物路径均相对于本次运行目录。生成的 `resolved.f` 是传给 Verilator 的输入清单，其中也保留工程现有清单的引用。复现时使用记录中的输入，并采用相同版本的源代码和依赖库。 [结果 JSON Schema](src/elantio/schemas/result-v1.schema.json)

将下面命令中的路径替换为 CLI 输出对应的产物路径。VCD 查询的时间范围以波形文件声明的时间尺度为准，起止时间均使用整数刻度。

```sh
elantio inspect path/to/result.json
elantio signals path/to/trace.vcd --match count
elantio wave path/to/trace.vcd counter_tb.count --start 0 --end 40000 --limit 12
```

退出码 `0` 表示通过，`1` 表示失败，`2` 表示命令行参数或配置无效，`3` 表示现有证据不足以判定。配套 Skill 介绍了如何利用结果文件、日志和波形查询开展 AI 辅助调试。 [Elantio Debug Skill](skills/elantio-debug/SKILL.md)

## Python 任务交付与资源

`project create` 用 `--base-ref` 解析注册时的不可变 `base_commit`，可通过 `--target-ref` 单独指定非临时本地集成分支。旧注册的 `base_ref` 继续用作默认集成目标；历史工程可通过 `project migrate-target PROJECT --workspace WORKSPACE --target-ref REF` 写入独立的 `target.json` 而不修改原 `project.yaml`。

- `task status PROJECT TASK --workspace WORKSPACE --json` 显示执行、验收、集成和资源状态。`task report` 读取归档报告。两个命令均可通过 `--revision N` 查询历史 Python 验收。
- `task integrate PROJECT TASK --workspace WORKSPACE` 授权将已通过独立审核的 Python 候选快进到配置的本地目标分支，并保留 `refs/verilantern/archive/` 下的源码引用。可用 `--expected-target SHA` 指定预期目标版本；历史已合入目标分支的验收记录可用 `--record-existing` 只读核对后补登记归档引用和交付回执。
- `task start PROJECT TASK --workspace WORKSPACE --trusted-local` 可恢复检查点或复用已通过的结果。`--fresh` 从当前集成目标启动新的 Python 验收。
- `task resources PROJECT TASK --workspace WORKSPACE preview` 显示资源的归属、依赖、归档、文件逻辑字节、文件分配字节和预计可释放字节。`register PATH KIND` 登记工作区 `resources/PROJECT/TASK/` 下的独占资源，支持 `build`、`simulation`、`cache`、`test`、`log`、`waveform` 和 `evidence`。
- `task resources PROJECT TASK --workspace WORKSPACE archive-failed` 终止当前失败尝试并保留检查点与证据。使用 `--full` 追加自包含的候选 Git bundle。使用 `restore-failed DESTINATION [--revision N]` 将完整归档恢复到指定的空闲路径，目标的父目录需已存在。

## UVM 示例

将 `UVM_HOME` 设为解压后的 Accellera UVM 库目录，该目录下应包含 `src/uvm_pkg.sv`。两个 UVM 测试类共用同一个 DUT 和顶层模块。第二个用例会故意触发 scoreboard 错误。

```sh
export UVM_HOME=/path/to/1800.2-2020.3.2
elantio run uvm_smoke --config examples/uvm_counter/elantio.toml
elantio run uvm_scoreboard_error --config examples/uvm_counter/elantio.toml
```

UVM 结果会记录实际运行的测试类和各级别的报告计数。通过判定要求进程正常退出、实际测试类与请求一致，并且最终汇总中的 `UVM_ERROR` 和 `UVM_FATAL` 计数均为零。兼容性取决于 Verilator 和 UVM 的版本，以及工程使用的具体特性。 [Accellera UVM 下载](https://accellera.org/downloads/standards/uvm) · [Verilator UVM 支持情况](https://github.com/verilator/verilator/issues/1538)

## 运行测试

```sh
python -m pytest -q
```

`tests/unit/` 覆盖解析和结果判定逻辑。`tests/integration/` 通过 CLI 实际调用 Verilator 并检查运行产物。`tests/cases/` 保存专用用例的输入和预期结果。基础集成测试覆盖无 testbench 的 lint、RTL 模块缺失和断言失败等场景。设置 `UVM_HOME` 后，测试套件会一并执行 UVM 集成测试。
