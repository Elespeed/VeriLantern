# Resource Lifecycle — 实际案例补充要求

VeriLantern，启动。

可以使用luna high子agent

当前 `git-baseline-consolidation` Task 已完成，最新 main 为 `0982981`。从最新主线创建新的短生命周期开发分支，在 Self-Hosting Project 下执行 resource-lifecycle Task。



首先读取已完成的基线整合任务：



`.verilantern/managed/projects/verilantern/projects/self-hosting/tasks/git-baseline-consolidation/`



重点阅读 report.md、evidence/git-after.txt、evidence/runtime-dependencies.txt 及候选归档记录。



在原有 Integration and Resource Lifecycle Management 实施要求基础上，增加以下强制要求。

## 1. 历史结果与物理工作树解耦

已验收、已集成并完成归档的任务，应当能够在原候选 Worktree、Integration Worktree 和临时分支被删除后，正常查询任务状态、查看验收报告及返回已有有效结果。



需要重新执行时，根据可验证的源码版本和归档重建必要的工作树，而不是要求旧工作树永久存在。



区分历史验收结果查询和针对当前源码的新一轮验收。

## 2. Git 引用解耦

明确区分不可变的 base_commit、集成目标 target_ref、candidate_commit 和长期归档引用。



历史任务的证据读取不得无条件依赖旧开发分支名称继续存在。



兼容旧版 Project 注册协议。不得通过直接修改历史注册文件或重算证据哈希来伪造兼容。

## 3. 统一任务状态

调查并解决通用 task status 输出 created，而软件域已经 completed 或 blocked 的问题。



提供统一的权威状态查询，明确 Execution、Acceptance、Integration 和 Resources 四个维度。



资源回收必须依据真实执行状态、交付回执、资源所有权和依赖关系，不得只读取单一领域的状态文件。

## 4. 扩展资源管理范围

除 Git Branch 和 Worktree 外，还需管理：

- 临时构建目录。
- 仿真输出。
- 可重建缓存。
- 临时测试目录。
- 大型日志及波形。
- 必须保留的验收证据。

提供实际磁盘占用统计及可释放空间预估，区分逻辑大小和实际分配空间。

## 5. 任务交接与执行连续性

任务必须能够跨 Agent 会话和模型继续执行。



每个关键阶段完成后保存检查点、证据及剩余事项。



尚未执行的普通工作不得被视为阻塞。能够自行解决的前置条件应主动解决。



当某个操作确实被阻塞时，继续执行其他不依赖该操作的安全工作。

## 6. 真实验收案例

优先在临时仓库中验证完整生命周期。



必须额外验证：成功候选已经集成且证据归档后，删除全部临时 Worktree 和候选分支，再次查询原 Task，应能正确返回历史验收结果。



验证失败候选在任务终止后的默认精简保留策略，以及用户要求完整归档时的恢复能力。



完成独立审核后，再针对当前真实仓库中残留的两个自举 Workspace、四个运行时 Worktree、历史 oracle 分支和旧 V1 工作树进行只读回收预演。



输出每项资源的依赖、归档情况、是否可回收及预计释放空间。未经针对真实资源的最终授权，不执行破坏性清理。

## 7. 交付原则

不重复实现现有成熟功能，不扩大至无关架构重写。



保留 V1 P4–P7 的原有验收状态。



完成真实测试、独立审核和资源生命周期试点后，交付可审查的 Git 提交及完整工程记录。



以实际实现和可复现验收结果为完成条件，而不是仅生成设计方案或阶段性汇报。