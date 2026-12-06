# P6 独立审核与交付

`task review --requirements FILE --trusted-local` 从当前验证矩阵核对版本、工具、输入和产物哈希。评价和回归都需要实际验证活动。独立会话收到冻结需求、范围内 diff、真实工具记录及有限日志摘录。程序只接受带有效证据映射、无重大 finding 和无未覆盖需求的审核批准。输出任务 result.json、reports/final.md、归档报告及 Project Memory 的任务索引。验收事实按验证版本和证据追加。

`task integrate` 在持锁时重验验收输入与证据，使用预期旧 SHA 快进目标分支。目标分支正被检出或目标引用已分叉时返回 conflict，保留现有工作树与审查记录。当前实现将改变基线后的新候选和复验交给显式操作。

定向 WSL 测试 20 项通过，含两项真实新设计仿真、带实际比较数的评价和回归、审核夹具、验收结果与显式 Git 快进。临时分支在检出时被正确拒绝，分离 checkout 后才在临时仓库完成快进。见 `.verilantern/evidence/p6-delivery.xml`。真实独立审核结果见下文。旧环境若无法提供可核查的活动次数，会保守阻塞交付。

## 真实独立审核

公开 counter 回放任务的独立审核首次受工作区路由探测超时阻塞，第二次正常返回 approve，经全部程序门禁得到 completed/ready。仿真版本为提交 `703f234b9586e29caaf417780c8f5e0e6fc0ca76`、tree `812cc2005db2ad9c39d025455d638f6507a74409`，seed 42/43/91 每次记录 260 项有效比较。原始审核、评价、回归和 TaskResult 在 `.verilantern/evidence/p7-bridge/fixed-timebase-replay/workspace/projects/counter/tasks/counter/`。临时验证版本保持 ready。
