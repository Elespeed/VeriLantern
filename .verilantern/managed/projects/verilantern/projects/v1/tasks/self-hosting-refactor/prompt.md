## **一、🔍 当前文件夹存在的问题**

目前 [docs/](https://github.com/Elespeed/VeriLantern/tree/codex/v1-engineering/docs?utm_source=chatgpt.com) 的结构大致如下：
```plaintext
docs/
├── README.md
├── VeriLantern_V1_Design_Spec.md
├── implementation/
│   ├── Acceptance.md
│   └── Tasks.md
├── templates/
│   └── project-task.md
└── projects/
    └── verilantern/
        ├── README.md
        ├── project.yaml
        ├── status.json
        └── projects/
            └── v1/
                ├── README.md
                ├── design-spec.md
                ├── plan.md
                ├── project.yaml
                ├── status.json
                └── tasks/
                    ├── p0/
                    ├── p1/
                    ├── p2/
                    ├── p3/
                    ├── p4/
                    ├── p5/
                    ├── p6/
                    └── p7/
```

其实 Codex 已经初步进行了 Project、Task 的划分，但还没有真正统一文档管理逻辑。

|   |
| - |

当前问题

|   |
| - |

具体表现

|   |
| - |

历史入口残留

|   |
| - |

`implementation/` 下的两个文件已经只是跳转链接

|   |
| - |

Prompt 缺失

|   |
| - |

各个 Task 的原始需求被压缩在 `task.yaml` 中

|   |
| - |

设计规范职责混杂

|   |
| - |

`design-spec.md` 同时包含给 Codex 的指令、架构设计、开发计划和验收规范

|   |
| - |

信息重复

|   |
| - |

`README.md`、`status.json`、`state.json` 都记录进度，存在不同步风险

|   |
| - |

规范未统一

|   |
| - |

当前文档 Task 模板与 VeriLantern 自己定义的运行时 Task 协议并不完全一致

|   |
| - |

Skill 不完整

|   |
| - |

目前只有 IC 和 Debug Skill，没有专门面向通用软件工程开发的领域 Skill

**最核心的问题不是文件夹太多，而是每个文件的职责还没有彻底分离。**

## **二、🏗️ 建议采用的工程层级**

总项目名称我建议使用 **VeriLantern Development**，而不是 Implement VeriLantern。因为未来除了实现，还会有维护、架构升级、性能优化等工作。

**VeriLantern Development**

总项目

**V1 — Engineering Framework**

P0



基线与环境审计

已完成

P1



通用工作流核心

已完成

P2



Git 管理与真实工具执行

已完成

P3



Codex 与多 Agent 协作

已完成

P4



从零设计与混合验证

待验收

P5



自动 Debug 与任务恢复

待验收

P6



独立审核与交付

待验收

P7



完整系统验收

待验收

**V2**

未来版本

这里有一个重要的概念：**P0～P7 是 Project 下的 Task，而不是单个 Task 内部的执行阶段。**



例如 P4 本身还可以有资料调查、方案设计、代码实现、测试、Debug、审核等执行节点（Node）。



这样整个层次就统一了。

## **三、📂 推荐的最终文件夹结构**

保留现有的 Project 层级，但统一每一级的文件职责。
```plaintext
docs/
├── README.md
│
├── templates/
│   ├── project/
│   └── task/
│
└── projects/
    └── verilantern/
        ├── README.md
        ├── project.yaml
        ├── prompt.md
        ├── status.json
        │
        └── projects/
            └── v1/
                ├── README.md
                ├── project.yaml
                ├── prompt.md
                ├── plan.yaml
                ├── status.json
                │
                ├── spec/
                │   ├── requirements.md
                │   ├── architecture.md
                │   ├── protocols.md
                │   └── acceptance.md
                │
                ├── memory/
                │   └── accepted-facts.jsonl
                │
                └── tasks/
                    ├── p0/
                    ├── p1/
                    ├── p2/
                    ├── p3/
                    ├── p4/
                    ├── p5/
                    ├── p6/
                    └── p7/
```

其中每个 Task 都采用统一结构。例如：
```plaintext
tasks/p4/
├── prompt.md
├── task.yaml
├── plan.yaml
├── state.json
├── report.md
│
├── research/
│   └── sources.md
├── spec/
│   └── requirements.md
├── artifacts/
└── evidence/
```

后面几个文件夹按需创建即可，不要为了形式统一而生成大量空文件夹。

## **四、📑 每个文件究竟负责什么？**

这是我认为最值得规范化的地方。

|   |
| - |

文件

|   |
| - |

职责

|   |
| - |

产生者

|   |
| - |

`prompt.md`

|   |
| - |

用户最初提出的需求

|   |
| - |

Human

|   |
| - |

`project.yaml`

|   |
| - |

项目定义、范围、任务索引

|   |
| - |

管理层

|   |
| - |

`task.yaml`

|   |
| - |

结构化任务目标与约束

|   |
| - |

Planning Agent

|   |
| - |

`plan.yaml`

|   |
| - |

执行节点、依赖和验收门禁

|   |
| - |

Planning Agent

|   |
| - |

`state.json`

|   |
| - |

当前任务执行状态

|   |
| - |

工作流引擎

|   |
| - |

`spec/`

|   |
| - |

冻结的技术规范

|   |
| - |

Agent + 审核

|   |
| - |

`research/`

|   |
| - |

调查资料与参考来源

|   |
| - |

Research Agent

|   |
| - |

`artifacts/`

|   |
| - |

工程中间产物

|   |
| - |

执行 Agent

|   |
| - |

`evidence/`

|   |
| - |

测试、日志、版本等证据

|   |
| - |

工具与引擎

|   |
| - |

`report.md`

|   |
| - |

最终结果与未完成事项

|   |
| - |

Review Agent

|   |
| - |

`memory/`

|   |
| - |

已验证、可供后续任务复用的知识

|   |
| - |

工作流引擎

|   |
| - |

`README.md`

|   |
| - |

供人类阅读的导航与摘要

|   |
| - |

自动汇总

### **你刚才提到的原始清单放在哪里？**

你的理解是对的。



我们之前交给 Codex 的那份完整 V1 实施要求，应该作为 V1 Project 的初始输入保存在：
```plaintext
projects/verilantern/projects/v1/prompt.md
```

目前仓库的 `design-spec.md` 已经有约 58 KB，包含原始实施指令、架构设计、协议、P0～P7 路线及 A01～A15 验收要求。



建议将现存完整文档作为原始实施输入的快照保留，再拆分出各个规范文件。不要直接覆盖历史需求，也不要让 Agent 每次都读取整份文档。

**prompt.md**

我们最初希望实现什么？

**spec/**

技术要求是什么？

**plan.yaml**

具体怎么实现？

**Tasks P0 — P7**

分解目标，独立执行

**state.json**

现在做到哪里？

**report.md**

实际上完成了什么？

**Project Memory**

哪些经验值得留给后续任务？

## **五、🧩 增加通用软件工程 Skill**

目前仓库实际存在的 Skill 只有：
```plaintext
skills/
├── verilantern-ic/
└── verilantern-debug/
```

但开发 VeriLantern 本身属于软件工程，而不是数字 IC 工程。因此，我建议增加：
```plaintext
skills/
├── verilantern-engineering/
│   └── SKILL.md
├── verilantern-software/
│   └── SKILL.md
├── verilantern-ic/
│   └── SKILL.md
└── verilantern-debug/
    └── SKILL.md
```

|   |
| - |

Skill

|   |
| - |

职责

|   |
| - |

`verilantern-engineering`

|   |
| - |

通用 Project、Task、计划、证据及验收规范

|   |
| - |

`verilantern-software`

|   |
| - |

软件架构、Python 开发、单元测试、集成测试

|   |
| - |

`verilantern-ic`

|   |
| - |

数字 IC 设计与验证

|   |
| - |

`verilantern-debug`

|   |
| - |

现有数字 IC 仿真故障定位

通用规则只在 `engineering` 中定义一次，领域 Skill 引用它，而不是各自复制一遍。



这也有助于我们之前讨论的 **Token 消耗优化**。每个子 Agent 只需要加载所属 Task 的 Prompt、相关规范以及对应 Skill，不需要阅读整个工程的所有历史记录。

## **六、⚠️ 目前存在一个架构问题**

我额外检查了 [core/storage.py](https://github.com/Elespeed/VeriLantern/blob/codex/v1-engineering/src/verilantern/core/storage.py?utm_source=chatgpt.com)。



发现当前运行时的 Project/Task 和 `docs/` 中的 Project/Task，实际上还是两套不同的协议。

|   |
| - |

特性

|   |
| - |

当前文档管理

|   |
| - |

当前运行时

|   |
| - |

嵌套 Project

|   |
| - |

支持文档层级

|   |
| - |

尚未实现对应的嵌套注册

|   |
| - |

Prompt

|   |
| - |

存储在 `task.yaml` 中

|   |
| - |

独立 `prompt.md`

|   |
| - |

状态

|   |
| - |

文档维护

|   |
| - |

引擎维护

|   |
| - |

Plan

|   |
| - |

Markdown 实施路线

|   |
| - |

结构化执行图

|   |
| - |

Workspace

|   |
| - |

仓库内部文档

|   |
| - |

必须与被管理仓库分离

因此，我建议分两步：



**第一步：规范化（Standardization）。** 先让仓库文档遵循统一的 Task-Driven 工程语义，保留历史进度和证据。



**第二步：自举（Bootstrapping）。** 在软件工程领域包及必要的运行时能力成熟后，让 VeriLantern 真正调度 Agent 来开发自己的后续版本。



不要仅仅改了文件名，就认为已经实现自举。真正的自举是框架能够管理自身任务、执行测试、检查证据和交付代码。



# VeriLantern — Self-Hosting Workflow Refactoring

## 1. Objective

重构 VeriLantern 自身的工程管理与文档组织结构，使 VeriLantern 的开发过程遵循其自身定义的 Task-Driven、Evidence-Guided、Multi-Agent Engineering 工作流。



VeriLantern 不仅是工程自动化框架，也应成为自身工作流的长期实践案例。

## 2. Project Hierarchy

将总项目命名为 VeriLantern Development，保留现有 verilantern 项目 ID。



每个版本作为子 Project 管理，例如 V1、未来的 V2。



保留 V1 现有 P0–P7 Task 及其依赖、状态、历史提交和验收记录。每个 Task 内部可根据需要划分 Discovery、Planning、Implementation、Evaluation、Refinement、Acceptance、Delivery 等执行节点。

## 3. Document Refactoring

统一 Project 和 Task 的文件组织规范：

- prompt.md：保留原始需求。
- project.yaml：项目定义、范围和子项目或任务索引。
- task.yaml：结构化任务目标与约束。
- plan.yaml：结构化计划及依赖。
- state.json：任务状态。
- status.json：项目汇总状态。
- spec/：技术规范与验收标准。
- research/：调查资料。
- artifacts/：中间产物。
- evidence/：真实执行证据。
- report.md：验收结果。
- memory/：经过验证的可复用工程知识。

将现存完整 V1 实施规范保存为历史输入快照。将原始需求、技术设计、执行计划和验收要求按职责组织。



保留原有 A01–A15 验收要求及其映射，不得通过文档迁移降低验收标准。



清理重复文件和历史跳转入口。若外部链接或代码仍依赖旧路径，应保留兼容入口或完成引用迁移。



仅在有实际内容时创建目录。

## 4. Skill Architecture

设计通用工程管理 Skill：verilantern-engineering。



设计软件工程 Skill：verilantern-software。



现有 verilantern-ic 和 verilantern-debug 保持兼容。



通用工程规则集中定义，领域 Skill 通过引用复用。Agent 仅按需加载当前任务所需的规范和资料。

## 5. Runtime Compatibility

审计现有 Workspace、Project、Task、Plan 和 State 协议。



明确仓库文档管理协议与实际运行时协议之间的差异。



不得将不符合运行时 Schema 的文档声明为可直接执行的 Task。



本次优先完成文档规范化与兼容设计，不进行未经论证的大规模核心架构重写。将真正的自举执行所缺少的运行时能力登记为后续独立任务。

## 6. Execution Requirements

本次重构本身必须按照 Project/Task 规范进行管理。



首先建立独立 Task，保存本 Prompt，制定执行计划并记录初始状态。



完成现有目录审计、迁移设计、文件迁移、引用修复、模板更新、Skill 设计、测试及独立审核。



采用最小必要改动。不得伪造历史 Prompt、执行日志、测试证据或任务完成状态。

## 7. Acceptance Criteria

- Project 和 Task 层次清晰且可扩展。
- 原始需求与生成计划明确分离。
- 所有现有 P0–P7 记录得到保留。
- A01–A15 验收标准没有丢失或降低。
- 所有内部 Markdown 链接及结构化路径引用有效。
- 不存在相互冲突的权威状态记录。
- 文档协议与运行时协议的区别得到明确说明。
- 原有 CLI 和相关测试保持兼容。
- 最终生成目录迁移报告、测试证据以及未完成事项。

不要自动合并主分支。交付可独立审查的 Git 变更。
