"""工作区与任务管理命令。"""
import json
import hashlib
import os
import shlex
import subprocess
import sys
from pathlib import Path

from .core import paths as layout


def _trusted_author(value):
    import argparse

    sep_char = "=" if "=" in value else ":"
    login, sep, author_id = value.partition(sep_char)
    if not login or not sep or not author_id.isascii() or not author_id.isdecimal() or int(author_id) < 1:
        raise argparse.ArgumentTypeError("使用 LOGIN=GITHUB_USER_ID 或 LOGIN:GITHUB_USER_ID 指定可信作者")
    return login, int(author_id)


def _positive_int(value):
    import argparse

    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


def _add_comm_commands(commands):
    sub = commands.add_parser("comm", help="Elvoye V1 通信").add_subparsers(dest="action", required=True)
    for action in ("status", "inbox", "send", "link-task", "lightning-start", "lightning-execute"):
        command = sub.add_parser(action)
        command.add_argument("--repo", type=Path)
        command.add_argument("--format", choices=("json", "text"), default="text")
        command.add_argument("--elvoye-cli", "--elvoye-bin")
        if action != "status":
            command.add_argument("--issue", "--issue-number", dest="issue_number", type=_positive_int)
        if action in {"inbox", "send", "lightning-start", "lightning-execute"}:
            command.add_argument("--actor", required=action != "inbox")
            for name in ("runtime", "role", "session"):
                command.add_argument(f"--{name}")
        if action in {"inbox", "lightning-start", "lightning-execute"}:
            command.add_argument("--issue-json", type=Path)
            command.add_argument("--trusted-author", action="append", type=_trusted_author)
        if action in {"inbox", "lightning-start"}:
            command.add_argument("--limit", type=_positive_int, default=10)
        if action == "lightning-start":
            command.add_argument("--new-session", action="store_true")
            command.add_argument("--continue-previous", action="store_true")
        if action in {"link-task", "lightning-execute"}:
            command.add_argument("--elvoye-task-id", "--elvoye-task", dest="elvoye_task_id")
            command.add_argument("--project-id", "--project")
            command.add_argument("--task-id", "--task")
        if action == "lightning-execute":
            command.add_argument("--requirement", required=True)
        if action == "send":
            body = command.add_mutually_exclusive_group(required=True)
            body.add_argument("--body")
            body.add_argument("--body-file", type=Path)
            for name in ("title", "reply-to", "message-id", "engineering-task", "candidate-commit",
                         "branch", "delivery-receipt"):
                command.add_argument(f"--{name}")
            command.add_argument("--project-id", "--project")
            command.add_argument("--type", dest="msg_type", default="message")
            command.add_argument("--to", nargs="+")
            command.add_argument("--task", "--task-id", dest="task_ids", nargs="+")
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--authorized", action="store_true", default=None)
        if action == "link-task":
            command.add_argument("--list", action="store_true", help="列出已有的 ID 关联")


