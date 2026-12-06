# P3 Codex、角色与工程发现

`project scan` 从注册提交读取授权范围内的 `verilantern.toml`，区分普通 TB、UVM 和 lint，记录目标 ID、配置 blob、工具版本及许可状态。扫描结果只表明资源已发现。归档中的任务计划使用有效的环境与目标 ID，包含固定的评价、回归和独立审核门禁。当前只支持为已有 Verilator 环境规划 verify/review，执行状态仍为 pending。P4 将计划接入角色执行及多阶段验证。

Codex 后端探测执行器、结构化输出参数和登录。规划请求在独立临时目录从 stdin 输入，仅包含任务提示和获授权的目标元数据。严格模式在缺少可验证读隔离时阻塞。经明确授权的 trusted-local 仍选用只读 sandbox。五类角色可以配置独立 profile，实际模型及推理档位只有在后端可信披露时才记录。已安装资源通过 importlib.resources 加载。

代码审核检查了未知目标、跨范围目标、伪完成、固定门禁、输出解码和证据留存。根据独立审阅补充了 Project 配置与 role profile 指纹、已归档文件校验和 CLI 规划状态投影。在 Windows 为重定向的任务 JSON 保持 ASCII 转义，调用方按 UTF-8 解码可直接还原中文。

## 真实调用与限制

按本次明确授权使用仅含公开 counter 示例的临时仓库，运行一次 `task plan counter smoke --backend codex --trusted-local`。实测版本为 `codex-cli 0.174.0-alpha.17`，本机登录状态正常，为本次设置 model 与 reasoning 为 inherit。服务重连期间返回了包含 `agent_message` 和 `turn.completed` 的 JSONL，但进程在 120 秒预算内未退出。引擎记录 `blocked/timeout`，没有激活任务计划。

原始真实输出离线通过同一候选验证规则，目标精确匹配 `smoke`，并生成可检查的 TaskSpec 和 Plan。开发工作树本地 `.verilantern/evidence/p3/real-attempt/` 保存 CLI 元数据、原始事件和 `validated-output/`。事件 SHA-256 是 `9591346e7f7427a14c4e24762c667371be384347a93dbfd9a4a70443e7db47b6`，离线 TaskSpec 的 SHA-256 是 `fd0538c867219ebbf1e563748c73a66c1d7bf8bdbd04382592767a726ca8dbb7`。真实输出校验有证据，正常退出并自动归档的 CLI 路径仍待复验。

## 回归记录

Windows Python 3.13.5 的完整测试为 104 通过、9 项因原生 EDA 条件不足而跳过。WSL Python 3.10.12 的单元、任务 CLI 和真实 Verilator 评价集成为 107 通过，零跳过。真实 UVM 兼容回归的同工具记录见 P2。JUnit 保存在 `.verilantern/evidence/p3-windows.xml` 和 `p3-wsl.xml`。默认严格模式的真实 CLI 命令返回 3，未提交模型请求。

## 公开示例复验

在用户再次授权后，以 `--agent-timeout 240` 复验同一公开 counter。Codex CLI 0.174.0-alpha.17 在 122.07 秒正常退出，返回码 0。程序将校验通过的 TaskSpec 与 Plan 按 revision 2 归档，状态为 planned。目标仍绑定已有 smoke 用例。记录保存于 `.verilantern/evidence/p3/retry-attempt/`，此次运行没有开始任务执行。
