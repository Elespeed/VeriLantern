import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from elantio.core import elvoye_bridge as bridge, storage


@pytest.fixture
def repo(tmp_path, monkeypatch):
    pytest.importorskip("elvoye")
    from elvoye.storage import ElvoyePaths, atomic_write_yaml

    monkeypatch.delenv("ELANTIO_ELVOYE_BIN", raising=False)
    for key in ("ACTOR", "SESSION", "CONTINUES", "RUNTIME", "ROLE"):
        monkeypatch.delenv(f"ELVOYE_{key}", raising=False)
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "commit", "--allow-empty", "-m", "initial")
    paths = ElvoyePaths.from_repo(tmp_path)
    atomic_write_yaml(paths.config_path, {
        "schema_version": 1, "repository": "example/project", "trusted_github_authors": {"coordinator": 42},
    })
    return tmp_path


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
         "-C", str(repo), *args], text=True, stderr=subprocess.PIPE,
    ).strip()


def _snapshot(repo, body="", *, wrapped=True, comments=None):
    issue = {"number": 9, "title": "Issue", "body": body, "user": {"login": "coordinator", "id": 42}}
    payload = {"issue": issue} if wrapped else issue
    path = repo / "issue.json"
    path.write_text(json.dumps({**payload, "comments": comments or []}), encoding="utf-8")
    return path


def _preview(repo, **kwargs):
    return bridge.send_elvoye_message(
        repo, actor="coordinator", issue_number=9, msg_type="task", body="Implement the change",
        to=["implementer"], dry_run=True, **kwargs,
    )


def _add_tasks(repo):
    from elvoye.identity import resolve_identity
    from elvoye.storage import ElvoyePaths
    from elvoye.tasks import add_task

    paths = ElvoyePaths.from_repo(repo)
    add_task(paths, title="Collaborate", identity=resolve_identity(paths, actor="implementer"), task_id="T-demo")
    storage.create_managed_project(repo, "demo")
    return storage.create_managed_task(repo, "demo", "build", title="Build")


def _cli(repo, *args, command=("comm",)):
    root = Path(__file__).resolve().parents[2]
    return subprocess.run(
        [sys.executable, "-m", "elantio", *command, *args, "--repo", str(repo), "--format", "json"],
        capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(root / "src"),
             "ELANTIO_HOME": str(repo / "launcher-home")},
    )


def test_real_backends_and_cli_subprocess(repo):
    python = bridge.detect_elvoye_backend()
    assert python["available"] and python["backend_kind"] == "python"
    assert python["protocol_version"] == python["schema_version"] == 1
    cli = [sys.executable, "-m", "elvoye.cli"]
    help_ = subprocess.run([*cli, "--help"], capture_output=True, check=True)
    assert b"inbox" in help_.stdout
    detected = bridge.detect_elvoye_backend(cli)
    assert detected["available"] and detected["backend_kind"] == "cli"
    assert detected["version"] == python["version"]
    identity = bridge.resolve_elvoye_identity(repo, actor="implementer", elvoye_cli=cli)
    assert identity["identity"]["actor"] == "implementer"
    assert identity["grants_engineering_authority"] is False
    unavailable = bridge.detect_elvoye_backend(repo / "missing-executable")
    assert not unavailable["available"] and unavailable["fallback"]


@pytest.mark.parametrize("failure", ["exit", "json", "timeout"])
def test_cli_inbox_failure_is_unavailable(repo, monkeypatch, failure):
    cli = [sys.executable, "-m", "elvoye.cli"]
    real_run = bridge._run

    def run(argv, **kwargs):
        if argv[-1] == "--version":
            return real_run(argv, **kwargs)
        assert "inbox" in argv and "--json" in argv
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "exit":
            return subprocess.CompletedProcess(argv, 4, "", '{"error": "remote unavailable"}')
        return subprocess.CompletedProcess(argv, 0, "invalid JSON", "")

    monkeypatch.setattr(bridge, "_run", run)
    report = bridge.query_elvoye_inbox(repo, actor="implementer", issue_number=9, elvoye_cli=cli)
    assert report["status"] == "query_failed"
    assert report["inbox_status"] == "unavailable" and report["can_fallback_to_tasks"] is False
    assert report["error"]


