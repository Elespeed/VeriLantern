# 原始需求（GitHub Issue #4 — Task 3: verification-efficiency）

来源：https://github.com/Elespeed/VeriLantern/issues/4
关联 Issue #3（耗时剖析）与 Issue #2（Stage B 候选 `fc707e8859323d76da75860062f2a29f760beae3`）。

## Task 3 — verification-efficiency：减少重复测试、扫描与归档

优先复用 `verification.py`、`scheduler.resolve_task_scope`、capability index、lifecycle 和现有证据回执机制。

1. 廉价检查前置：静态语法/配置、相关 L2、敏感信息扫描（包括可预检的 JUnit/产物形态）、交付回执及能力索引预检，尽可能在昂贵回归前发现问题。修复 #3 已知的合成测试 token 误报与超时配置缺陷（如仍存在）；不要放宽真实密钥扫描。
2. 证据复用：同一可信冻结快照、环境及覆盖范围的测试回执由多个 Task 共享；源码/测试/依赖/配置/环境未受影响时，允许可验证的作用域级继承。受影响部分重新定向测试，未知或无法确认影响范围时保守扩大验证。保留原始回执、版本与溯源；继承证据与当前实际执行证据明确区分，不能将局部重测或历史 L3 伪装为当前提交的完整 L3。
3. 收口简化：尽量合并现有 collect/report/refresh 的重复操作、复用共享检查结果，减少重复哈希及派生状态刷新；结构化事实与报告交给脚本。优先小改动，不新增平行框架，不为性能优化重写整个归档系统。
