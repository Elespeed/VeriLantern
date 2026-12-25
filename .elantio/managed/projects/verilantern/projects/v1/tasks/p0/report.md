# P0 基线审计

## 输入版本与分支

2026-12-06（Asia/Shanghai）从工作区 `D:/FPGA/VeriLantern` 审计。最初 `git status -uall --short --branch` 返回 `## main...origin/main` 和 `?? docs/VeriLantern_V1_Design_Spec.md`。本地 HEAD 与本地远程跟踪引用同为 `27f8d4f424d99ce615e1b6d2cac2cb4959f0616b`，tree 为 `88df5712f0eb24d95efbad670745152733cfac45`。未查询远端。基线跟踪 26 个文件。

以该 SHA 新建 `codex/v1-engineering` 和同级目录 `D:/FPGA/VeriLantern-v1`。只将用户指定的规范原样复制到开发分支用于版本追溯，SHA-256 为 `888c018ca9d15d35ccee90d294367256bc39e35145fe7af5867290f08fac78bc`。原工作树仍由用户持有。

## 需要保持的契约

| 入口 | 现有行为与可复用实现 | 后续测试边界 |
|---|---|---|
| `cli.py`、`make/verilantern.mk` | `run TARGET --config --output-root --verilator`、`inspect`、`signals`、`wave`；Make 传递 TB、VERILANTERN_CONFIG、VERILANTERN | run 的单行 JSON 含 result/status/phase/reason；退出码 0/1/2/3；inspect 可接收目录 |
| `config.load_target` | 旧 TOML v1、相对配置的路径、环境变量、原生 filelist、lint、测试类、随机种子、超时 | UVM 示例既引用同仓库兄弟目录又引用外部库；新 Task 的权限和输入闭包要覆盖两种情况 |
| `runner.run_target` | 分配 run 目录，记录真实 argv/cwd、日志、版本、阶段、seed、trace；结果经临时文件替换写入 | 保留 simulator result v1；新 TaskResult 单独存放。resolved.f 仅引用原生 filelist，缺少源码、嵌套输入与库的版本哈希 |
| `diagnostics.analyze_log` | markers/exit_code/UVM 汇总与类名、首错与一基行号 | 普通进程退出 0 或日志有 PASS 均不能独立证明有效比较次数；统一评价层还需验证活动证据 |
| `wave.list_signals/query_wave`、旧 Skill | 有界 tick 窗口及 timescale、窗口前的值和截断状态；同 target、seed、运行参数复测 | 保留旧 Skill 路径和 CLI。引用的是信号与 tick，避免将 tick 固定解释为 ns |
| 示例、测试 | counter TB 实际比较一次；UVM 两类复用 scoreboard，负例刻意更改期望值；缺模块例检查 build 诊断 | 负例通过意味着工具正确检出失败。另需有独立 oracle 的 RTL 缺陷基准确证 P5 |
| 打包 | setuptools≥68，Python≥3.10，Python<3.11 需 tomli≥2，测试依赖 pytest≥8。旧 wheel 包含 result-v1.schema.json | 旧 Skill 在仓库根目录，P3/P7 增加 wheel 资源定位与包外实际使用测试 |

`tests/unit` 有 7 个参数化日志判例、首个错误保留和波形窗口，共 9 项。`tests/integration` 有 4 个普通 EDA 用例和 2 个 UVM 用例。既有测试检查结果字段和行为，只抽查 schema_version；后续需另外验证新增协议、路径策略和破坏性输入。

## 基线差距与设计决定

1. 确定性状态与门禁从 P1 开始独立实现，原包没有 Task、DAG、Agent 或 repo 锁。通用核心通过注册表获取领域处理器。项目锁身份须在多个 Project 指向同一 Git common-dir 时仍一致。
2. 旧 runner 将启动失败、超时和非零退出都归为 fail。实测指定不存在的 Verilator 后 run 退出 1、phase=lint、reason=launch_error、工具版本与子进程 exit_code 均为空。P2 以 adapter 分别记录基础设施失败与证据不足，保留原始 run。Windows 的超时处理只终止直接子进程，P5 的 cancel 需额外验证进程树。
3. 工作树分离与授权边界分别验证。旧运行器接受工程配置的构建参数、文件清单、运行文件和搜索路径。调用它之前应验证配置来源、路径和外部依赖授权。受管 Task 默认不运行新生成的任意脚本。
4. 原包没有多阶段发现、独立角色、审核、恢复、项目记忆和集成交付。按[任务清单](../../plan.yaml)中的依赖顺序推进。阶段测试使用临时 repo，防止测试工作树成为用户工程的事实来源。
5. `git check-ignore -v --no-index src/verilantern/core/models.py` 命中旧 `.gitignore:9:core`（core dump 规则）。P1 需允许该 Python 包并以 wheel 和暂存文件清单核验。

## Windows 验证