def add_commands(commands):
    _add_comm_commands(commands)
    inbox = commands.choices["inbox"]
    inbox.add_argument("--protocol", choices=("elvoye", "legacy"))
    inbox.add_argument("--actor", help="Elvoye 路由身份")

    for group, actions in {
        "workspace": ("init", "status", "doctor"),
        "project": ("create", "create-managed", "migrate-target", "status", "sync", "schedule", "budget", "scan",
                    "verify", "audit", "preflight"),
        "handoff": ("issue", "tx", "reassign", "find-or-create", "publish", "retry-publish", "deliver"),
        "policy": ("show", "grant", "revoke"),
        "publish": ("branch", "retry", "scan", "status"),
        "review": ("record", "resolve", "history", "rebuild"),
        "delivery": ("receipt",),
        "capability": ("list", "show", "query", "check", "rebuild", "refresh"),
        "task": ("create", "edit", "plan", "run", "status", "report", "evaluate",
                 "design", "verify", "resume", "start", "sync", "bind", "debug", "cancel", "review", "integrate",
                 "resources", "context", "transition", "recover"),
    }.items():
        sub = commands.add_parser(group).add_subparsers(dest="action", required=True)
        for action in actions:
            if group == "handoff" and action != "tx":
                notice = "已弃用的旧通信兼容入口。建议使用 elantio comm。"
                command = sub.add_parser(action, help=notice, description=notice)
            else:
                command = sub.add_parser(action)
            if group == "workspace":
                command.add_argument("path", type=Path)
                continue
            if group == "handoff":
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                command.add_argument("--github-repo", dest="github_repo", help="GitHub 仓库（owner/repo，默认从 origin 推断）")
                if action == "issue":
                    command.add_argument("issue_number", type=int, help="GitHub Issue 编号")
                    command.add_argument("--workspace", type=Path)
                    command.add_argument("--allowed-author", action="append", default=[],
                                         help="允许信任的 Issue 评论作者（默认仅信任仓库 owner）")
                    command.add_argument("--issue-json", type=Path, help="本地 Issue JSON 快照路径（仅离线/测试）")
                    command.add_argument("--max-chars", type=int, default=8000, help="下一待办任务最小上下文字符预算")
                    command.add_argument("--format", choices=("json", "text"), default="text", help="输出格式")
                    command.add_argument("--ack", action="store_true", help="持久化登记最新评论 ID 已接收（received，不等同 completed）")
                    command.add_argument("--actor", default="agent", help="交接确认操作者标识")
                elif action == "tx":
                    command.add_argument("issue_number", type=int, help="GitHub Issue 编号")
                    command.add_argument("--comment-id", help="目标评论 ID（留空则查询全部事务）")
                    command.add_argument("--to", dest="target_state",
                                         choices=("received", "claimed", "in_progress", "completed", "failed", "blocked"),
                                         help="目标事务状态")
                    command.add_argument("--actor", default="agent", help="操作者标识")
                    command.add_argument("--lease-token", dest="lease_token", help="当前持有的交接租约令牌")
                    command.add_argument("--lease-ttl", type=int, default=1800, help="租约有效期（秒）")
                    command.add_argument("--candidate-commit", help="关联候选提交 SHA")
                    command.add_argument("--delivery-id", help="关联交付 ID")
                    command.add_argument("--message-type", help="关联消息类型")
                    command.add_argument("--message-id", help="关联 v2 消息唯一 ID")
                    command.add_argument("--target-agent", help="关联目标逻辑 Agent 身份")
                    command.add_argument("--project", dest="tx_project", help="关联项目 ID")
                    command.add_argument("--task", dest="tx_task", help="关联任务 ID")
                    command.add_argument("--notes", default="", help="流转备注")
                    command.add_argument("--force-recover", action="store_true", help="强制恢复中断/过期事务")
                    command.add_argument("--simulated", action="store_true", help="隔离离线模拟事务存储")
                elif action == "reassign":
                    command.add_argument("issue_number", type=int, help="GitHub Issue 编号")
                    command.add_argument("--comment-id", required=True, help="原 TASK 的评论 ID 或 issue_body")
                    command.add_argument("--message-id", required=True, help="原 TASK 的 v2 消息 ID")
                    command.add_argument("--project", required=True, help="原 TASK 的项目 ID")
                    command.add_argument("--task", help="原 TASK 的任务 ID（原消息未指定时省略）")
                    command.add_argument("--from-agent", required=True, help="当前责任人的逻辑 ID")
                    command.add_argument("--to-agent", required=True, help="新责任人的逻辑 ID")
                    command.add_argument("--event-id", required=True, help="当前 Issue 内唯一的转交事件 ID")
                    command.add_argument("--reason", required=True, help="经用户确认的转交原因")
                    command.add_argument("--confirmed", action="store_true", help="当前会话已获用户明确转交授权")
                    command.add_argument("--previous-stopped", action="store_true", help="已协调并确认旧执行者停止工作")
                    command.add_argument("--allowed-author", action="append", default=[], help="受信任的评论作者")
                    command.add_argument("--issue-json", type=Path, help="隔离的离线 Issue 快照，仅用于测试")
                elif action == "find-or-create":
                    command.add_argument("project", help="托管项目 ID")
                    command.add_argument("--task", dest="handoff_task", help="可选任务 ID")
                    command.add_argument("--body-file", type=Path, help="新建 Issue 正文文件")
                    command.add_argument("--parent-issue", type=int, help="关联前置 Issue 编号")
                    command.add_argument("--authorized", action="store_true", help="当前会话显式授权 Issue 写入")
                    command.add_argument("--dry-run", action="store_true", help="仅预检不创建")
                elif action == "publish":
                    command.add_argument("issue_number", type=int, help="GitHub Issue 编号")
                    command.add_argument("--body-file", type=Path, required=True, help="评论正文文件路径")
                    command.add_argument("--project", dest="handoff_project", help="关联项目 ID")
                    command.add_argument("--message-type", default="DELIVERY",
                                         choices=("TASK", "DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION"))
                    command.add_argument("--delivery-id", help="交付 ID")
                    command.add_argument("--candidate-commit", help="关联候选提交 SHA")
                    command.add_argument("--idempotency-key", help="幂等键")
                    command.add_argument("--authorized", action="store_true", help="当前会话显式授权 Issue 评论发布")
                    command.add_argument("--dry-run", action="store_true", help="仅预检不发布")
                    command.add_argument("--actor", default="agent", help="操作者标识")
                elif action == "retry-publish":
                    command.add_argument("issue_number", type=int, help="GitHub Issue 编号")
                    command.add_argument("--idempotency-key", help="指定待重试的幂等键")
                    command.add_argument("--authorized", action="store_true", help="当前会话显式授权 Issue 重试发布")
                    command.add_argument("--actor", default="agent", help="操作者标识")
                elif action == "deliver":
                    command.add_argument("project", help="托管项目 ID")
                    command.add_argument("--issue-number", type=int, help="目标 Issue 编号（留空则按固定标题查找或创建）")
                    command.add_argument("--task", dest="handoff_task", help="可选任务 ID")
                    command.add_argument("--branch", help="待发布候选分支")
                    command.add_argument("--remote", help="远端名称")
                    command.add_argument("--analysis-file", type=Path, help="可选人工/Agent 语义分析文件")
                    command.add_argument("--reply-to", help="回复目标评论 ID")
                    command.add_argument("--skip-push", action="store_true", help="跳过分支推送仅发布交付评论")
                    command.add_argument("--authorized-push", action="store_true", help="显式授权分支推送")
                    command.add_argument("--authorized-issue", action="store_true", help="显式授权 Issue 创建/评论")
                    command.add_argument("--dry-run", action="store_true", help="仅预检不推送与不发布")
                    command.add_argument("--actor", default="agent", help="操作者标识")
                    command.add_argument("--schema-version", type=int, choices=(1, 2), default=1, help="交付协议版本（1 或 2）")
                    command.add_argument("--sender", help="v2 协议发送方逻辑身份")
                    command.add_argument("--recipient", help="v2 协议接收方逻辑身份")
                    command.add_argument("--role", help="v2 协议发送方角色")
                    command.add_argument("--message-id", help="v2 协议唯一消息 ID")
                    command.add_argument("--reassignment-id", help="回复原 TASK 时关联的本地转交事件 ID")
                    command.add_argument("--reply-required", dest="reply_required", choices=("true", "false"),
                                         help="v2 协议是否要求回复（true/false）")
                continue
            if group == "policy":
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                command.add_argument("--format", choices=("json", "text"), default="json", help="输出格式")
                if action == "grant":
                    command.add_argument("--allow", dest="allow_actions", action="append", default=[],
                                         help="授予受信任动作（execution/branch_publication/issue_delivery/main_integration/branch_delete）")
                    command.add_argument("--deny", dest="deny_actions", action="append", default=[],
                                         help="显式拒绝动作")
                    command.add_argument("--protected-branch", dest="protected_branches", action="append", default=[],
                                         help="追加受保护分支名称")
                    command.add_argument("--actor", required=True, help="授权操作者标识")
                    command.add_argument("--reason", default="", help="授权说明")
                elif action == "revoke":
                    command.add_argument("--action-name", dest="revoke_actions", action="append", default=[],
                                         help="撤销的动作名称（留空表示全部撤销）")
                    command.add_argument("--actor", required=True, help="撤销操作者标识")
                    command.add_argument("--reason", default="", help="撤销说明")
                continue
            if group == "publish":
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                command.add_argument("--project", dest="publish_project", help="关联项目 ID")
                command.add_argument("--task", dest="publish_task", help="关联任务 ID")
                command.add_argument("--format", choices=("json", "text"), default="json", help="输出格式")
                if action == "branch":
                    command.add_argument("--branch", help="待发布的候选分支（默认当前分支）")
                    command.add_argument("--remote", help="远端名称（默认受信任 origin）")
                    command.add_argument("--expected-commit", help="预期候选提交完整 SHA")
                    command.add_argument("--frozen-source-commit", help="冻结源码提交完整 SHA")
                    command.add_argument("--authorized", action="store_true", help="当前会话显式授权发布分支")
                    command.add_argument("--dry-run", action="store_true", help="仅预检不执行推送")
                    command.add_argument("--write-evidence", action="store_true", help="推送核验后持久化仓库证据回执")
                    command.add_argument("--idempotency-key", help="幂等键")
                    command.add_argument("--actor", default="cli", help="操作者标识")
                elif action == "retry":
                    command.add_argument("--authorized", action="store_true", help="当前会话显式授权重试发布")
                    command.add_argument("--actor", default="cli", help="操作者标识")
                elif action == "scan":
                    command.add_argument("--branch", help="待扫描分支")
                    command.add_argument("--base-sha", help="扫描基准提交")
                continue
            if group == "review":
                command.add_argument("project")
                command.add_argument("task")
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                if action == "record":
                    command.add_argument("--reviewer", required=True, help="审核者标识")
                    command.add_argument("--verdict", required=True,
                                         choices=("pass", "fail", "change_requested", "approve_with_limitations"),
                                         help="审核结论")
                    command.add_argument("--evidence-ref", action="append", default=[], help="绑定的证据相对路径（可重复）")
                    command.add_argument("--limitation", action="append", default=[], help="明确保留的限制说明（可重复）")
                    command.add_argument("--findings-json", type=Path, help="包含 findings 列表的 JSON 文件")
                    command.add_argument("--summary", default="", help="审核摘要")
                    command.add_argument("--review-round", type=int, help="审核轮次号")
                    command.add_argument("--event-id", help="唯一事件 ID")
                    command.add_argument("--allow-dirty-source", action="store_true", help="允许脏源码（仅非通过审核）")
                elif action == "resolve":
                    command.add_argument("--finding-id", required=True, help="待关闭缺陷 ID")
                    command.add_argument("--status", default="resolved", choices=("resolved", "waived", "wontfix"))
                    command.add_argument("--resolved-in-commit", help="修复提交完整 SHA")
                    command.add_argument("--evidence-ref", action="append", default=[], help="验证证据路径（可重复）")
                    command.add_argument("--verified-by", required=True, help="核验者标识")
                    command.add_argument("--notes", default="", help="处理说明")
                    command.add_argument("--event-id", help="唯一事件 ID")
                elif action == "rebuild":
                    command.add_argument("--check", action="store_true", help="仅检查不覆盖写入")
                continue
            if group == "delivery":
                command.add_argument("project")
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                command.add_argument("--task", dest="delivery_task", help="限定单个任务")
                command.add_argument("--workspace", type=Path)
                command.add_argument("--delivery-id", help="交付标识")
                command.add_argument("--message-type", default="DELIVERY",
                                     choices=("DELIVERY", "REVIEW", "CHANGE_REQUEST", "QUESTION", "DECISION"))
                command.add_argument("--reply-to", help="回复目标评论 ID")
                command.add_argument("--frozen-source-commit", help="冻结源码完整 SHA")
                command.add_argument("--analysis-file", type=Path, help="可选人工/Agent 语义分析文件（UTF-8 Markdown/JSON）")
                command.add_argument("--write", action="store_true", help="写入 evidence/delivery-receipt.json 与 .md")
                command.add_argument("--format", choices=("json", "markdown"), default="markdown", help="输出格式")
                command.add_argument("--schema-version", type=int, choices=(1, 2), default=1, help="交付协议版本（1 或 2）")
                command.add_argument("--sender", help="v2 协议发送方逻辑身份")
                command.add_argument("--recipient", help="v2 协议接收方逻辑身份")
                command.add_argument("--role", help="v2 协议发送方角色")
                command.add_argument("--message-id", help="v2 协议唯一消息 ID")
                command.add_argument("--reassignment-id", help="回复原 TASK 时关联的本地转交事件 ID")
                command.add_argument("--reply-required", dest="reply_required", choices=("true", "false"),
                                     help="v2 协议是否要求回复（true/false）")
                continue
            if group == "capability":
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                command.add_argument("--workspace", type=Path)
                command.add_argument("--format", choices=("json", "text"), default="text", help="输出格式")
                if action == "show":
                    command.add_argument("capability_id", help="能力 ID")
                elif action in ("list", "query"):
                    command.add_argument("--domain", help="按领域过滤")
                    command.add_argument("--task", dest="task_ref", help="按 project/task 过滤")
                    command.add_argument("--readiness", help="按就绪度过滤")
                    command.add_argument("--search", help="关键词搜索")
                    command.add_argument("--live", action="store_true", help="忽略派生索引实时计算")
                elif action == "refresh":
                    command.add_argument("--task", dest="affected_tasks", action="append", default=[],
                                         help="增量刷新的 project/task（可重复）")
                continue
            command.add_argument("project")
            command.add_argument("--workspace", type=Path, required=action == "migrate-target")
            if group == "task" and action in ("start", "sync", "resume", "review", "integrate", "create", "edit",
                                              "status", "report", "context", "transition", "recover"):
                command.add_argument("--repo", type=Path, help="托管文档所在仓库")
            if group == "task" and action == "bind":
                command.add_argument("--repo", type=Path, required=True)
                command.add_argument("--runtime-project", required=True)
                command.add_argument("--runtime-task", required=True)
            if group == "project":
                if action == "create":
                    command.add_argument("--repo", required=True, type=Path)
                    command.add_argument("--domain", required=True)
                    command.add_argument("--scope", action="append", required=True)
                    command.add_argument("--base-ref")
                    command.add_argument("--target-ref")
                elif action == "migrate-target":
                    command.add_argument("--target-ref", required=True)
                elif action == "create-managed":
                    command.add_argument("--repo", required=True, type=Path)
                    command.add_argument("--title")
                    command.add_argument("--parent", dest="parent_id", help="所属父托管项目 ID")
                    command.add_argument("--scope", help="托管项目范围描述")
                elif action in ("status", "sync"):
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--write", action="store_true", help="刷新派生项目 status.json")
                    command.add_argument("--rebuild", action="store_true", help="从子级权威记录全量重建派生状态")
                    command.add_argument("--update-readme", action="store_true", help="同步更新 README 自动状态区域")
                    command.add_argument("--create-readme-section", action="store_true", help="若 README 无标记则追加自动状态区域")
                elif action == "schedule":
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--default-require", choices=("execution", "acceptance", "integration"),
                                         default="acceptance", help="默认前置依赖满足级别")
                    command.add_argument("--max-parallel", type=int, help="并行候选上限")
                    command.add_argument("--authorized", action="store_true", help="已获得本批次执行授权")
                elif action == "budget":
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--task", dest="budget_task", help="按指定任务查询预算状态")
                elif action == "verify":
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--tier", choices=("l0", "l1", "l2", "l3", "L0_static", "L1_smoke", "L2_targeted", "L3_full"),
                                         required=True, help="分层回归级别：l0（静态预检）/l1（冒烟）/l2（针对性）/l3（全量）")
                    command.add_argument("--task", dest="verify_task", help="关联任务 ID（L2 必填或用于归档回执）")
                    command.add_argument("--target", action="append", default=[], help="额外 pytest 目标路径")
                    command.add_argument("--timeout", type=float, default=None,
                                         help="执行超时时间（秒，默认按分层 L1=180s/L2=600s/L3=1800s 自动设置）")
                    command.add_argument("--require-clean-source", action="store_true",
                                         help="要求执行前后工作树源码干净且绑定不可变提交")
                    command.add_argument("--log-out", type=Path, help="日志输出路径（仓库相对或仓内路径）")
                    command.add_argument("--junit-out", type=Path, help="JUnit XML 输出路径")
                    command.add_argument("--receipt-out", type=Path, help="受控运行回执输出路径")
                    command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                elif action == "audit":
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--target-commit", help="待核验的候选/交付提交 SHA")
                    command.add_argument("--mode", choices=("fast", "balanced", "strict"), default=None,
                                         help="验证强度模式：fast/balanced/strict（省略时遵循仓库 policy 默认模式）")
                    command.add_argument("--require-full-regression", action="store_true",
                                         help="显式要求完整 L3 回归门禁（用于独立回归专项或发布前全量核验）")
                elif action == "preflight":
                    command.add_argument("--repo", type=Path, help="托管文档所在仓库")
                    command.add_argument("--branch", help="待扫描分支（默认当前分支）")
                    command.add_argument("--base-sha", dest="base_sha", help="待扫描基准提交 SHA")
                    command.add_argument("--check-delivery-receipt", action="store_true",
                                         help="同时执行交付回执预检")
                continue
            command.add_argument("task")
            if action == "resources":
                resource = command.add_subparsers(dest="resource_action", required=True)
                resource.add_parser("preview")
                register = resource.add_parser("register")
                register.add_argument("path", type=Path)
                register.add_argument("kind")
                register.add_argument("--depends-on", action="append", default=[])
                archive = resource.add_parser("archive-failed")
                archive.add_argument("--full", action="store_true")
                restore = resource.add_parser("restore-failed")
                restore.add_argument("destination", type=Path)
                restore.add_argument("--revision", type=int)
            if action in ("create", "edit"):
                command.add_argument("--prompt-file", help="Read UTF-8 prompt from file or - for stdin")
            if action == "create":
                command.add_argument("--title", help="托管任务标题")
                command.add_argument("--depends-on", action="append", default=[], help="前置依赖任务 ID")
                command.add_argument("--objective", action="append", default=[], help="任务目标（可重复）")
                command.add_argument("--exit-criterion", action="append", default=[], help="退出条件（可重复）")
            if action in ("plan", "run"):
                command.add_argument("--backend", choices=("fake", "codex"), required=True)
            if action == "start":
                command.add_argument("--fresh", action="store_true", help="从当前集成目标启动新的 Python 验收")
                command.add_argument("--trusted-local", action="store_true")
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
                command.add_argument("--context-max-chars", type=int, default=16000,
                                     help="托管任务启动前安全上下文最小字符预算上限")
            if action == "resume":
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--context-max-chars", type=int, default=16000,
                                     help="托管任务恢复前安全上下文最小字符预算上限")
            if action == "run":
                command.add_argument("--from", dest="from_stage")
                command.add_argument("--trusted-local", action="store_true")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
            if action == "plan":
                command.add_argument("--replan", action="store_true")
                command.add_argument("--trusted-local", action="store_true",
                                     help="Authorize local Codex processing without verified read isolation")
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
            if action == "context":
                command.add_argument("--node", dest="node_id", help="指定执行节点 ID")
                command.add_argument("--role", help="指定 Agent 角色")
                command.add_argument("--max-chars", type=int, default=16000, help="上下文字符预算上限")
                command.add_argument("--format", choices=("json", "text"), default="json", help="输出格式")
                command.add_argument("--no-cache", action="store_true", help="跳过上下文缓存强制重建")
                command.add_argument("--authorized-write", action="store_true", help="标记当前具备授权写权限")
            if action == "transition":
                command.add_argument("--to", dest="target_status", required=True, help="目标任务状态")
                command.add_argument("--reason", help="阻塞或失败原因")
                command.add_argument("--actor", default="cli", help="操作者标识")
                command.add_argument("--lease-token", dest="lease_token", help="当前持有的租约 fencing 令牌")
                command.add_argument("--idempotency-key", dest="idempotency_key", help="幂等流转键")
                command.add_argument("--authorized", action="store_true", help="显式授予执行授权（进入 running 时必填）")
                command.add_argument("--no-refresh", action="store_true", help="跳过自动刷新祖先项目索引")
            if action == "recover":
                command.add_argument("--max-retries", type=int, default=3, help="最大失败重试次数")
                command.add_argument("--actor", default="cli", help="操作者标识")
                command.add_argument("--authorized", action="store_true", help="显式授予恢复执行授权")
                command.add_argument("--reconcile-only", action="store_true", help="仅对账操作日志并补齐祖先派生刷新，不改变权威任务状态")
                command.add_argument("--idempotency-key", dest="idempotency_key", help="幂等恢复键")
            if action == "status":
                command.add_argument("--json", action="store_true")
            if action in ("status", "report"):
                command.add_argument("--revision", type=int, help="查询指定的 Python 验收归档")
            if action == "integrate":
                command.add_argument("--expected-target", help="预期的 Python 集成目标提交")
                command.add_argument("--record-existing", action="store_true", help="仅补登记目标中已有的 Python 验收提交")
            if action == "design":
                command.add_argument("--contract", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action in ("verify", "resume"):
                if action == "verify":
                    command.add_argument("--matrix", required=True, type=Path)
                command.add_argument("--from", dest="from_stage")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "debug":
                command.add_argument("--repair-spec", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "review":
                command.add_argument("--requirements", required=True, type=Path)
                command.add_argument("--codex", default="codex")
                command.add_argument("--agent-timeout", type=int, default=120)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[])
                command.add_argument("--trusted-local", action="store_true", required=True)
            if action == "evaluate":
                command.add_argument("--config", required=True, help="Repository-relative TOML file")
                command.add_argument("--target", required=True)
                command.add_argument("--verilator", default=os.environ.get("VERILATOR") or "verilator")
                command.add_argument("--external-read", type=Path, action="append", default=[],
                                     help="Authorize a local external dependency directory")
                command.add_argument("--trusted-local", action="store_true", required=True,
                                     help="Authorize running trusted local HDL and simulator")


def _prompt(filename):
    if filename == "-":
        return sys.stdin.read()
    return Path(filename).read_text(encoding="utf-8-sig") if filename else None


def _edit(task, filename):
    from .core.storage import safe_path, task_lock, write_text

    path = safe_path(task, "prompt.md")
    with task_lock(task):
        text = _prompt(filename)
        if text is None:
            editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
            argv = shlex.split(editor) if editor else ["notepad" if os.name == "nt" else "vi"]
            if not argv or subprocess.run([*argv, str(path)]).returncode:
                raise ValueError("Editor did not finish successfully")
        else:
            if not text.strip():
                raise ValueError("Prompt is empty")
            write_text(path, text)
    return {"prompt": str(path)}


def _doctor_sections(result, issues, *, runtime_available):
    healthy = result["healthy"]
    grant = ((result.get("policy") or {}).get("effective_grants") or {}).get("execution") is True
    blockers = []
    if not grant:
        blockers.append("execution_not_authorized")
    if not runtime_available:
        blockers.append("runtime_workspace_not_found")
    for key in ("integrity_issues", "stale_derived_projects", "oplog_inconsistencies"):
        if result.get(key):
            blockers.append(key)
    if not healthy and "integrity_issues" not in blockers:
        blockers.append("installation_unhealthy")
    if result.get("managed_tasks") and result["unbound_tasks"] == result["managed_tasks"]:
        blockers.append("unbound_tasks")
    result["installation_health"] = {
        "healthy": healthy,
        "status": "unhealthy" if not healthy else "degraded" if issues else "healthy",
        "issues": issues,
    }
    result["execution_readiness"] = {
        "ready": not blockers,
        "status": "blocked" if blockers else "ready",
        "effective_execution_grant": grant,
        "blocking_reasons": blockers,
    }
    if not blockers:
        result["summary"] = "Task execution is ready."
    elif healthy:
        result["summary"] = "Installation is healthy. Installation health does not grant task execution permission."
    else:
        result["summary"] = "Installation is unhealthy and task execution is blocked."


def _doctor(path):
    from .core import storage
    root = Path(path).expanduser().resolve()
    manifest = storage.read_doc(storage.safe_path(root, "workspace.yaml"))
    required = ("config", "projects", "worktrees", "locks", "knowledge")
    missing = [name for name in required if not storage.safe_path(root, name).is_dir()]
    result = {"workspace": str(root), "status": "ready" if not missing else "blocked",
              "missing_directories": missing, "schema_version": manifest.get("schema_version"),
              "healthy": not missing}
    _doctor_sections(result, [f"missing_directory:{name}" for name in missing],
                     runtime_available=not missing)
    return result


def _managed_repo_from(path, project_id=None, task_id=None):
    from .core.storage import managed_manifest, managed_root, safe_path
    resolved = Path(path).resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / layout.read_relative(parent, ".elantio/managed.yaml")).is_file():
            root = managed_root(parent)
            if project_id is None or task_id is None:
                return parent
            candidates = [
                root / "projects" / project_id / "tasks" / task_id,
                root / "projects" / "verilantern" / "projects" / project_id / "tasks" / task_id,
            ]
            try:
                rel = managed_manifest(parent).get("projects", {}).get(project_id)
                if rel:
                    candidates.insert(0, safe_path(root, rel).parent / "tasks" / task_id)
            except ValueError:
                pass
            if any(candidate.is_dir() for candidate in candidates):
                return parent
    return None