def test_routing_simulation_and_independent_sessions(repo):
    first = bridge.bind_elvoye_session(repo, actor="implementer", new_session=True)
    second = bridge.bind_elvoye_session(repo, actor="implementer", new_session=True, continue_previous=True)
    ephemeral = bridge.resolve_elvoye_identity(repo, actor="implementer")
    assert first["identity_is_routing_only"] is True
    assert second["identity"]["continues"] == first["identity"]["session"]
    assert len({item["identity"]["session"] for item in (first, second, ephemeral)}) == 3
    assert bridge.resolve_elvoye_identity(
        repo, actor="implementer", session=second["identity"]["session"],
    )["identity"]["session"] == second["identity"]["session"]
    message = _preview(repo, project_id="demo", engineering_task="build")
    assert message["status"] == "preview"
    read_only = ["Plain text", "```yaml\nschema_version: 1\nmessage_type: task\n```",
                 "```yaml\nschema_version: 2\nmessage_type: task\n```"]
    comments = [{"id": index, "body": body} for index, body in enumerate(read_only, 1)]
    snapshot = _snapshot(repo, message["body"], wrapped=False, comments=comments)
    report = bridge.query_elvoye_inbox(repo, actor="implementer", issue_json=snapshot)
    assert report["status"] == "ok" and report["simulated"] is True
    assert len(report["assignments"]) == 1
    parsed = report["assignments"][0]["parsed"]
    assert parsed["project_id"] is None and not parsed["extra"]
    assert "project_id:" in parsed["body"] and "engineering_task:" in parsed["body"]
    assert len(report["legacy_or_context_messages"]) == 3
    assert all(row["legacy_read_only"] and not row["actionable"] and not row["executable"]
               for row in report["legacy_or_context_messages"])
    assert not bridge.query_elvoye_inbox(repo, actor="reviewer", issue_json=snapshot)["assignments"]
    assert not bridge.query_elvoye_inbox(
        repo, actor="implementer", issue_json=snapshot, trusted_authors={"coordinator": 43},
    )["assignments"]


def test_issue_delivery_requires_authorization_and_candidate_membership(repo, monkeypatch):
    from elvoye.github import GitHubAdapter

    sent = []
    monkeypatch.setattr(GitHubAdapter, "_get_issue", lambda self, number: {"number": number})

    def post(self, *, issue_number, body):
        sent.append(body)
        return {"issue_number": issue_number, "comment_id": 1}

    monkeypatch.setattr(GitHubAdapter, "post_comment", post)
    options = dict(actor="coordinator", issue_number=9, body="Delivery")
    assert bridge.send_elvoye_message(repo, **options)["reason"] == "issue_delivery_not_authorized"
    good = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "other")
    _git(repo, "commit", "--allow-empty", "-m", "other")
    elsewhere = _git(repo, "rev-parse", "HEAD")
    for sha, branch in [("a" * 40, "main"), (good[:12], "main"), (elsewhere, "main"), (good, "missing")]:
        result = bridge.send_elvoye_message(repo, **options, authorized=True, candidate_commit=sha, branch=branch)
        assert result["reason"] == "candidate_branch_verification_failed"
    assert not sent
    result = bridge.send_elvoye_message(repo, **options, authorized=True, candidate_commit=good, branch="main")
    assert result["status"] == "sent" and len(sent) == 1


def test_task_link_only_records_ids(repo):
    task_dir = _add_tasks(repo)
    from elvoye.storage import ElvoyePaths
    from elvoye.tasks import get_task

    paths = ElvoyePaths.from_repo(repo)
    collaboration_before = get_task(paths, "T-demo")
    engineering_before = (task_dir / "state.json").read_bytes()
    options = dict(elvoye_task_id="T-demo", project_id="demo", task_id="build", issue_number=9)
    result = bridge.link_elvoye_task(repo, **options)
    assert result["sync_mode"] == "id_reference_only"
    assert result == bridge.link_elvoye_task(repo, **options)
    assert set(result["link"]) == {*options, "linked_at"}
    assert bridge.list_elvoye_task_links(repo)["links"] == [result["link"]]
    assert get_task(paths, "T-demo") == collaboration_before
    assert (task_dir / "state.json").read_bytes() == engineering_before


