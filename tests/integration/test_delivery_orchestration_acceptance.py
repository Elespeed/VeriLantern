"""阶段 B 系统验收，覆盖仓库授权、证据、发布和交接恢复。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError

import pytest

from verilantern.cli import main
from verilantern.core import capability_registry, handoff, lifecycle, policy, publication, storage, verification


PROJECT = "delivery-demo"
CAPABILITY = "core/delivery"
BRANCH = "candidate"
GITHUB_REPO = "example/delivery"
TEST_FILE = "tests/test_candidate.py"
COLLECTED = "evidence/collected.json"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _git_identity(repo: Path) -> None:
    _git(repo, "config", "user.name", "Stage B Acceptance")
    _git(repo, "config", "user.email", "acceptance@example.invalid")


@pytest.fixture
def cli(monkeypatch, capsys, tmp_path):
    """调用真实 CLI 并核对退出码，保留命令输出供验收断言。"""
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")

    def run(*args, code=0, as_json=True):
        monkeypatch.setattr(sys, "argv", ["verilantern", *map(str, args)])
        result = main()
        out, err = capsys.readouterr()
        assert result == code, (args, result, out, err)
        if code == 2:
            return err
        return json.loads(out) if as_json else out

    return run


@pytest.fixture
def candidate(tmp_path, cli):
    """用 CLI 建档，提供含上下游任务和测试作用域的候选分支。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--object-format=sha1", "-b", "main")
    _git_identity(repo)
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "--object-format=sha1", "-b", "main", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / ".gitignore").write_text(".verilantern/local/\n**/.vl-*.lock\n", encoding="utf-8")
    cli("project", "create-managed", PROJECT, "--repo", repo)
    cli("task", "create", PROJECT, "t1", "--repo", repo)
    cli("task", "create", PROJECT, "t2", "--repo", repo, "--depends-on", "t1")
    assert (repo / ".verilantern/managed.yaml").is_file()
    task = storage.managed_project_dir(repo, PROJECT) / "tasks/t1"
    metadata = task / "task.yaml"
    storage.write_doc(metadata, {
        **storage.read_doc(metadata),
        "capability_id": CAPABILITY,
        "implementation_files": ["candidate.py"],
        "test_files": [TEST_FILE],
    })
    storage.write_doc(repo / ".verilantern/capabilities.yaml", {
        "schema_version": 1,
        "capabilities": [{"id": CAPABILITY, "title": "交付能力", "domain": "core", "summary": "验证交付候选"}],
    })
    (repo / "candidate.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / TEST_FILE).parent.mkdir()
    (repo / TEST_FILE).write_text(
        "import pytest\nfrom candidate import VALUE\n\n"
        "def test_value():\n    assert VALUE == 42\n\n"
        "@pytest.mark.skip(reason='仅验证跳过计数')\ndef test_skipped():\n    pass\n",
        encoding="utf-8",
    )
    _commit(repo, "冻结源码和任务输入")
    _git(repo, "switch", "-qc", BRANCH)
    return repo, remote, task


def _grant(cli, repo):
    return cli(
        "policy", "grant", "--repo", repo, "--allow", "execution",
        "--allow", "branch_publication", "--allow", "issue_delivery", "--actor", "lead",
    )["effective_grants"]


def _verify_and_collect(cli, repo):
    run = cli("project", "verify", PROJECT, "--repo", repo, "--tier", "l2", "--task", "t1",
              "--require-clean-source")
    collected = lifecycle.collect_evidence(
        repo, PROJECT, "t1", execution_receipt=run["receipt_path"],
        coverage_from_task_scope=True, require_clean_source=True,
    )
    assert collected["tests"]["verified_execution"] is True
    return run


def _record_review(cli, repo, verdict, *args, code=0):
    return cli("review", "record", PROJECT, "t1", "--repo", repo, "--reviewer", "reviewer",
               "--verdict", verdict, "--evidence-ref", COLLECTED, *args, code=code)


def _capability(index):
    cap, = index["capabilities"]
    assert cap["id"] == CAPABILITY
    assert cap["tasks"] == [f"{PROJECT}/t1"]
    return cap


def test_stage_b_end_to_end_delivery_pipeline_via_cli(candidate, cli, tmp_path, monkeypatch):
    """从授权前阻断走到复核、候选发布与交付回执。"""
    repo, remote, task = candidate
    schedule = ("project", "schedule", PROJECT, "--repo", repo)
    branch = ("publish", "branch", "--repo", repo, "--project", PROJECT)
    transition = ("task", "transition", PROJECT, "t1", "--repo", repo, "--to")
    denied = cli(*schedule)
    assert denied["valid"] is True
    assert denied["executable_now"] == []
    assert "execution_not_authorized" in denied["gate_blocks"]
    blocked = cli(*branch, code=3)
    assert (blocked["status"], blocked["reason"]) == ("blocked", "branch_publication_not_authorized")
    assert _git(remote, "for-each-ref", "refs/heads") == ""

    grants = _grant(cli, repo)
    assert all(grants[action] for action in ("execution", "branch_publication", "issue_delivery"))
    assert grants["main_integration"] is False
    assert cli(*schedule)["executable_now"] == ["t1"]
    assert cli(*transition, "running")["status"] == "running"
    run = _verify_and_collect(cli, repo)
    frozen = _git(repo, "rev-parse", "HEAD")

    findings = tmp_path / "findings.json"
    storage.write_doc(findings, {"findings": [
        {"finding_id": "verify-gap", "severity": "major", "summary": "需要独立复核测试证据"},
    ]})
    first = _record_review(cli, repo, "change_requested", "--findings-json", findings)
    review_path = task / "evidence/review.json"
    assert storage.read_doc(review_path)["open_blocking_count"] == 1
    # CLI 的 transition 读取已登记的验收字段，复核与证据校验仍由完成门禁执行。
    lifecycle.transition_task(repo, PROJECT, "t1", "running", allow_same_status=True,
                              acceptance={"verdict": "pass", "gate_ids": ["pytest"]},
                              remaining=[], evidence=[COLLECTED, "evidence/review.json"])
    error = cli(*transition, "completed", code=2)
    assert "审核回执" in error or "blocking/major" in error
    assert "blocking/major" in _record_review(cli, repo, "pass", code=2)
    assert storage.read_doc(task / "state.json")["status"] == "running"
    resolution = cli("review", "resolve", PROJECT, "t1", "--repo", repo, "--finding-id", "verify-gap",
                     "--verified-by", "reviewer", "--resolved-in-commit", frozen, "--evidence-ref", COLLECTED)
    resolved = storage.read_doc(review_path)
    assert resolved["open_blocking_count"] == 0
    assert resolved["open_findings"] == []
    assert resolved["resolved_findings"][0]["status"] == "resolved"
    assert resolved["latest_event_id"] == resolution["event_id"]
    approval = _record_review(cli, repo, "pass")
    history = cli("review", "history", PROJECT, "t1", "--repo", repo)
    assert history["events"] == [first, resolution, approval]
    assert history["summary"] == storage.read_doc(review_path)
    assert cli("review", "rebuild", PROJECT, "t1", "--repo", repo, "--check")["consistent"] is True
    assert cli(*transition, "completed")["status"] == "completed"
    assert cli(*schedule)["executable_now"] == ["t2"]

    workspace = storage.init_workspace(tmp_path / "workspace")
    monkeypatch.setenv("VERILANTERN_WORKSPACE", str(workspace))
    rebuilt = cli("capability", "rebuild", "--repo", repo)
    assert _capability(rebuilt)["readiness"] == "verified"
    check = cli("capability", "check", "--repo", repo)
    assert check["healthy"] is True
    assert check["readiness_counts"] == {"verified": 1}
    index = repo / capability_registry.CAPABILITIES_INDEX_REL
    index_bytes = index.read_bytes()
    diff = _git(repo, "diff", "HEAD", "--binary")
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert cli("capability", "rebuild", "--repo", repo)["written"] is False
    assert index.read_bytes() == index_bytes
    assert _git(repo, "diff", "HEAD", "--binary") == diff
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status
    doctor = cli("doctor", repo)
    assert doctor["healthy"] is doctor["policy"]["healthy"] is doctor["capability_registry"]["healthy"] is True
    assert doctor["capability_registry"]["stale"] is False
    head = _commit(repo, "登记阶段 B 验收证据")

    # 检查实际 Git 推送参数和远端引用。
    git_command = publication._git
    pushes = []

    def observe_git(path, *args, **kwargs):
        if "push" in args:
            pushes.append(args)
        return git_command(path, *args, **kwargs)

    monkeypatch.setattr(publication, "_git", observe_git)
    published = cli(*branch, "--write-evidence")
    assert published["status"] == "published"
    assert published["publication_verified"] is True
    assert re.fullmatch(r"[0-9a-f]{40}", published["remote_sha"])
    ref = f"refs/heads/{BRANCH}"
    assert published["remote_sha"] == head == _git(remote, "rev-parse", ref)
    evidence = task.parents[1] / "evidence"
    assert storage.read_doc(evidence / "publication.json")["remote_sha"] == head
    push, = pushes
    assert push[push.index("push") + 1:] == ("--porcelain", "--", "origin", f"{ref}:{ref}")
    protected = cli("publish", "branch", "--repo", repo, "--branch", "main", code=3)
    assert protected["reason"] == "protected_branch_publication_forbidden"
    assert _git(remote, "for-each-ref", "--format=%(refname)", "refs/heads") == ref

    markdown = cli("delivery", "receipt", PROJECT, "--repo", repo, "--write", "--format", "markdown",
                   as_json=False)
    receipt = storage.read_doc(evidence / "delivery-receipt.json")
    assert markdown == (evidence / "delivery-receipt.md").read_text(encoding="utf-8")
    assert markdown.startswith("```yaml\n")
    header_text = markdown.split("```", 2)[1].removeprefix("yaml\n")
    header = storage.parse_doc_bytes(header_text.encode(), ".yaml")
    assert len(header_text) < 1024
    assert header["remote_sha"] == header["candidate_commit"] == head
    assert header["objective_sha256"] == receipt["content_sha256"]
    facts = receipt["objective_facts"]
    assert facts["publication"]["remote_sha"] == head
    task_facts = next(item for item in facts["tasks"] if item["task_id"] == "t1")
    result, = task_facts["verification_runs"]
    assert result["receipt_path"] == run["receipt_path"]
    assert (result["passed"], result["skipped"], result["failed"], result["errors"]) == (1, 1, 0, 0)
    assert result["trust_level"] == "local_ledger_verified"
    assert result["trusted_as_engine_executed"] is True
    usage = facts["budget"]["project_usage"]
    assert usage["calls"] == usage["total_tokens"] == usage["cost_usd"] == "unknown"


def test_stage_b_cross_machine_trust_boundary_and_reverification(candidate, cli, tmp_path):
    """复制可移植证据，在独立克隆中重建本机验证信任。"""
    repo, _, _ = candidate
    run = _verify_and_collect(cli, repo)
    receipt_path = run["receipt_path"]
    assert verification.verify_execution_receipt(repo, receipt_path)["trust_level"] == "local_ledger_verified"
    _record_review(cli, repo, "pass")
    assert _capability(capability_registry.build_capability_index(repo))["readiness"] == "verified"
    _commit(repo, "登记可移植验证产物")
    clone = tmp_path / "fresh-clone"
    _git(tmp_path, "clone", "-q", "--no-local", "--branch", BRANCH, str(repo), str(clone))
    assert (clone / receipt_path).read_bytes() == (repo / receipt_path).read_bytes()
    assert not (clone / ".verilantern/local").exists()
    with pytest.raises(ValueError, match="缺少本地引擎运行账本"):
        verification.verify_execution_receipt(clone, receipt_path, require_local_ledger=True)
    portable = verification.verify_execution_receipt(clone, receipt_path, require_local_ledger=False)
    assert portable["trust_level"] == "unverified_portable_claim"
    assert portable["trusted_as_engine_executed"] is False
    cap = _capability(capability_registry.build_capability_index(clone))
    assert cap["dimensions"]["test_coverage"] == "unverified_portable"
    assert cap["readiness"] != "verified"

    rerun = verification.execute_pytest_run(
        clone, PROJECT, "t1", targets=[TEST_FILE], tier="L2_targeted", require_clean_source=True,
    )
    trusted = verification.verify_execution_receipt(clone, rerun["receipt_path"], require_local_ledger=True)
    assert trusted["run_id"] != portable["run_id"]
    assert trusted["trust_level"] == "local_ledger_verified"
    assert trusted["trusted_as_engine_executed"] is True
    lifecycle.collect_evidence(clone, PROJECT, "t1", execution_receipt=rerun["receipt_path"],
                              require_clean_source=True)
    _record_review(cli, clone, "pass")
    assert _capability(capability_registry.build_capability_index(clone))["readiness"] == "verified"


def test_stage_b_handoff_tx_crash_recovery_duplicate_conflict_and_outbox_retry(candidate, cli, tmp_path, monkeypatch):
    """恢复过期交接租约，并在真实分支发布后单独重试评论。"""
    repo, remote, _ = candidate
    head = _git(repo, "rev-parse", "HEAD")
    issue = "9"
    snapshot = tmp_path / "issue.json"
    comments = []
    for comment_id, kind, reply_to in ((11, "DELIVERY", None), (12, "CHANGE_REQUEST", 11)):
        fields = {
            "schema_version": 1, "message_type": kind, "message_id": f"message-{comment_id}",
            "delivery_id": "delivery-1", "project_id": PROJECT, "task_id": "t1",
            "candidate_commit": head, "frozen_source_commit": head, "branch": BRANCH,
            "reply_to": reply_to, "status": "pending",
        }
        header = "\n".join(f"{key}: {json.dumps(value)}" for key, value in fields.items())
        comments.append({"id": comment_id, "user": {"login": "lead"}, "body": f"```yaml\n{header}\n```\n"})
    storage.write_doc(snapshot, {"issue": {"number": int(issue)}, "comments": comments})
    monkeypatch.setattr(handoff, "detect_github_repo", lambda _: GITHUB_REPO)
    monkeypatch.setattr(handoff, "_github_token", lambda: None)
    _grant(cli, repo)
    # 固定事务时钟，按租约边界推进，避免等待或编辑事务存档。
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class LeaseClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(handoff, "datetime", LeaseClock)
    issue_args = ("handoff", "issue", issue, "--repo", repo, "--github-repo", GITHUB_REPO,
                  "--issue-json", snapshot, "--allowed-author", "lead", "--format", "json")
    tx = ("handoff", "tx", issue, "--repo", repo, "--github-repo", GITHUB_REPO,
          "--simulated", "--comment-id", "12")
    received = cli(*issue_args, "--ack")
    assert received["latest_change_request"]["message_type"] == "CHANGE_REQUEST"
    assert received["handoff_marker"]["tx_state"] == "received"
    assert received["handoff_marker"]["already_completed"] is False
    claimed = cli(*tx, "--to", "claimed", "--actor", "worker")
    assert claimed["state"] == "claimed" and claimed["lease_token"]
    active = cli(*tx, "--to", "in_progress", "--actor", "worker", "--lease-token", claimed["lease_token"], "--lease-ttl", "30")
    assert active["state"] == "in_progress"
    assert active["attempt_count"] == 1
    denied = cli(*issue_args, "--actor", "replacement", code=3)
    assert "handoff_tx_active_by_other:worker" in denied["stop_reasons"]
    assert "其他操作者" in cli(*tx, "--to", "claimed", "--actor", "replacement", code=2)
    now += timedelta(seconds=31)
    recovered = cli(*tx, "--to", "claimed", "--actor", "replacement")
    assert recovered["owner_id"] == "replacement"
    assert recovered["attempt_count"] == 2
    assert recovered["lease_token"] != claimed["lease_token"]
    cli(*tx, "--to", "in_progress", "--actor", "replacement", "--lease-token", recovered["lease_token"])
    completed = cli(*tx, "--to", "completed", "--actor", "replacement", "--lease-token", recovered["lease_token"])
    assert [event["to_state"] for event in completed["history"]] == [
        "received", "claimed", "in_progress", "claimed", "in_progress", "completed",
    ]
    duplicate = cli(*issue_args, "--actor", "replacement")
    assert duplicate["status"] == "already_processed"
    assert duplicate["actionable_tasks"] == []
    assert "拒绝重复执行" in cli(*tx, "--to", "claimed", "--actor", "replacement", "--force-recover", code=2)

    _git(repo, "switch", "-qc", "diverged")
    _git(repo, "push", "-q", "origin", "diverged")
    peer = tmp_path / "peer"
    _git(tmp_path, "clone", "-q", "--branch", "diverged", str(remote), str(peer))
    _git_identity(peer)
    (peer / "peer.txt").write_text("远端变更\n", encoding="utf-8")
    remote_head = _commit(peer, "推进远端")
    _git(peer, "push", "-q", "origin", "diverged")
    # 获取远端对象，使发布器可以判定两侧的提交关系。
    _git(repo, "fetch", "-q", "origin", "diverged")
    (repo / "local.txt").write_text("本地变更\n", encoding="utf-8")
    local_head = _commit(repo, "推进本地")
    conflict = cli("publish", "branch", "--repo", repo, "--project", PROJECT, code=3)
    assert conflict["status"] == "conflict"
    assert conflict["reason"] == "remote_branch_diverged"
    assert conflict["local_sha"] == local_head
    assert conflict["pushed"] is False
    assert _git(remote, "rev-parse", "refs/heads/diverged") == remote_head
    _git(repo, "switch", "-q", BRANCH)

    posts = []
    offline = True

    def github_api(method, url, *, payload=None, token=None):
        if method == "GET":
            assert f"/repos/{GITHUB_REPO}/issues/{issue}/comments" in url
            return []
        assert method == "POST"
        assert url.endswith(f"/repos/{GITHUB_REPO}/issues/{issue}/comments")
        posts.append((url, payload))
        if offline:
            raise URLError("模拟网络中断")
        return {"id": 23, "html_url": f"https://github.com/{GITHUB_REPO}/issues/{issue}#issuecomment-23"}

    monkeypatch.setattr(handoff, "_github_api_request", github_api)
    delivered = handoff.deliver_project_to_issue(repo, PROJECT, issue_number=int(issue), actor="replacement")
    assert delivered["status"] == "publish_failed", delivered
    assert delivered["push_succeeded"] is True
    assert delivered["branch_publication"]["pushed"] is True
    assert delivered["issue_published"] is False
    assert delivered["retryable_issue_publish"] is True
    assert _git(remote, "rev-parse", f"refs/heads/{BRANCH}") == head
    key = delivered["issue_publication"]["idempotency_key"]
    outbox, = (repo / ".verilantern/local/handoff/outbox").glob("*.json")
    saved = storage.read_doc(outbox)["entries"][key]
    assert saved["status"] == "publish_failed"
    assert saved["attempt_count"] == 1
    assert saved["body"] in posts[0][1]["body"]
    assert f"<!-- verilantern:idempotency:{key} -->" in posts[0][1]["body"]

    def reject_repush(*args, **kwargs):
        pytest.fail("重试 Issue 评论时再次调用了分支发布")

    monkeypatch.setattr(publication, "publish_candidate_branch", reject_repush)
    offline = False
    retry = ("handoff", "retry-publish", issue, "--repo", repo, "--github-repo", GITHUB_REPO,
             "--idempotency-key", key, "--actor", "replacement")
    result = cli(*retry)
    assert (result["status"], result["comment_id"], result["attempt_count"]) == ("published", 23, 2)
    repeated = cli(*retry)
    assert (repeated["status"], repeated["comment_id"], repeated["attempt_count"]) == ("already_published", 23, 2)
    assert len(posts) == 2 and posts[0] == posts[1]
    assert _git(remote, "rev-parse", f"refs/heads/{BRANCH}") == head


def test_stage_b_candidate_policy_cannot_escalate_and_doctor_flags_violations(candidate, cli, tmp_path):
    """候选策略无法自授权限，复制的本地策略受仓库身份约束。"""
    repo, _, _ = candidate
    assert _grant(cli, repo)["execution"] is True
    storage.write_doc(repo / ".verilantern/policy.yaml", {
        "schema_version": 1, "grants": {"main_integration": True}, "allow_force_push": True,
    })
    cli("capability", "rebuild", "--repo", repo)
    shown = cli("policy", "show", "--repo", repo, code=3)
    assert {item["path"] for item in shown["escalation_attempts"]} == {"grants", "allow_force_push"}
    assert shown["effective_grants"]["main_integration"] is False
    assert shown["effective_grants"]["force_push"] is False
    doctor = cli("doctor", repo, code=3)
    assert doctor["healthy"] is False
    assert "policy_violations:" in doctor["reason"]
    assert doctor["policy"]["violations"] == shown["violations"]
    assert doctor["capability_registry"]["healthy"] is True

    other = tmp_path / "other-repo"
    _git(tmp_path, "clone", "-q", "--no-local", str(repo), str(other))
    copied = other / policy.TRUSTED_POLICY_REL
    copied.parent.mkdir(parents=True)
    shutil.copyfile(repo / policy.TRUSTED_POLICY_REL, copied)
    isolated = cli("policy", "show", "--repo", other, code=3)
    assert "repo_isolation_mismatch" in {item["code"] for item in isolated["violations"]}
    assert isolated["effective_grants"] == dict.fromkeys(policy.POLICY_ACTIONS, False)


def test_stage_b_real_repo_historical_pending_acceptance_preserved():
    """只读核对当前仓库中原有的历史阶段状态和权限。"""
    repo = Path(__file__).resolve().parents[2]
    projects = repo / ".verilantern/managed/projects/verilantern/projects"
    expected_history = {
        "v1": {"p4", "p5", "p6", "p7", "self-hosting-refactor"},
        "self-hosting": {"incremental-sync"},
    }
    for project, task_ids in expected_history.items():
        for task_id in task_ids:
            state = projects / project / "tasks" / task_id / "state.json"
            assert storage.read_doc(state)["status"] == "pending_acceptance", state
    workflow_states = {
        path.parent.name: storage.read_doc(path)["status"]
        for path in (projects / "workflow-automation/tasks").glob("*/state.json")
    }
    assert workflow_states == dict.fromkeys((
        "state-aggregation", "dependency-scheduler", "context-builder",
        "lifecycle-automation", "agent-budget", "automation-acceptance",
    ), "completed")
    grants = policy.resolve_effective_policy(repo)["effective_grants"]
    assert grants["main_integration"] is False
    assert grants["force_push"] is False