def _discover_status(repo_path, workspace_path=None, *, write=False, rebuild=False, update_readme=False):
    from .core import storage
    from .core.state_aggregator import aggregate_repository
    repo = Path(repo_path).expanduser().resolve()
    if (repo / "workspace.yaml").is_file():
        return _discover_runtime_status(repo)
    repo = _managed_repo_from(repo) or repo
    if write or rebuild or update_readme:
        layout.require_writable(repo)
    managed_manifest = repo / layout.read_relative(repo, ".elantio/managed.yaml")
    if not managed_manifest.is_file():
        runtime_path = Path(workspace_path).expanduser() if workspace_path else repo
        runtime_root = storage.resolve_workspace(runtime_path)
        return _discover_runtime_status(runtime_root)
    managed = storage.managed_root(repo)
    manifest = storage.managed_manifest(repo)
    # 一次聚合生成结构化诊断，并安全构建兼容的扁平 projects/tasks 视图（损坏文件不致提前崩溃）。
    aggregation = aggregate_repository(
        repo, workspace=workspace_path, write=write, rebuild=rebuild, update_readme=update_readme,
    )
    projects = []
    tasks = []
    for project_id, rel in manifest.get("projects", {}).items():
        try:
            project_file = storage.safe_path(managed, rel)
            project = storage.read_doc(project_file)
            title = project.get("title")
        except ValueError:
            projects.append({"id": project_id, "title": None, "path": rel, "status": "corrupted"})
            continue
        projects.append({"id": project_id, "title": title, "path": rel})
        try:
            task_parent = storage.safe_path(project_file.parent, "tasks")
        except ValueError:
            continue
        if task_parent.is_dir():
            for task_dir in sorted(p for p in task_parent.iterdir() if p.is_dir() and not p.name.startswith(".vl-")):
                try:
                    checked_dir = storage.safe_path(task_parent, task_dir.name)
                    state_doc = storage.safe_path(checked_dir, "state.json")
                except ValueError:
                    tasks.append({"project": project_id, "task": task_dir.name, "status": "corrupted", "binding": "unbound"})
                    continue
                if not state_doc.is_file():
                    continue
                try:
                    raw_status = storage.read_doc(state_doc).get("status", "unknown")
                    status = raw_status if isinstance(raw_status, str) else "corrupted"
                except ValueError:
                    status = "corrupted"
                binding = None
                try:
                    binding_file = storage.safe_path(checked_dir, "binding.json")
                    if binding_file.is_file():
                        binding = storage.read_doc(binding_file)
                except ValueError:
                    binding = None
                tasks.append({"project": project_id, "task": task_dir.name, "status": status,
                              "binding": "bound" if binding else (
                                  "unbound_history" if status in {"completed", "pending_acceptance"} else "unbound")})
    runtime = None
    if workspace_path:
        path = Path(workspace_path).expanduser()
        if path.exists():
            runtime = _discover_runtime_status(path)
    cap_summary = None
    try:
        from .core import capability_registry
        cap_def = repo / layout.read_relative(repo, capability_registry.CAPABILITIES_DEF_REL)
        cap_idx = repo / layout.read_relative(repo, capability_registry.CAPABILITIES_INDEX_REL)
        if cap_def.is_file() or cap_idx.is_file():
            if write or rebuild:
                cap_res = capability_registry.rebuild_capability_index(repo, workspace=workspace_path, write=True)
                cap_summary = {
                    "written": cap_res.get("written", False),
                    "capability_count": len(cap_res.get("capabilities", [])),
                    "issues": cap_res.get("issues", []),
                }
            else:
                cap_summary = capability_registry.check_capability_registry(repo, workspace=workspace_path)
    except (OSError, ValueError):
        cap_summary = None
    return {"repository": str(repo), "managed": str(managed), "projects": projects,
            "tasks": tasks, "runtime_workspace": runtime, "aggregation": aggregation,
            "migration_notice": layout.migration_notice(repo),
            "capability_registry": cap_summary}


