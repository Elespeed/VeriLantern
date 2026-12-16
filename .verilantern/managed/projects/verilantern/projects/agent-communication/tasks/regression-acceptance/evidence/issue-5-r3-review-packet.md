# Issue #5 R3 审核材料

R3 冻结源码 `741a3ad520c1bce2ff6b1aa70a03a079280478a6`，源码快照 SHA-256 `28f66db15475bc4aad3061d0bb5de2e55f1eb49f0ac5e3122ddc86c32ec7abb4`。[R3 整改来源](https://github.com/Elespeed/VeriLantern/issues/5#issuecomment-7741855455)

| 审核项 | 改动和验证 |
| --- | --- |
| PR-01 | 冲突 ID 整组隔离，无效引用和依赖关系不得生效。等价重发保留最早有效消息。既有冲突测试现验证两条消息均阻断。 |
| MR-01 | 撤销和替代明确核验消息双方、项目与任务。原发送方可更新自己的消息，所有者裁决需满足协议。既有终态回归覆盖有效撤销和替代。 |
| PR-02 / MR-02 | 交付审核与整改请求严格匹配交付 ID、候选、分支、任务和审核方向。历史候选可通过 Git 分支祖先关系核验。历史审核与更晚独立交付的回归用例通过。 |
| MR-03 | 候选更新要求项目、任务、分支、协作双方和交付链匹配。交错回归验证独立交付不会使整改请求过期，而明确回复该整改请求的交付可以替换候选。 |

用冻结版本读取真实 Issue #5，9 条结构化消息均通过协议关联校验。历史 R2 审核继续作为已完成记录，R3 仍是唯一待处理消息，当前本地提交领先远端候选。

| 环境 | 通过 | 失败 | 错误 | 跳过 | 原始回执 |
| --- | ---: | ---: | ---: | ---: | --- |
| Windows，Python 3.13.3，Git 2.50.1.windows.1 | 433 | 0 | 0 | 20 | [L3 回执](runs/20261216T034714-da0d935dfa/receipt.json) |
| WSL，Python 3.10.12，Git 2.34.1，Verilator 5.048 | 448 | 0 | 0 | 5 | [L3 回执](runs/20261216T035958-d9fd490fe8/receipt.json) |

两次运行使用 pytest 9.2.0 串行执行。Windows 缺 Verilator、UVM 和目录符号链接创建权限。WSL 跳过 UVM 用例。引擎已复核原始日志、JUnit 和候选哈希。

```powershell
.\.venv\Scripts\python.exe -m verilantern project verify agent-communication --repo . --tier l3 --task regression-acceptance --require-clean-source --timeout 2400
```

```sh
env -u UVM_HOME PYTHONPATH=src python3 -m verilantern project verify agent-communication --repo . --tier l3 --task regression-acceptance --require-clean-source --timeout 2400 --verilator /usr/local/bin/verilator
```

按依赖顺序审核。以下四项均已收集新快照的受控测试证据，任务级独立验收待办。

| 任务 | 审核范围与证据 |
| --- | --- |
| `protocol-extension` | 冲突判定、无效引用隔离、普通及转交交付的审核绑定。[证据](../../protocol-extension/evidence/collected.json) |
| `message-routing` | 终态合法关系、候选替换、历史审核和交错协作。[证据](../../message-routing/evidence/collected.json) |
| `inbox-and-recovery` | 收件箱只读路径、租约和转交回归、真实 Issue 关联验证。[证据](../../inbox-and-recovery/evidence/collected.json) |
| `regression-acceptance` | 协议文档、Windows 与 WSL L3、现有试点及严格审计。[证据](collected.json) |

严格审计退出码为 3。身份注册的原审核、`completed` 状态和旧回执保留。R3 修改的共享测试文件触发该任务的证据漂移，下游验收等待重新审核与绑定。由于新快照还没有可纳入严格审计的任务审核绑定，审计的双环境汇总标记仍为 false。两份 R3 受控回执已独立核验并登记至上表四项。[严格审计结果](issue-5-r3-strict-audit.json)

本轮通过 Codex 原生委派请求 GPT-6 Luna High 复核已发布证据，GPT-6.2 Sol Medium 实现及复核核心关联，GPT-6.2 Sol Low 同步协议文档。实际模型、思考等级和用量为 `unknown`。
