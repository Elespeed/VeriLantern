# V1 开发任务清单

以 [V1 规范](design-spec.md) §16、§17 为交付依据。当前进度见[项目状态](README.md)。各阶段完成时追加测试命令、执行环境、结果、审核意见及可定位的提交或证据。每个阶段由主线审核并提交，子 Agent 只能写指派的文件。发布或集成另行授权。

| 阶段及依赖 | 开发与验证任务 | 验收映射 |
|---|---|---|
| P0 起点 | 审计基线源码和工具链；在干净快照运行原始测试；记录兼容面与证据；隔离开发分支 | A01、A06、A15 的基线 |
| P1 ← P0 | 创建 Workspace、子范围 Project、Task 和 prompt；校验版本、ID、路径、字段、计划闭包和强制 gate；单写者锁和原子状态；经注册的 FakeBackend 执行 fixture、产生可校验报告；兼容旧 CLI | A02、A03、A08、A13、A14 |
| P2 ← P1 | 按 common-dir 锁定 repo；隔离 checkout、策略与明确暂存、Git intent；绑定版本、输入及日志摘要；封装原 Verilator runner；真实运行已有 counter，区分失败、超时、缺工具和 unknown | A01、A03、A06、A08、A10、A15 |
| P3 ← P2 | 从本机 CLI 探测结构化输出与限制；profile 路由、五类角色、独立会话；发布统一 IC Skill；扫描工程 target 和可用工具；验证 strict 缺隔离即阻塞，trusted-local 需明确同意；执行真实规划和非法模型输出测试 | A02、A04、A05、A12、A14 |
| P4 ← P3 | 冻结带需求 ID 的规范和 oracle；Design、Verification 从同一接口在独立 worktree 产出和审查变更；确定顺序集成；为 VCS/ModelSim/Questa 实现可信注册命令、受限参数模板、输入校验、结果解析与运行许可探测；支持创建、复用、扩展和混合阶段；执行 counter、FIFO、UVM 并验证有效比较 | A04、A05、A06、A08、A10 |
| P5 ← P4 | 保存和复现失败，验证根因假设、修复并同参数复跑；所有 required target × seed 回归；预算与无进展停止；指纹失效及显式 replan；中断对账和取消；测试重复恢复、篡改证据与 oracle 保护 | A07、A08、A09、A10 |
| P6 ← P5 | 对同一版本执行独立只读审核和程序门禁；输出需求追踪、TaskResult 及失败报告；以证据更新 Project Memory；显式 integrate、目标 ref 比较和竞争/冲突处理 | A05、A08、A10、A11、A15 |
| P7 ← P6 | 运行 C01–C10 基准及负例；验证可信注册命令、可用商业工具、非 HDL fixture、wheel 包外运行；两条真实 Agent 任务；逐项报告 A01–A15 的证据、来源和限制 | A01–A15 |

## 持续审核

每次在开发分支上运行本阶段测试及受影响的旧测试，记录真实工具、模拟后端、跳过或阻塞的区别。检查 staged diff、用户工作树和预期提交父节点。新协议或兼容例外需记录原因、影响及验证方法。阶段验收记录归入相应任务目录。P7 以最终固定版本复核所有 MUST。
