# 独立审核回执

- 日期 2026-12-08，基线 `0982981`，审阅对象为 `codex/resource-lifecycle` 的实现、回执和生命周期测试。实施和审阅由不同 Agent 执行，独立审阅使用 GPT-6 Luna high。
- 核对检查点是否保留尝试 ID、工作树起点、证据哈希和中断状态，核对跨会话复用条件及 Git 提交意图的恢复。
- 核对集成前验证真实 pytest 和独立审核回执、匹配注册、候选提交和 Git tree，并通过集成目标的快进条件。核对回收预演额外验证长期引用与候选树，以及工作树绑定、锁和文件改动。
- 核对完整归档按原始哈希校验，恢复前检查 Git 对象及精确提交。独立运行 `python -m pytest -q tests/unit/test_resources.py tests/integration/test_software_workflow.py`，设置 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` 和 `PYTHONPATH=src`，7 项通过。审核未发现阻塞交付的问题。
- 采纳恢复目标父目录需已存在的文档建议。首次只读试点发现 Windows 超长路径读取失败。实现扩展 Windows 路径支持后，独立复核了测量的遍历和分配查询，以及原仓库离线时的恢复入口。
- WSL 的 Git 2.34 验证触发了旧版 worktree porcelain 兼容修复。独立复核确认只在 Git 明确拒绝 `-z` 时回退，按 Git 的 C 转义格式解码路径，并由预演和前后清单校验共用。