def _discover_runtime_status(runtime_root):
    from .core import storage
    from .core.task_status import runtime_task_status
    runtime_root = storage.resolve_workspace(runtime_root)
    projects, tasks = [], []
    projects_dir = storage.safe_path(runtime_root, "projects")
    if projects_dir.is_dir():
        for project_entry in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            project_dir = storage.safe_path(projects_dir, project_entry.name)
            if not project_dir.is_dir():
                continue
            projects.append({"id": project_dir.name})
            task_root = storage.safe_path(project_dir, "tasks")
            if task_root.is_dir():
                for task_entry in sorted(task_root.iterdir(), key=lambda p: p.name):
                    task_dir = storage.safe_path(task_root, task_entry.name)
                    if not task_dir.is_dir():
                        continue
                    state = runtime_task_status(task_dir)
                    tasks.append({"project": project_dir.name, "task": task_dir.name, **state})
    return {"workspace": str(runtime_root), "projects": projects, "tasks": tasks, "managed": None}


def _refresh_changed_prompt_plan(task, workspace, project, args):
    from .core.storage import safe_path, read_doc
    latest = read_doc(safe_path(task, "planning/latest.json"))
    current = hashlib.sha256(safe_path(task, "prompt.md").read_bytes()).hexdigest()
    scope = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()
    prompt_changed = latest.get("prompt_sha256") != current
    scope_changed = latest.get("scope_sha256") != scope
    retry_rejected_replan = latest.get("status") == "blocked" and bool(latest.get("previous_approved"))
    if (prompt_changed or scope_changed) and (latest.get("status") == "planned" or retry_rejected_replan):
        if not args.trusted_local:
            raise ValueError("提示词已改变；重规划前需要 --trusted-local")
        from .domains.digital_ic.planning import plan_existing
        return plan_existing(task, workspace, project, trusted_local=True,
                             executable=args.codex, replan=True,
                             timeout=args.agent_timeout)
    return None


def _print_comm_result(report, output_format):
    if output_format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        import yaml

        print(yaml.safe_dump(report, allow_unicode=True, sort_keys=False), end="")
    if report.get("status") in {"query_failed", "issue_query_failed", "issue_query_incomplete", "send_failed"}:
        return 4
    return 3 if report.get("status") == "blocked" else 0


def _dispatch_comm(args):
    from .core import elvoye_bridge as bridge

    repo = (args.repo or _managed_repo_from(Path.cwd()) or Path.cwd()).expanduser().resolve()
    options = vars(args).copy()
    for key in ("repo", "format", "command", "action", "config", "verilator", "wsl_distro"):
        options.pop(key, None)
    if "trusted_author" in options:
        authors = options.pop("trusted_author")
        options["trusted_authors"] = dict(authors) if authors else None
    try:
        if args.action == "status":
            report = {
                **bridge.detect_elvoye_backend(args.elvoye_cli),
                "deprecated_legacy_comm_entrypoints": bridge.DEPRECATED_LEGACY_COMM_ENTRYPOINTS,
                "retained_engineering_entrypoints": bridge.RETAINED_ENGINEERING_ENTRYPOINTS,
            }
        elif args.action == "link-task":
            if options.pop("list"):
                report = bridge.list_elvoye_task_links(repo)
            elif not all(options[key] for key in ("elvoye_task_id", "project_id", "task_id")):
                raise bridge.BridgeError("link-task requires --elvoye-task-id, --project-id and --task-id")
            else:
                report = bridge.link_elvoye_task(repo, **options)
        else:
            if args.action == "send":
                body_file = options.pop("body_file")
                if body_file is not None:
                    options["body"] = body_file.read_text(encoding="utf-8")
            handler = {
                "inbox": bridge.query_elvoye_inbox, "send": bridge.send_elvoye_message,
                "lightning-start": bridge.lightning_start, "lightning-execute": bridge.lightning_execute,
            }[args.action]
            report = handler(repo, **options)
    except Exception as exc:
        report = {"status": "blocked", "reason": "comm_context_unavailable", "error": str(exc)}
    return _print_comm_result(report, args.format)


