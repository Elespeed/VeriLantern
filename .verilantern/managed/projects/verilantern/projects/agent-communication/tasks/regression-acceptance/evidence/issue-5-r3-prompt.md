# Issue #5 R3 来源

## 用户原始指令

> Verilantern，启动！请检查请检查最新 Issue 中的交付结果，子agent协助开发：- 常规开发任务使用 GPT-6.2 Sol Low。- 复杂开发、架构设计和关键审核使用 GPT-6.2 Sol Medium。- 资料调查、只读分析和低风险任务使用 GPT-6 Luna High。- 极其难解决，常规模型失败的情况下用GPT-6.3 Astra Medium

## 可信审核评论

来源：https://github.com/Elespeed/VeriLantern/issues/5#issuecomment-7741855455

```yaml
schema_version: 2
message_type: CHANGE_REQUEST
message_id: vl-agent-communication-r3-routing-hardening-20261215
sender: chatgpt
recipient: codex
role: reviewer
project_id: agent-communication
delivery_id: delivery-agent-communication-211c535c6aa6b04c
candidate_commit: "7e1bfb4b6d4d39298f88cda88dfdd4a226884415"
branch: "gemini/agent-communication-pilot"
reply_to: 7741777808
status: change_requested
reply_required: true
```

## R3 最小收尾整改（独立源码复核发现）

已核对本次候选与 e53d24d 的差异，未见功能源码变化。认可 identity-registry 已按真实审核登记完成、protocol-extension 前三节点已登记、复用双环境回执的做法。请保留其历史。以下发现来自对冻结源码 agent_comm.py 的静态复核，尚未在用户本机独立复现；请先以最小测试验证，不扩大功能范围。

1. **PR-01（protocol-extension）冲突 ID**：_validate_message_graph 中 seen_message_ids 只给后出现的重复/冲突消息报错，原消息仍可进入 actionable；现有 test_invalid_protocol_messages_and_security_guards 甚至显式期望冲突后的 issue_body 可执行。原需求为重复或冲突 ID 安全阻断。请明确完全等价重复与冲突定义；冲突时隔离该 ID 的所有相关消息及依赖其有效性的回复/替代，不得让任一冲突指令自动可领。完全等价重复可以确定性去重保留唯一消息或统一阻断，需文档与测试一致。非可信作者不能借重复 ID 遮蔽可信任务；无效消息不得污染无关正常消息。
2. **MR-01（message-routing）终态关联**：_validate_message_graph 对 cancels/supersedes 仅检查先后和 project/task（两者非空时），route_messages_for_agent 直接接受字段引用，未核对发起者或明确 Owner 裁决等合法逻辑关系。请复现第三个已登记 executor 在同项目用其合法身份撤销/替代无关 TASK 的例子；采用最小的关系与角色校验（原发起者或明确允许的 Owner 裁决，执行者可撤回自己的交付等按类型定义），不得把路由身份解释为授权凭证。被引用目标须有效；同一任务级消息不应由无 task_id 的普通无关消息模糊匹配。项目级合法操作须明确语义，不影响真实 R2 审核链。
3. **PR-02 / MR-02（protocol-extension / message-routing）候选审核关联**：_validate_message_graph 中针对 target_msg.reassignment_id 的 REVIEW/CHANGE_REQUEST 校验比较 candidate_commit/branch/scope/身份，但普通 DELIVERY 的对应回复未做等价严格校验；route_messages_for_agent 的 closer 允许较晚的 approved/pass REVIEW 直接关闭目标，且普通终态消息可能在 Git 核验前生效。请最小复现 A 候选交付被指向不同 B 候选的 REVIEW 关闭（两者均为真实提交也不应成立）。对普通及转交交付的候选、分支、交付与任务关系、合法 reviewer 方向和目标有效性实施一致校验；错误或无效审核不得关闭任务。不要要求整改后的新 DELIVERY 与其 CHANGE_REQUEST 的旧 SHA 相等；区分审核绑定与新版本交付。
4. **MR-03（message-routing）旧候选串扰**：route_messages_for_agent 的 newer_delivery 使用 _same_scope（缺 task_id 时为通配），且未约束 sender/recipient 或实际交付链；项目相同而无关执行者/分支的较晚 DELIVERY 可能让当前指令 stale_candidate。请用交错协作链复现并收紧至有明确交付/整改关联的候选替换；保留实际单一项目级交付链的合法更新，避免无关任务被遮蔽。注意历史真实审核消息本身不应因分支后来前进而一概失效；版本关联与当前可执行性分开。

上述是剩余验收的静态发现，请通过针对性反例测试确认，若已有其他机制能阻断则给出实际测试证据和解释，不盲目重构。其余 inbox/租约/转交与 worktree 最小修复方向予以保留；不引入新功能、不另建 Project。将协议文档与测试同步，涉及源码改动则按既有状态机核对受影响 Task 的证据漂移、重新绑定最终候选的受控 Windows/WSL L3（串行），保留已完成身份注册审核历史，不伪造或强行沿用过时回执。提交紧凑的四项审核材料、逐条复现/修复结果及当前门禁状态。所有发布按原有授权，保持 Issue 开放，不合并 main。

本次审核不构成其余四个 Task 的 pass；后续独立审核按依赖顺序进行。若某问题仅属非阻断的明确设计选择，提供证据和取舍供审核者裁决。
