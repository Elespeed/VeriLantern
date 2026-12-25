# P2 Git 与真实 Verilator 执行

`task evaluate` 从 Project 注册的基线创建任务工作树，并在 task lock 和 repo common-dir 写锁下执行。首次运行使用注册 SHA，后续运行使用受管分支当前提交。原有 `verilantern run` 执行器负责构建、仿真、波形和原始结果。任务证据另存于工作区，记录被测 commit/tree、实际 checkout 文件哈希、Verilator 入口与版本、运行参数、seed、证据产物哈希。

P2 采用独立的 `task evaluate` 命令。它用于直接证明既有工程的真实工具链，保留 P1 的模拟计划协议，后续由领域工作流调度此能力。评价 `pass` 表示仿真结果通过。任务验收同时需要回归、有效验证活动和独立审核，故此命令记录 `acceptance=unknown`。

受管入口当前验证仓库内普通 Verilog/SystemVerilog 和简单 filelist。包含未授权依赖、复杂 filelist、UVM 或执行扩展参数的目标由后续阶段适配。读取范围从 Project 明确给定。缺可执行文件、策略拒绝及超时会阻塞，缺少阳性证据为 `unknown`。有诊断的失败保留失败类型待判定。用户通过 `--trusted-local` 明确授权本机执行已有源码及配置。P2 尚缺进程级强隔离。

候选提交 API 检查冻结路径和显式允许路径集合，隔离预暂存索引，限制变更对象类型和文件大小，通过临时索引生成提交，并以预期旧 SHA 更新任务 ref。提交前记录 intent 供对账。独立角色分支与冲突调度按后续阶段落地。

## 复现

先安装项目，在 Linux 或 WSL 中选择本机可用的 Verilator，然后创建位于工程外的 Workspace。

```bash
export VERILANTERN_WORKSPACE="$(mktemp -d)"
export VERILATOR=/root/.cache/verilantern/verilator-5.052/bin/verilator
vl workspace init "$VERILANTERN_WORKSPACE"
vl project create counter --repo "$PWD" --domain digital_ic --scope examples/counter
printf '%s\n' '验证已有 counter' | vl task create counter smoke --prompt-file -
vl task evaluate counter smoke --config examples/counter/verilantern.toml --target smoke --trusted-local
```

独立 CLI 实测命中基线提交 `27f8d4f424d99ce615e1b6d2cac2cb4959f0616b`、tree `88df5712f0eb24d95efbad670745152733cfac45`，Verilator 5.052 实际执行 `smoke` 得到 `pass`。归档位于开发工作树 `.verilantern/evidence/p2-cli/`，其中 `result.json` 的 SHA-256 是 `d7d7239994b3cafa440471c9ada0fc70cb3624054010f4d1aaa4903dd59a4cb4`。原始工具产物与 manifest 的哈希已复核。

## 测试与审核

Windows Python 3.13.5 执行单元与集成测试，76 通过、9 个 Verilator/UVM 测试因原生环境缺工具或依赖而跳过。WSL Python 3.10.12 使用真实 Verilator 5.052 执行单元、任务 CLI 和本阶段评价测试，79 通过，零跳过。另使用同一 Verilator 和 UVM 2020.3.2 运行 6 项旧版 EDA 集成测试，全部通过。原始 JUnit 保存于 `.verilantern/evidence/p2-windows.xml`、`p2-wsl.xml` 和 `p2-legacy.xml`。

独立 Git 实现与主线评价集成均审查了用户工作树隔离、路径范围、冻结文件、预期 ref、外部过滤器和 hooks。主线用真实仿真复核 pass、断言报错 fail、无标记 unknown，并测缺工具和范围越权的 blocked。Windows 默认注册了 LFS 过滤器，仅在实际文件启用外部过滤器时拦截。Git intent 的候选更新对账已测，完整 Task 恢复按 P5 验收。
