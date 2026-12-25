# P5 有界修复与增量验证

`task debug --repair-spec FILE --trusted-local` 绑定原目标、seed 和明确授权的单个 RTL 文件。程序先运行并重放相同失败，再将受限诊断交给 Debug，向独立 Design 会话请求候选。所有其余跟踪文件冻结，候选在角色工作树中经原参数复跑以及全量指定回归通过后，才更新集成分支。保存失败与修复证据、角色 SHA、回归和验收状态。候选最多尝试配置次数，跳过重复内容。覆盖范围限单 RTL 文件，复杂跨文件修复和测试 oracle 审批仍有差距。

`task resume --trusted-local` 对验证矩阵使用原输入，校验 Prompt、配置、工具、源码 tree、外部依赖和证据文件。可用 `--from STAGE` 重跑指定阶段及后继，受损证据会触发重跑。商业工具证据在恢复时重新执行。矩阵可通过 `task cancel` 请求中断，本机 Verilator 进程支持主动终止；商业工具在当前注册步骤返回后检查中断请求。中断与 Git 发布的进一步统一对账仍待实现，特别是 Debug 运行的继续执行能力。

真实 EDA 回归使用已注入递增错误的临时 counter。离线角色夹具提供候选，一条路径真实复现并修复、用相同参数和额外 seed 回归，另一条无进展路径按预算停止，原用户仓库与 oracle 哈希保持一致。单次运行接管工具累计期限保留旧 CLI 默认配置，Windows 受控进程终止覆盖子进程树。

WSL Verilator 5.052 定向回归见 `.verilantern/evidence/p5-targeted.xml`，24 项通过、两项本轮未指定 UVM_HOME 而跳过。真实 UVM 证据见 P4。Windows 的取消、矩阵验证和旧任务 CLI 定向回归 8 项通过。审核覆盖缺证据重跑、按阶段失效、同种子失败复现、失败候选不更新 integration、协作取消和 P4 Git 对账。真实诊断和候选分段复验见下文，FIFO 指针故障和完整通用任务重启还需验证。

## 真实 Codex 诊断与候选复验

本次公开 counter 注入 `+1 → +2` 后两次以 seed 42 得到期望 3、实测 6 的原始证据。240 秒尝试成功返回真实 Debug 诊断，随后 Design 请求超时。原生 Windows Codex 再执行一次 Design 并正常返回候选。将两份经归档的真实输出交给同一修复引擎重放，原目标和 seed 通过，lint 与 smoke(seed 43) 回归通过。候选通过后更新了临时任务分支，提交 `546be3c386655270c3435524b08a44f0ad6b23a3`，tree `1c253dfe10646c1efc9245a483cda167cc85264a`。原始超时、诊断、候选、回放及完整报告位于 `.verilantern/evidence/p7-real-debug/`。跨进程分段重放有证据，单次命令不中断完成仍待复验。
