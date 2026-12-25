# Agent 反馈

`elantio feedback` 默认在本地生成脱敏草稿。用 `bug` 报告缺陷，用 `feature` 提议功能，用 `ux` 反馈使用体验。填写标题与简短描述，然后核对预览中的内容和目标仓库。

运行环境只列出系统、架构、Python 版本、可识别的 Elantio 版本与提交、反馈 schema 和执行宿主。草稿会过滤常见凭据、邮箱、链接、绝对路径、围栏代码块以及常见的未加围栏的异常堆栈和带时间戳的日志。描述请使用可公开的摘要，人工核对是否还有源代码、原始日志、用户数据或内部标识。

查重是独立的只读步骤。它列出近期开放 Issue 并在本地比较标题和关键词。发现候选时优先引用已有 Issue 或在其下评论。离线或 GitHub CLI 不可用时，结果会提示查重未完成。

提交需要用户明确确认当前预览，并获得受信任的本地 `issue_delivery` 授权或明确的会话投递授权。递归反馈会被拦截。官方目标是 `Elespeed/Elantio`。更名过渡期若新名称无法解析且确认旧仓库仍存在，可使用 `Elespeed/VeriLantern`。成功回执以 GitHub 返回的 Issue 编号及链接为准，保存在 Git 忽略的 `.elantio/local/feedback-history.json`。


先运行预览，然后使用相同的标题、类别和描述，并附上 --submit --confirm --draft-digest <预览中的摘要>。摘要绑定目标仓库、标题和正文。缺少摘要时会返回 preview_digest_required，摘要不匹配时会返回 draft_digest_mismatch。如果提交时的目标仓库与离线预览不同，请使用 --check-duplicates 重新预览并核对目标后再次确认。