def dispatch(args):
    from .core import storage

    code = 0
    if args.command == "comm":
        return _dispatch_comm(args)
    if args.command == "inbox":
        if args.protocol == "elvoye" or (args.protocol is None and args.actor and not args.agent):
            from .core.elvoye_bridge import query_elvoye_inbox

            repo = args.repo or _managed_repo_from(Path.cwd()) or Path.cwd()
            report = query_elvoye_inbox(repo, actor=args.actor, issue_number=args.issue, issue_json=args.issue_json)
            return _print_comm_result(report, args.format)
        inbox_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if inbox_repo is None:
            raise ValueError("inbox 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import agent_comm
        report = agent_comm.query_agent_inbox(
            inbox_repo,
            args.issue,
            agent=args.agent,
            github_repo=args.github_repo,
            allowed_authors=args.allowed_author or None,
            issue_json=args.issue_json,
            workspace=args.workspace or layout.environment("ELANTIO_WORKSPACE", legacy_read=True),
            max_context_chars=args.max_chars,
        )
        report.update(legacy_comm_deprecated=True, recommended_entrypoint="elantio comm inbox")
        if args.format == "text":
            print(agent_comm.render_inbox_text(report, include_history=args.include_history), end="")
            print("旧通信兼容入口。建议使用 elantio comm inbox。")
        else:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report.get("status") != "blocked" else 3
    if args.command == "handoff":
        handoff_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if handoff_repo is None:
            raise ValueError("handoff 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import handoff as vl_handoff
        if args.action == "issue":
            report = vl_handoff.recover_from_issue(
                handoff_repo,
                args.issue_number,
                github_repo=args.github_repo,
                allowed_authors=args.allowed_author or None,
                issue_json=args.issue_json,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                max_context_chars=args.max_chars,
                ack=args.ack,
                actor=args.actor,
            )
            if args.format == "text":
                print(vl_handoff.render_handoff_text(report), end="")
            else:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if report.get("status") != "blocked" else 3
        if args.action == "tx":
            if args.target_state:
                if not args.comment_id:
                    raise ValueError("handoff tx --to 需要指定 --comment-id")
                cid = int(args.comment_id) if args.comment_id.isdigit() else args.comment_id
                res = vl_handoff.transition_handoff_transaction(
                    handoff_repo, args.issue_number, cid, args.target_state,
                    github_repo=args.github_repo,
                    simulated=args.simulated,
                    actor=args.actor,
                    lease_token=args.lease_token,
                    lease_ttl_seconds=args.lease_ttl,
                    candidate_commit=args.candidate_commit,
                    delivery_id=args.delivery_id,
                    message_type=args.message_type,
                    message_id=args.message_id,
                    target_agent=args.target_agent,
                    project_id=args.tx_project,
                    task_id=args.tx_task,
                    notes=args.notes,
                    force_recover=args.force_recover,
                )
            else:
                res = vl_handoff.get_handoff_transactions(
                    handoff_repo, args.issue_number,
                    github_repo=args.github_repo,
                    simulated=args.simulated,
                )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.action == "reassign":
            from .core.agent_comm import confirm_task_reassignment

            cid = int(args.comment_id) if args.comment_id.isdigit() else args.comment_id
            result = confirm_task_reassignment(
                handoff_repo, args.issue_number, comment_id=cid, message_id=args.message_id,
                project_id=args.project, task_id=args.task, from_agent=args.from_agent,
                to_agent=args.to_agent, event_id=args.event_id, reason=args.reason,
                confirmed=args.confirmed, previous_stopped=args.previous_stopped,
                github_repo=args.github_repo, allowed_authors=args.allowed_author or None,
                issue_json=args.issue_json,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 3 if result.get("status") == "blocked" else 0
        if args.action == "find-or-create":
            body_text = args.body_file.read_text(encoding="utf-8") if args.body_file else None
            res = vl_handoff.find_or_create_delivery_issue(
                handoff_repo, args.project,
                task_id=args.handoff_task,
                github_repo=args.github_repo,
                body=body_text,
                parent_issue=args.parent_issue,
                authorized=True if args.authorized else None,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("status") not in ("blocked", "failed") else 3
        if args.action == "publish":
            body_text = args.body_file.read_text(encoding="utf-8")
            res = vl_handoff.publish_issue_comment(
                handoff_repo, args.issue_number, body_text,
                project_id=args.handoff_project,
                message_type=args.message_type,
                delivery_id=args.delivery_id,
                candidate_commit=args.candidate_commit,
                github_repo=args.github_repo,
                authorized=True if args.authorized else None,
                idempotency_key=args.idempotency_key,
                dry_run=args.dry_run,
                actor=args.actor,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("status") in ("published", "already_published", "dry_run", "dry_run_ok") else 3
        if args.action == "retry-publish":
            res = vl_handoff.retry_issue_publish(
                handoff_repo, args.issue_number,
                github_repo=args.github_repo,
                idempotency_key=args.idempotency_key,
                authorized=True if args.authorized else None,
                actor=args.actor,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("status") in ("published", "already_published") else 3
        semantic = None
        if args.analysis_file:
            raw_txt = args.analysis_file.read_text(encoding="utf-8")
            semantic = (
                storage.read_doc(args.analysis_file)
                if args.analysis_file.suffix.lower() in (".json", ".yaml", ".yml")
                else raw_txt
            )
        reply_val = int(args.reply_to) if (isinstance(args.reply_to, str) and args.reply_to.isdigit()) else args.reply_to
        reply_req_val = None if args.reply_required is None else (args.reply_required == "true")
        res = vl_handoff.deliver_project_to_issue(
            handoff_repo, args.project,
            issue_number=args.issue_number,
            task_id=args.handoff_task,
            branch=args.branch,
            remote=args.remote,
            semantic_notes=semantic,
            reply_to=reply_val,
            publish_branch=not args.skip_push,
            authorized_push=True if args.authorized_push else None,
            authorized_issue=True if args.authorized_issue else None,
            dry_run=args.dry_run,
            actor=args.actor,
            schema_version=args.schema_version,
            sender=args.sender,
            recipient=args.recipient,
            role=args.role,
            message_id=args.message_id,
            reply_required=reply_req_val,
            reassignment_id=args.reassignment_id,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("status") in ("delivered", "published", "already_published", "dry_run", "dry_run_ok") else 3
    if args.command == "policy":
        policy_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if policy_repo is None:
            raise ValueError("policy 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import policy as vl_policy
        if args.action == "show":
            res = vl_policy.resolve_effective_policy(policy_repo)
        elif args.action == "grant":
            grants = {a: True for a in args.allow_actions}
            for a in args.deny_actions:
                grants[a] = False
            if not grants and not args.protected_branches:
                raise ValueError("policy grant 至少需要指定一个 --allow / --deny 或 --protected-branch")
            vl_policy.grant_trusted_policy(
                policy_repo, grants=grants, actor=args.actor, reason=args.reason,
                protected_branches=args.protected_branches or None,
            )
            res = vl_policy.resolve_effective_policy(policy_repo)
        else:
            vl_policy.revoke_trusted_policy(
                policy_repo, actions=args.revoke_actions or None, actor=args.actor, reason=args.reason,
            )
            res = vl_policy.resolve_effective_policy(policy_repo)
        if args.format == "text":
            if notice := res.get("migration_notice"):
                print(notice)
            print(vl_policy.format_policy_text(res), end="")
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("healthy", True) else 3
    if args.command == "publish":
        pub_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if pub_repo is None:
            raise ValueError("publish 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import publication
        if args.action == "branch":
            res = publication.publish_candidate_branch(
                pub_repo,
                project_id=args.publish_project,
                task_id=args.publish_task,
                branch=args.branch,
                remote=args.remote,
                expected_commit=args.expected_commit,
                frozen_source_commit=args.frozen_source_commit,
                authorized=True if args.authorized else None,
                dry_run=args.dry_run,
                write_evidence=args.write_evidence,
                idempotency_key=args.idempotency_key,
                actor=args.actor,
            )
        elif args.action == "retry":
            res = publication.retry_publication(
                pub_repo,
                project_id=args.publish_project,
                authorized=True if args.authorized else None,
                actor=args.actor,
            )
        elif args.action == "scan":
            res = publication.scan_publication_range(pub_repo, branch=args.branch, base_sha=args.base_sha)
        else:
            res = publication.load_publication_receipt(
                pub_repo, project_id=args.publish_project, task_id=args.publish_task,
            ) or {"status": "not_found"}
        if args.format == "text" and isinstance(res, dict) and "status" in res:
            print(publication.format_publication_text(res), end="")
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        st = res.get("status") if isinstance(res, dict) else None
        if st in ("published", "already_published", "dry_run", "dry_run_ok", None) or res.get("clean") is True:
            return 0
        return 3
    if args.command == "review":
        rev_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd(), args.project, args.task)
        if rev_repo is None:
            raise ValueError("review 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import review_protocol
        if args.action == "record":
            findings_list = []
            if args.findings_json:
                raw_f = storage.read_doc(args.findings_json)
                findings_list = raw_f if isinstance(raw_f, list) else raw_f.get("findings", [])
            res = review_protocol.append_review_event(
                rev_repo, args.project, args.task,
                reviewer=args.reviewer,
                verdict=args.verdict,
                findings=findings_list,
                limitations=args.limitation,
                evidence_refs=args.evidence_ref,
                summary=args.summary,
                review_round=args.review_round,
                require_clean_source=not args.allow_dirty_source,
                event_id=args.event_id,
            )
        elif args.action == "resolve":
            res = review_protocol.resolve_review_finding(
                rev_repo, args.project, args.task,
                finding_id=args.finding_id,
                status=args.status,
                resolved_in_commit=args.resolved_in_commit,
                resolution_evidence=args.evidence_ref,
                verified_by=args.verified_by,
                notes=args.notes,
                event_id=args.event_id,
            )
        elif args.action == "history":
            res = review_protocol.read_review_history(rev_repo, args.project, args.task)
        else:
            res = review_protocol.rebuild_review_summary(rev_repo, args.project, args.task, write=not args.check)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("consistent", True) or not args.check else 3
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.command == "delivery":
        del_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if del_repo is None:
            raise ValueError("delivery 命令需要在托管仓库内执行或显式指定 --repo")
        from .core import delivery_receipt
        semantic = None
        if args.analysis_file:
            raw_txt = args.analysis_file.read_text(encoding="utf-8")
            if args.analysis_file.suffix.lower() in (".json", ".yaml", ".yml"):
                semantic = storage.read_doc(args.analysis_file)
            else:
                semantic = raw_txt
        reply_val = int(args.reply_to) if (isinstance(args.reply_to, str) and args.reply_to.isdigit()) else args.reply_to
        reply_req_val = None if args.reply_required is None else (args.reply_required == "true")
        kwargs = {
            "task_id": args.delivery_task,
            "delivery_id": args.delivery_id,
            "message_type": args.message_type,
            "reply_to": reply_val,
            "workspace": args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
            "semantic_notes": semantic,
            "frozen_source_commit": args.frozen_source_commit,
            "schema_version": args.schema_version,
            "sender": args.sender,
            "recipient": args.recipient,
            "role": args.role,
            "message_id": args.message_id,
            "reply_required": reply_req_val,
            "reassignment_id": args.reassignment_id,
        }
        if args.write:
            out = delivery_receipt.write_delivery_receipt(del_repo, args.project, **kwargs)
            if args.format == "markdown":
                print(out["markdown"], end="")
            else:
                print(json.dumps(out["receipt"], indent=2, ensure_ascii=False))
        else:
            rec = delivery_receipt.build_delivery_receipt(del_repo, args.project, **kwargs)
            if args.format == "markdown":
                print(delivery_receipt.render_delivery_markdown(rec), end="")
            else:
                print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0
    if args.command == "capability":
        cap_repo = getattr(args, "repo", None) or _managed_repo_from(Path.cwd())
        if cap_repo is None:
            raise ValueError("capability 命令需要在托管仓库内执行或显式指定 --repo")
        ws_val = args.workspace or os.environ.get("ELANTIO_WORKSPACE")
        from .core import capability_registry
        if args.action == "show":
            res = capability_registry.query_capabilities(cap_repo, capability_id=args.capability_id, workspace=ws_val)
            if args.format == "text":
                print(capability_registry.format_capability_text(res), end="")
            else:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("capabilities") else 3
        if args.action in ("list", "query"):
            res = capability_registry.query_capabilities(
                cap_repo, domain=args.domain, task_ref=args.task_ref,
                readiness=args.readiness, search=args.search,
                use_index=not args.live, workspace=ws_val,
            )
            if args.format == "text":
                print(capability_registry.format_capability_text(res), end="")
            else:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.action == "check":
            res = capability_registry.check_capability_registry(cap_repo, workspace=ws_val)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if (res.get("healthy", True) and not res.get("stale")) else 3
        if args.action == "rebuild":
            res = capability_registry.rebuild_capability_index(cap_repo, workspace=ws_val, write=True)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        affected = []
        for item in args.affected_tasks:
            if "/" not in item:
                raise ValueError(f"--task 需要 project/task 格式: {item!r}")
            p, t = item.split("/", 1)
            affected.append((p, t))
        res = capability_registry.refresh_capability_index(
            cap_repo, affected_tasks=affected or None, workspace=ws_val, write=True,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.command == "workspace":
        if args.action == "init":
            result = {"workspace": str(storage.init_workspace(args.path))}
        elif args.action == "doctor":
            result = _doctor(args.path)
            code = 0 if result["status"] == "ready" else 3
        else:
            root = args.path.expanduser().resolve()
            result = {"workspace": str(root), "projects": sorted(p.name for p in (root / "projects").iterdir() if p.is_dir())}
    else:
        managed_repo = getattr(args, "repo", None) if args.command == "task" else None
        if (args.command == "task" and args.workspace is None and managed_repo is None
                and args.action in ("start", "sync", "resume", "review", "edit", "status", "report", "context", "transition", "recover")):
            managed_repo = _managed_repo_from(Path.cwd(), args.project, args.task)
        if args.command == "project" and args.action == "create-managed":
            result = {"project": str(storage.create_managed_project(
                args.repo, args.project, title=args.title,
                parent_id=args.parent_id, scope=args.scope,
            ))}
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "project" and args.action in ("status", "sync"):
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is not None:
                from .core.state_aggregator import aggregate_project, refresh_ancestors
                if args.action == "sync":
                    result = refresh_ancestors(
                        project_repo, args.project,
                        workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                        write=True, rebuild=args.rebuild,
                        update_readme=args.update_readme,
                        create_readme_section=args.create_readme_section,
                    )
                else:
                    result = aggregate_project(
                        project_repo, args.project,
                        workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                        write=args.write or args.rebuild,
                        rebuild=args.rebuild,
                        update_readme=args.update_readme,
                        create_readme_section=args.create_readme_section,
                    )
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return 0 if result.get("healthy", True) else 3
            if args.action == "sync":
                raise ValueError("project sync 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
        if args.command == "project" and args.action == "schedule":
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is None:
                raise ValueError("project schedule 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
            from .core.scheduler import schedule_project
            result = schedule_project(
                project_repo, args.project,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                default_requirement=args.default_require,
                max_parallel=args.max_parallel,
                authorized=True if args.authorized else None,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["valid"] else 3
        if args.command == "project" and args.action == "budget":
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is None:
                raise ValueError("project budget 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
            from .agents.budget import check_budget
            result = check_budget(
                project_repo, args.project, args.budget_task,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["allowed"] else 3
        if args.command == "project" and args.action == "verify":
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is None:
                raise ValueError("project verify 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
            from .core.verification import run_tiered_verification
            result = run_tiered_verification(
                project_repo,
                args.project,
                tier=args.tier,
                task_id=args.verify_task,
                extra_targets=args.target,
                timeout=args.timeout,
                require_clean_source=args.require_clean_source,
                log_path=args.log_out,
                junit_xml=args.junit_out,
                receipt_path=args.receipt_out,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                verilator=args.verilator,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            passed = result["receipt"].get("all_passed") if isinstance(result.get("receipt"), dict) else result.get("passed")
            return 0 if passed else 1
        if args.command == "project" and args.action == "audit":
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is None:
                raise ValueError("project audit 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
            from .core import policy as vl_policy
            from .core.verification import audit_project_self_hosting
            eff_mode = getattr(args, "mode", None)
            if eff_mode is None:
                eff_mode = vl_policy.resolve_effective_policy(project_repo)["defaults"].get(
                    "default_verification_mode", "fast"
                )
            result = audit_project_self_hosting(
                project_repo,
                args.project,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                target_commit=args.target_commit,
                verification_mode=eff_mode,
                require_full_regression=bool(getattr(args, "require_full_regression", False)),
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["passed"] else 3
        if args.command == "project" and args.action == "preflight":
            project_repo = getattr(args, "repo", None)
            if project_repo is None and args.workspace is None:
                project_repo = _managed_repo_from(Path.cwd())
            if project_repo is None:
                raise ValueError("project preflight 仅适用于托管项目，请指定 --repo 或在托管仓库内执行")
            from .core.verification import run_preflight_checks
            result = run_preflight_checks(
                project_repo,
                args.project,
                branch=getattr(args, "branch", None),
                base_sha=getattr(args, "base_sha", None),
                check_delivery_receipt=bool(getattr(args, "check_delivery_receipt", False)),
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["passed"] else 3
        if managed_repo is not None and args.action in ("create", "edit"):
            if args.action == "create":
                directory = storage.create_managed_task(
                    managed_repo, args.project, args.task,
                    title=args.title or args.task,
                    prompt=_prompt(args.prompt_file),
                    depends_on=args.depends_on,
                    objectives=args.objective,
                    exit_criteria=args.exit_criterion,
                )
                result = {"task": str(directory), "prompt": str(directory / "prompt.md"), "managed": True}
            else:
                directory = storage.safe_path(storage.managed_project_dir(managed_repo, args.project),
                                              f"tasks/{storage._id(args.task)}")
                result = _edit(directory, args.prompt_file)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if managed_repo is not None and args.action == "context":
            from .core.context_builder import build_context, render_compact_text
            bundle = build_context(
                managed_repo, args.project, args.task,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                node_id=args.node_id, role=args.role, max_chars=args.max_chars,
                authorized_write=args.authorized_write, use_cache=not args.no_cache,
            )
            if args.format == "text":
                print(render_compact_text(bundle), end="")
            else:
                print(json.dumps(bundle, indent=2, ensure_ascii=False))
            return 0
        if managed_repo is not None and args.action == "transition":
            from .core.lifecycle import transition_task
            result = transition_task(
                managed_repo, args.project, args.task, args.target_status,
                reason=args.reason, actor=args.actor,
                lease_token=args.lease_token,
                idempotency_key=args.idempotency_key,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
                authorized=True if args.authorized else None,
                refresh_derived=not args.no_refresh,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if managed_repo is not None and args.action == "recover":
            from .core.lifecycle import recover_task
            result = recover_task(
                managed_repo, args.project, args.task,
                max_retries=args.max_retries, actor=args.actor,
                authorized=True if args.authorized else None,
                reconcile_only=args.reconcile_only,
                idempotency_key=args.idempotency_key,
                workspace=args.workspace or os.environ.get("ELANTIO_WORKSPACE"),
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["recovered"] else 3
        if managed_repo is not None and args.action in ("status", "report"):
            from .core.task_status import runtime_task_status

            directory = storage.safe_path(storage.managed_project_dir(managed_repo, args.project),
                                          f"tasks/{storage._id(args.task)}")
            binding = storage.safe_path(directory, "binding.json")
            if args.workspace is None or not binding.is_file():
                if not directory.is_dir():
                    raise ValueError(f"托管任务不存在 {args.project}/{args.task}")
                if args.revision is not None:
                    raise ValueError("查询 Python 归档版本需要对应的运行时 Workspace")
                if args.action == "report":
                    print(storage.safe_path(directory, "report.md").read_text(encoding="utf-8"))
                else:
                    result = runtime_task_status(directory)
                    result["binding"] = "bound" if binding.is_file() else "unbound"
                    _print_task_status(args, result)
                return 0
        try:
            workspace = storage.resolve_workspace(args.workspace)
        except ValueError:
            if args.command == "task" and args.action == "sync" and managed_repo is not None:
                project_dir = storage.managed_project_dir(managed_repo, args.project)
                task_dir = storage.safe_path(project_dir, f"tasks/{args.task}")
                from .core.incremental import impact_managed_plan
                impact = impact_managed_plan(project_dir, args.task)
                binding = storage.safe_path(task_dir, "binding.json")
                if binding.is_file():
                    result = {"status": "blocked", "reason": "runtime_workspace_required_for_bound_sync",
                              "managed_impact": impact}
                    code = 3
                else:
                    state = storage.read_doc(storage.safe_path(task_dir, "state.json"))
                    result = {"status": "history" if state.get("status") in ("completed", "pending_acceptance") else "blocked",
                              "reason": "no_runtime_workspace", "managed_impact": impact,
                              "binding": "unbound"}
                    code = 0 if result["status"] == "history" else 3
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return code
            if args.command == "task" and args.action in ("start", "resume", "review", "bind"):
                print(json.dumps({"status": "blocked", "reason": "runtime_workspace_required"}, indent=2))
                return 3
            raise
        if args.command == "project" and args.action == "create":
            result = storage.create_project(workspace, args.project, args.repo, args.domain,
                                            args.scope, args.base_ref, target_ref=args.target_ref)
        elif args.command == "project" and args.action == "migrate-target":
            result = storage.migrate_project_target(workspace, args.project, args.target_ref)
        elif args.command == "task" and args.action == "resources" and args.resource_action == "restore-failed":
            from .core.resources import restore_failed

            task = storage.task_path(workspace, args.project, args.task)
            result = restore_failed(workspace, {"id": args.project}, task, args.destination,
                                    revision=args.revision)
        elif args.command == "task" and args.action in ("status", "report"):
            from .core.task_status import runtime_task_status, task_report

            project_id, task_id = args.project, args.task
            if managed_repo is not None:
                bound = storage.read_doc(binding)
                marker = storage.safe_path(workspace, ".vl-workspace-id")
                if (not marker.is_file()
                        or marker.read_text(encoding="utf-8").strip() != bound["workspace_identity"]):
                    raise ValueError("绑定指向不同的运行时工作区")
                project_id, task_id = bound["runtime"]["project_id"], bound["runtime"]["task_id"]
            task = storage.task_path(workspace, project_id, task_id)
            if args.action == "report":
                print(task_report(task, revision=args.revision))
            else:
                _print_task_status(args, runtime_task_status(task, revision=args.revision))
            return 0
        else:
            managed_runtime = managed_repo is not None and args.action in (
                "bind", "sync", "start", "resume", "review", "integrate",
            )
            preview_only = (args.command == "task" and args.action == "resources"
                            and args.resource_action == "preview")
            project = (None if managed_runtime
                       else storage.load_project(workspace, args.project, validate_target=not preview_only))
            if args.command == "project":
                if args.action == "scan":
                    if project["domain"] != "digital_ic":
                        raise ValueError("资源扫描需要 digital_ic 工程")
                    from .domains.digital_ic.discovery import discover

                    result = discover(project)
                    storage.write_doc(storage.safe_path(workspace, f"projects/{args.project}/inventory.yaml"), result)
                else:
                    result = project
            elif args.action == "create":
                directory = storage.create_task(workspace, args.project, args.task, _prompt(args.prompt_file))
                result = {"task": str(directory), "prompt": str(directory / "prompt.md")}
            else:
                from .core.engine import plan_task, run_task

                if args.action == "bind":
                    from .core.doc_bridge import bind_task
                    result = bind_task(args.repo, args.project, args.task, workspace,
                                       args.runtime_project, args.runtime_task)
                    print(json.dumps(result, indent=2, ensure_ascii=False))
                    return 0

                task = None
                if managed_runtime:
                    from .core import doc_bridge
                    if args.action == "sync":
                        from .core.incremental import impact_managed_plan
                        managed_project = storage.managed_project_dir(managed_repo, args.project)
                        binding_path = storage.safe_path(managed_project, f"tasks/{args.task}/binding.json")
                        if not binding_path.is_file():
                            state_path = storage.safe_path(managed_project, f"tasks/{args.task}/state.json")
                            state = storage.read_doc(state_path)
                            history = state.get("status") in ("completed", "pending_acceptance")
                            result = {"status": "history" if history else "blocked",
                                      "reason": "unbound_history_read_only" if history else "task_must_be_bound_before_sync",
                                      "binding": "unbound",
                                      "managed_impact": impact_managed_plan(managed_project, args.task)}
                            print(json.dumps(result, indent=2, ensure_ascii=False))
                            return 0 if history else 3
                    try:
                        rp, _, task, binding = doc_bridge.resolve_runtime_task(
                            managed_repo, args.project, args.task, workspace,
                        )
                    except (ValueError, FileNotFoundError) as error:
                        result = {"status": "blocked", "reason": str(error)}
                        if args.action == "sync":
                            result["managed_impact"] = impact_managed_plan(managed_project, args.task)
                        print(json.dumps(result, indent=2, ensure_ascii=False))
                        return 3
                    project = {**storage.load_project(workspace, rp), "managed_inputs": binding["effective_inputs"]}
                    if args.action == "sync":
                        from .core.incremental import sync_runtime
                        from .core.state_aggregator import refresh_ancestors
                        runtime = sync_runtime(task, workspace, project)
                        refreshed = None
                        if runtime["status"] not in ("blocked", "stale"):
                            refreshed = refresh_ancestors(
                                managed_repo, args.project, workspace=workspace,
                                write=True, update_readme=False,
                            )
                        result = {"status": runtime["status"], "runtime_sync": runtime,
                                  "managed_impact": impact_managed_plan(managed_project, args.task)}
                        if refreshed is not None:
                            result["aggregation"] = {"healthy": refreshed["healthy"], "written": refreshed["written"]}
                        print(json.dumps(result, indent=2, ensure_ascii=False))
                        return 3 if runtime["status"] in ("blocked", "stale") else (0 if (refreshed is None or refreshed["healthy"]) else 3)
                if task is None:
                    task = storage.task_path(workspace, args.project, args.task)
                if args.action == "resources":
                    from .core import resources

                    if args.resource_action == "preview":
                        from .core.task_status import runtime_task_status
                        result = resources.preview(workspace, project, task, runtime_task_status(task))
                    elif args.resource_action == "register":
                        result = resources.register_path(workspace, project, task, args.path, args.kind,
                                                         dependencies=args.depends_on)
                    elif args.resource_action == "archive-failed":
                        result = resources.archive_failed(workspace, project, task, full=args.full)
                elif args.action == "sync":
                    from .core.incremental import sync_runtime
                    result = sync_runtime(task, workspace, project)
                    if project["domain"] == "python":
                        from .domains.software import python_registered
                        registration = python_registered(task, workspace, project)
                        latest = storage.safe_path(task, "software/latest.json")
                        result["domain_sync"] = {"registration": "valid" if registration else "missing",
                                                  "workflow": storage.read_doc(latest) if latest.is_file() else None}
                    elif project["domain"] == "digital_ic":
                        planning = storage.safe_path(task, "planning/latest.json")
                        if planning.is_file():
                            latest = storage.read_doc(planning)
                            result["domain_sync"] = {"planning": latest.get("status"),
                                                      "prompt_matches": latest.get("prompt_sha256") == hashlib.sha256(storage.safe_path(task, "prompt.md").read_bytes()).hexdigest()}
                        else:
                            result["domain_sync"] = {"planning": "missing"}
                    code = 3 if result.get("status") in ("blocked", "stale") else 0
                elif args.action in ("start", "resume"):
                    # 托管任务启动/恢复前强制在租约锁内实时核验调度依赖、并发租约与预算账本，绝不绕过门禁。
                    managed_claim_owner = None
                    managed_lease_token = None
                    if managed_runtime:
                        from .core import scheduler as task_scheduler

                        managed_claim_owner = f"cli-{os.getpid()}"
                        is_fresh = bool(getattr(args, "fresh", False))
                        claimed = task_scheduler.claim_task(
                            managed_repo, args.project, args.task,
                            owner_id=managed_claim_owner,
                            workspace=workspace,
                            authorized=bool(args.trusted_local),
                            allow_completed_fresh=is_fresh,
                        )
                        if not claimed["claimed"]:
                            # 仅对 Python 非 --fresh 的已完成任务允许只读幂等回放；其余新执行/IC/resume 必须持有效租约。
                            allow_readonly_replay = (
                                claimed.get("status_bucket") == "completed"
                                and args.action == "start"
                                and not is_fresh
                                and project["domain"] == "python"
                            )
                            if not allow_readonly_replay:
                                result = {"status": "blocked", "reason": claimed["reason"], "schedule": claimed}
                                print(json.dumps(result, indent=2, ensure_ascii=False))
                                return 3
                            managed_claim_owner = None
                        else:
                            managed_lease_token = (claimed.get("claim") or {}).get("lease_token")

                    from contextlib import nullcontext
                    heartbeat_ctx = (
                        task_scheduler.LeaseHeartbeat(
                            managed_repo, args.project, args.task,
                            owner_id=managed_claim_owner,
                            lease_token=managed_lease_token,
                            workspace=workspace,
                            authorized=bool(args.trusted_local),
                        )
                        if (managed_runtime and managed_claim_owner is not None and managed_lease_token)
                        else nullcontext()
                    )
                    try:
                        # 托管任务启动/恢复前先构建并校验最低安全上下文，预算不足时立即阻断执行（不丢弃强制约束）
                        if managed_runtime and managed_claim_owner is not None:
                            from .core import context_builder as task_context
                            try:
                                ctx_bundle = task_context.build_context(
                                    managed_repo, args.project, args.task,
                                    workspace=workspace,
                                    max_chars=getattr(args, "context_max_chars", 16000),
                                    authorized_write=bool(args.trusted_local),
                                )
                            except task_context.ContextBudgetError as exc:
                                result = {
                                    "status": "blocked",
                                    "reason": str(exc),
                                    "required_chars": exc.required_chars,
                                    "max_chars": exc.max_chars,
                                }
                                print(json.dumps(result, indent=2, ensure_ascii=False))
                                return 3
                            # Python 托管任务同时校验受保护文件清单不得与实现目标重叠
                            if project["domain"] == "python":
                                from .domains.software import python_registered, _registration
                                if python_registered(task, workspace, project):
                                    reg = _registration(task, workspace, project)
                                    impl_path = reg.get("implementation")
                                    prot_list = ctx_bundle.get("files", {}).get("protected_files", [])
                                    if impl_path and prot_list:
                                        from pathlib import PurePosixPath
                                        impl_norm = impl_path.strip().replace("\\", "/")
                                        impl_p = PurePosixPath(impl_norm.casefold() if os.name == "nt" else impl_norm)
                                        for prot in prot_list:
                                            if isinstance(prot, str) and prot.strip():
                                                prot_norm = prot.strip().replace("\\", "/").rstrip("/")
                                                prot_p = PurePosixPath(prot_norm.casefold() if os.name == "nt" else prot_norm)
                                                if impl_p == prot_p or impl_p.is_relative_to(prot_p):
                                                    result = {
                                                        "status": "blocked",
                                                        "reason": f"Python 实现目标 {impl_path} 命中托管受保护路径 {prot}",
                                                    }
                                                    print(json.dumps(result, indent=2, ensure_ascii=False))
                                                    return 3
                        with heartbeat_ctx:
                            # 已有 Python 注册时，走受固定验收命令约束的软件工作流。
                            from .domains.software import python_registered
                            if getattr(args, "fresh", False) and not (
                                project["domain"] == "python" and python_registered(task, workspace, project)
                            ):
                                raise ValueError("--fresh 需要已注册的 Python 工作流")
                            if project["domain"] == "python" and python_registered(task, workspace, project):
                                if not args.trusted_local:
                                    result = {"status": "blocked", "reason": "trusted_local_permission_required"}
                                    code = 3
                                else:
                                    from .domains.software import start_python
                                    bctx = (managed_repo, args.project, args.task) if managed_runtime else None
                                    result = start_python(task, workspace, project,
                                                          trusted_local=args.trusted_local,
                                                          executable=args.codex,
                                                          agent_timeout=args.agent_timeout,
                                                          fresh=getattr(args, "fresh", False),
                                                          budget_context=bctx)
                                    code = 0 if result.get("status") == "completed" else (1 if result.get("status") == "failed" else 3)
                            elif project["domain"] == "digital_ic":
                                if not args.trusted_local:
                                    result = {"status": "blocked", "reason": "trusted_local_permission_required"}
                                elif args.action == "start":
                                    planning = storage.safe_path(task, "planning/latest.json")
                                    if not planning.is_file():
                                        if not args.trusted_local:
                                            result = {"status": "blocked", "reason": "trusted_local_permission_required",
                                                      "next": "task start --trusted-local"}
                                            code = 3
                                        else:
                                            from .domains.digital_ic.planning import plan_existing
                                            result = plan_existing(task, workspace, project,
                                                                   trusted_local=args.trusted_local,
                                                                   executable=args.codex,
                                                                   timeout=args.agent_timeout)
                                            if result.get("status") == "blocked":
                                                code = 3
                                            else:
                                                planning = storage.safe_path(task, "planning/latest.json")
                                                if not planning.is_file():
                                                    result = {"status": "blocked", "reason": "plan_not_materialized"}
                                                    code = 3
                                                else:
                                                    from .domains.digital_ic.planned_matrix import matrix_from_planning
                                                    from .domains.digital_ic.matrix import run_matrix
                                                    matrix, prompt_hash = matrix_from_planning(task, project)
                                                    result = run_matrix(workspace, task, project, matrix,
                                                                        executable=args.verilator,
                                                                        external_read=args.external_read,
                                                                        trusted_local=args.trusted_local,
                                                                        resume=True, incremental=True,
                                                                        expected_prompt_sha=prompt_hash,
                                                                        expected_base=project["repository"]["base_commit"])
                                    else:
                                        plan_refresh = _refresh_changed_prompt_plan(task, workspace, project, args)
                                        if plan_refresh and plan_refresh.get("status") == "blocked":
                                            result = plan_refresh
                                            code = 3
                                            planning = None
                                        else:
                                            planning = True
                                        if planning:
                                            from .domains.digital_ic.planned_matrix import matrix_from_planning
                                            from .domains.digital_ic.matrix import run_matrix
                                            matrix, prompt_hash = matrix_from_planning(task, project)
                                            result = run_matrix(workspace, task, project, matrix, executable=args.verilator,
                                                                external_read=args.external_read,
                                                                trusted_local=args.trusted_local,
                                                                resume=True, incremental=True,
                                                                expected_prompt_sha=prompt_hash,
                                                                expected_base=project["repository"]["base_commit"])
                                else:
                                    from .domains.digital_ic.matrix import run_matrix
                                    prior = storage.read_doc(storage.safe_path(task, "matrix/latest.json"))
                                    result = run_matrix(workspace, task, project, prior["inputs"]["matrix"],
                                                        executable=args.verilator, external_read=args.external_read,
                                                        trusted_local=args.trusted_local, resume=True,
                                                        from_stage=args.from_stage)
                                code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                                        "interrupted": 4, "completed": 0, "failed": 1}[result.get("status", "blocked")]
                            else:
                                result = {"status": "blocked", "reason": "unsupported_domain_or_missing_registration",
                                          "hint": f"Python tasks require workspace config/python/{args.project}/{args.task}.json"}
                                code = 3
                            if managed_repo is not None and code == 0:
                                if getattr(heartbeat_ctx, "lost_lease", False):
                                    result = {
                                        "status": "blocked",
                                        "reason": f"lease_lost_during_execution:{getattr(heartbeat_ctx, 'last_error', 'unknown')}",
                                    }
                                    code = 3
                                else:
                                    result_path = storage.safe_path(task, "software/latest.json")
                                    if result_path.is_file():
                                        try:
                                            doc_bridge.link_runtime_result(
                                                managed_repo, args.project, args.task, workspace, result_path,
                                                lease_owner=managed_claim_owner,
                                                lease_token=managed_lease_token,
                                            )
                                        except ValueError as lease_err:
                                            if "租约" in str(lease_err):
                                                result = {"status": "blocked", "reason": str(lease_err)}
                                                code = 3
                                            else:
                                                raise
                    finally:
                        if managed_runtime and managed_claim_owner is not None:
                            from .core import scheduler as task_scheduler
                            task_scheduler.release_claim(
                                managed_repo, args.project, args.task,
                                owner_id=managed_claim_owner,
                                lease_token=managed_lease_token,
                            )
                elif args.action == "integrate" and project["domain"] == "python":
                    from .domains.software import integrate_python

                    result = integrate_python(task, workspace, project, authorized=True,
                                              expected_target=args.expected_target, record_existing=args.record_existing)
                    code = 0 if result["status"] == "merged" else 3
                elif args.action in ("review", "integrate"):
                    if args.action == "integrate" and args.record_existing:
                        raise ValueError("--record-existing 仅适用于 Python 任务")
                    if project["domain"] != "digital_ic":
                        raise ValueError("交付入口需要 digital_ic 工程")
                    from .domains.digital_ic.delivery import deliver, integrate

                    if args.action == "review":
                        doc = storage.read_doc(args.requirements)
                        if set(doc) != {"schema_version", "requirements"} or type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
                            raise ValueError("需求清单字段或版本无效")
                        result = deliver(workspace, task, project, doc["requirements"], executable=args.verilator,
                                         external_read=args.external_read, trusted_local=args.trusted_local,
                                         codex=args.codex, agent_timeout=args.agent_timeout)
                        code = {"completed": 0, "blocked": 3, "failed": 1}[result["status"]]
                        if managed_runtime and code == 0:
                            doc_bridge.link_runtime_result(managed_repo, args.project, args.task, workspace,
                                                           storage.safe_path(task, "delivery/latest.json"))
                    else:
                        result = integrate(workspace, task, project)
                        code = 0 if result["status"] == "merged" else 3
                elif args.action == "cancel":
                    from .domains.digital_ic.matrix import cancel_matrix

                    result = cancel_matrix(task)
                elif args.action == "debug":
                    if project["domain"] != "digital_ic":
                        raise ValueError("Debug 入口需要 digital_ic 工程")
                    from .domains.digital_ic.debug_loop import repair

                    request = storage.read_doc(args.repair_spec)
                    fields = {"schema_version", "config", "target", "seed", "rtl", "regressions"}
                    if set(request) != fields or type(request["schema_version"]) is not int or request["schema_version"] != 1:
                        raise ValueError("修复输入字段或版本无效")
                    request.pop("schema_version")
                    result = repair(workspace, task, project, **request, trusted_local=args.trusted_local,
                                    executable=args.codex, verilator=args.verilator)
                    code = {"repaired": 0, "failed": 1, "blocked": 3}[result["status"]]
                elif args.action in ("verify", "resume"):
                    if project["domain"] != "digital_ic":
                        raise ValueError("验证矩阵需要 digital_ic 工程")
                    from .domains.digital_ic.matrix import run_matrix

                    resume = args.action == "resume"
                    if resume:
                        prior = storage.read_doc(storage.safe_path(task, "matrix/latest.json"))
                        matrix = prior["inputs"]["matrix"]
                    else:
                        matrix = storage.read_doc(args.matrix)
                    result = run_matrix(workspace, task, project, matrix,
                                        executable=args.verilator, external_read=args.external_read,
                                        trusted_local=args.trusted_local, resume=resume,
                                        from_stage=args.from_stage)
                    code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                            "interrupted": 4}[result["status"]]
                elif args.action == "design":
                    if project["domain"] != "digital_ic":
                        raise ValueError("设计入口需要 digital_ic 工程")
                    from .domains.digital_ic.construction import design_task

                    result = design_task(workspace, task, project, storage.read_doc(args.contract),
                                         executable=args.codex, verilator=args.verilator,
                                         trusted_local=args.trusted_local, agent_timeout=args.agent_timeout)
                    code = {"evaluated": 0, "fail": 1}.get(result["status"], 3)
                elif args.action == "evaluate":
                    if project["domain"] != "digital_ic":
                        raise ValueError("评价入口需要 digital_ic 工程")
                    from .domains.digital_ic.verilator import evaluate

                    result = evaluate(workspace, task, project, args.config, args.target, args.verilator,
                                      external_read=args.external_read)
                    code = {"pass": 0, "fail": 1, "blocked": 3, "unknown": 3}[result["verdict"]]
                elif args.action == "plan":
                    if args.backend == "codex":
                        if project["domain"] != "digital_ic":
                            raise ValueError("Codex 规划入口需要 digital_ic 工程")
                        from .domains.digital_ic.planning import plan_existing

                        result = plan_existing(task, workspace, project,
                                               trusted_local=args.trusted_local, executable=args.codex,
                                               replan=args.replan, timeout=args.agent_timeout)
                        code = 3 if result["status"] == "blocked" else 0
                    else:
                        result = plan_task(task, project, replan=args.replan)
                elif args.action == "run":
                    if args.backend == "codex":
                        from .domains.digital_ic.matrix import run_matrix
                        from .domains.digital_ic.planned_matrix import matrix_from_planning

                        matrix, prompt_hash = matrix_from_planning(task, project)
                        result = run_matrix(workspace, task, project, matrix, executable=args.verilator,
                                            external_read=args.external_read, trusted_local=args.trusted_local,
                                            from_stage=args.from_stage, expected_prompt_sha=prompt_hash,
                                            expected_base=project["repository"]["base_commit"])
                        code = {"pass": 0, "fail": 1, "unknown": 3, "blocked": 3,
                                "interrupted": 4}[result["status"]]
                    else:
                        if args.from_stage:
                            raise ValueError("模拟入口暂不支持按阶段重跑")
                        result = run_task(task, project)
                        code = {"failed": 1, "blocked": 3, "interrupted": 4}.get(result["status"], 0)
                elif args.action == "edit":
                    result = _edit(task, args.prompt_file)
                else:
                    raise ValueError(f"未知任务操作 {args.action}")
    print(json.dumps(result, indent=2))
    return code


def _print_task_status(args, result):
    if args.json:
        print(json.dumps(result, indent=2))
        return
    print(f"{args.project}/{args.task}  {result['status']}"
          f"  Acceptance={result['acceptance']['verdict']}"
          f"  Integration={result['integration']['status']}"
          f"  Resources={result['resources']['status']}")