在开发工作树上使用相同基线源码，Git 2.50.1.windows.1、Python 3.13.5、setuptools 80.9.0、pytest 9.1.1。第一次默认收集遇到宿主机 xonsh pytest 插件在无控制台环境抛出 NoConsoleScreenBufferError。禁用第三方插件自动加载后，9 passed、6 skipped（0.15 秒）。4 个普通用例没有原生 Verilator，2 个 UVM 参数用例报告缺 UVM_HOME。

```powershell
$env:PYTHONPATH=(Resolve-Path src)
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -m pytest -q -ra
python -m verilantern --help
python -m verilantern run nonexistent --config examples/counter/verilantern.toml
python -m verilantern run lint --config examples/counter/verilantern.toml --verilator verilantern-p0-missing-executable --output-root "$env:TEMP/vl-p0-missing"
```

无效 target 得到退出码 2。最后一条用于验证旧 launch_error 的分类。另在基线临时 clone 执行 `python -m pip wheel --no-build-isolation --no-deps -w dist .` 并用 `pip install --no-deps --target installed dist/verilantern-0.1.0-py3-none-any.whl` 安装生成的 wheel。在 repo 外仅将 installed 加入 PYTHONPATH 后，`python -m verilantern --help` 展示四个旧命令，`importlib.resources.files('verilantern').joinpath('schemas','result-v1.schema.json').is_file()` 为 True。

## WSL 与商业工具实测

WSL2 Ubuntu 22.04.5，Python 3.10.12，Git 2.34.1，GNU Make 4.3，g++ 11.4.0。默认 Verilator 5.048。显式选择 5.052 与本地 Accellera UVM 2020.3.2，uvm_pkg.sv 的 SHA-256 为 f7064d1e5f2a87a8827b7da1ddb2ab86acf6efdec17a7ef6814fc3b3b010a366。在临时干净 clone 实测 **15 passed，0 skipped，126.63 秒**。两个 UVM 用例实际运行 counter_smoke 和 counter_bad_expectation，最终 ERROR 分别为 0 和 1。六份 simulator result 均通过旧 Draft 2020-12 schema 校验。另通过旧 Make 包装执行 lint，并用 inspect 读取该次结果。

```bash
audit_dir=$(mktemp -d)
git clone --no-local /mnt/d/FPGA/VeriLantern "$audit_dir/repo"
cd "$audit_dir/repo"
git checkout --detach 27f8d4f424d99ce615e1b6d2cac2cb4959f0616b
export PYTHONPATH="$PWD/src:/root/.cache/verilantern/python"
export VERILATOR=/root/.cache/verilantern/verilator-5.052/bin/verilator
export UVM_HOME=/root/.cache/verilantern/uvm-2020.3.2
python3 -m pytest -ra -vv --basetemp="$audit_dir/runs" --junitxml="$audit_dir/junit.xml"
make -f make/verilantern.mk TB=lint VERILANTERN='python3 -m verilantern' VERILANTERN_CONFIG=examples/counter/verilantern.toml run-batch
```

[实测索引](evidence/P0-results.json)记录每个 run、verdict、版本与文件哈希。本开发工作树的 `.verilantern/evidence/p0/` 保存了复核过的原始日志、结果、VCD、JUnit、清单。二进制构建产物留在临时 clone 中。审计记录由独立测试、源码审阅和工具探测三项分工汇总；主线复核了哈希、schema、JUnit 计数与原工作树状态。

Windows 原生 ModelSim SE-64 2020.4 运行原 counter 成功。默认库映射触发 vlog-17，在空临时目录用独立 modelsim.ini 可复现。下列命令在该临时目录执行，repo 变量指向基线 checkout。模拟在 40 ns 到达 PASS，日志第 20 行记录标记，第 24 行记录 0 errors / 0 warnings。归档 modelsim.log 的 SHA-256 为 892011782e55ebc5d7f1ffbfa45cfb1277f9709a6a6422f2779638713331b678。

```powershell
$repo='D:/FPGA/VeriLantern'
$env:MGLS_LICENSE_FILE='C:\Cdownload\modelsim\win64\LICENSE.TXT'
@('[Library]', 'work = work') | Set-Content -Encoding ascii modelsim.ini
vlib work
vlog -modelsimini modelsim.ini -sv "$repo/examples/counter/rtl/counter.sv" "$repo/examples/counter/tb/counter_tb.sv"
vsim -modelsimini modelsim.ini -c -l smoke.log -onfinish exit work.counter_tb -do 'run -all'
```

该记录验证 ModelSim 工具链；V1 商业工具适配器留待 P4。当前探测的 Windows/WSL PATH 缺少 VCS，独立 Questa 未验证。Windows Codex CLI 0.173.0-alpha.4.1 的登录状态为已登录，exec help 支持结构化输出、JSON、sandbox 和 model 参数。模型调用、角色权限与端到端交付留待 P3–P7 验证。