def test_lightning_start_issue_priority_failure_and_task_confirmation(repo, monkeypatch):
    from elvoye.errors import RemoteError
    from elvoye.github import GitHubAdapter

    def fail_fetch(*args, **kwargs):
        raise RemoteError("remote unavailable")

    def unexpected_tasks(*args, **kwargs):
        pytest.fail("Issue 优先时不应查询待办")

    with monkeypatch.context() as patch:
        patch.setattr(bridge, "_pending_tasks", unexpected_tasks)
        patch.setattr(bridge, "_pending_engineering_tasks", unexpected_tasks)
        patch.setattr(GitHubAdapter, "fetch_inbox", fail_fetch)
        message = _preview(repo)
        assigned = bridge.lightning_start(repo, actor="implementer", issue_json=_snapshot(repo, message["body"]))
        assert assigned["status"] == "issue_assigned" and assigned["fallback_to_tasks"] is False
        failed = bridge.lightning_start(repo, actor="implementer", issue_number=9)
        assert failed["status"] == "issue_query_failed" and failed["fallback_to_tasks"] is False
        assert failed["error"] == "remote unavailable"
        patch.setattr(GitHubAdapter, "fetch_inbox", lambda *a, **kw: {"entries": [], "issues": [], "has_more": True})
        assert bridge.lightning_start(repo, actor="implementer")["status"] == "issue_query_incomplete"
    _add_tasks(repo)
    pending = bridge.lightning_start(repo, actor="implementer", issue_json=_snapshot(repo))
    assert pending["status"] == "pending_tasks_confirm" and pending["requires_user_confirmation"] is True
    assert [task["task_id"] for task in pending["elvoye_tasks"]] == ["T-demo"]
    assert [task["task_id"] for task in pending["engineering_tasks"]] == ["build"]


def test_lightning_execute_reads_only_explicit_context(repo, monkeypatch):
    _add_tasks(repo)
    actual_query = bridge.query_elvoye_inbox
    queried = []

    def query(*args, **kwargs):
        queried.append(kwargs["issue_number"])
        return actual_query(*args, **kwargs)

    monkeypatch.setattr(bridge, "query_elvoye_inbox", query)
    general = bridge.lightning_execute(repo, actor="implementer", requirement="Explain the architecture")
    assert general["status"] == "ready" and queried == [] and "task_links" not in general
    scoped = bridge.lightning_execute(
        repo, actor="implementer", requirement="处理#9", issue_json=_snapshot(repo),
        elvoye_task_id="T-demo", project_id="demo", task_id="build",
    )
    assert scoped["status"] == "ready" and queried == [9]
    assert scoped["elvoye_task"]["meta"]["task_id"] == "T-demo"
    assert scoped["engineering_task"]["id"] == "build"


def test_comm_cli_smoke_and_exit_codes(repo):
    path = _snapshot(repo, _preview(repo)["body"])
    for args, field, value in [
        (["status"], "available", True),
        (["inbox", "--actor", "implementer", "--issue-json", str(path)], "simulated", True),
        (["lightning-start", "--actor", "implementer", "--issue-json", str(path)], "status", "issue_assigned"),
    ]:
        result = _cli(repo, *args)
        assert result.returncode == 0, result.stderr or result.stdout
        assert json.loads(result.stdout)[field] == value
    alias = _cli(repo, "--actor", "implementer", "--issue", "9", "--issue-json", str(path), command=("inbox",))
    assert alias.returncode == 0 and json.loads(alias.stdout)["assignments"]
    failed = _cli(repo, "inbox", "--issue-json", str(repo / "missing.json"))
    assert failed.returncode == 4 and json.loads(failed.stdout)["inbox_status"] == "unavailable"
    blocked = _cli(repo, "send", "--actor", "coordinator", "--issue", "9", "--body", "Delivery")
    assert blocked.returncode == 3 and json.loads(blocked.stdout)["reason"] == "issue_delivery_not_authorized"


def test_inbox_passes_local_tasks_to_prevent_duplicate_claim(repo):
    from elvoye.identity import Identity
    from elvoye.storage import ElvoyePaths
    from elvoye.tasks import add_task

    path = _snapshot(repo, _preview(repo)["body"])
    before = bridge.query_elvoye_inbox(repo, actor="implementer", issue_number=9, issue_json=path)
    assert before["status"] == "ok" and len(before["assignments"]) == 1
    anchor = before["assignments"][0]["anchor"]

    # 登记关联同一 source_anchor 的本地 Elvoye Task，验证 analyze_messages 继承防重复领取
    add_task(
        ElvoyePaths.from_repo(repo),
        title="Claimed Issue #9",
        identity=Identity(actor="implementer", runtime="test", role="executor", session="sess-test-1"),
        status="in_progress",
        source_anchors=[anchor],
    )
    after = bridge.query_elvoye_inbox(repo, actor="implementer", issue_number=9, issue_json=path)
    assert after["status"] == "ok"
    assert after["assignments"] == []
    assert after["messages"][0]["assignment_status"] == "claimed"
    assert after["messages"][0]["executable"] is False
