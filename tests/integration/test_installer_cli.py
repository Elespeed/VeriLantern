import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from verilantern.core.installer import OFFICIAL_REPOSITORY, REQUIRED


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Test",
         "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
        timeout=30,
    ).strip()


def snapshot(root, *, include_git=False):
    return {
        p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in root.rglob("*") if include_git or ".git" not in p.relative_to(root).parts
    }


@pytest.fixture
def cli(tmp_path):
    original = Path(__file__).resolve().parents[2]
    checkout = tmp_path / "clean VeriLantern checkout"
    checkout.mkdir()
    for directory in ("src", "skills"):
        shutil.copytree(original / directory, checkout / directory,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    for relative in (*REQUIRED, "pyproject.toml"):
        if relative.startswith("skills/"):
            continue
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original / relative, target)
    git(checkout, "init", "-q")
    git(checkout, "add", ".")
    git(checkout, "commit", "-qm", "clean source checkout")
    git(checkout, "remote", "add", "origin", f"{OFFICIAL_REPOSITORY}.git")
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == b""

    repo = tmp_path / "fresh software repo 工程"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "README.md").write_bytes(b"# Software\r\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "software base")
    workspace = tmp_path / "runtime workspace"
    env = {**os.environ, "PYTHONPATH": str(checkout / "src"),
           "PYTHONDONTWRITEBYTECODE": "1",
           "VERILANTERN_WORKSPACE": str(workspace)}

    env.pop("PYTHONIOENCODING", None)
    env["PYTHONUTF8"] = "0"

    def invoke(*args, code=0, stdin=None, argparse_error=False, installed_workspace=False, raw=False):
        invocation_env = env.copy()
        if installed_workspace:
            invocation_env.pop("VERILANTERN_WORKSPACE")
        process = subprocess.run(
            [sys.executable, "-m", "verilantern", *map(str, args)],
            cwd=repo, env=invocation_env, input=stdin, capture_output=True,
            text=True, encoding="utf-8", timeout=45,
        )
        assert process.returncode in ({0, 3} if code is None else {code}), (process.args, process.stderr, process.stdout)
        if argparse_error:
            assert "invalid choice" in process.stderr
            assert not process.stdout
            return None
        return process.stdout if raw else json.loads(process.stdout)

    return repo, workspace, checkout, invoke


def test_install_subprocess_end_to_end(cli):
    repo, workspace, checkout, invoke = cli
    args = ("install", "--repo", repo, "--profile", "software")
    before = snapshot(repo, include_git=True)
    planned = invoke(*args, "--dry-run")
    assert planned["ready"] is True
    assert planned["operations"]
    assert planned["source"]["cli_colocated"] is True
    assert snapshot(repo, include_git=True) == before
    assert not workspace.exists()
    assert not Path(planned["workspace"]).exists()

    installed = invoke(*args, "--workspace", workspace)
    assert installed["ready"] is True
    assert Path(installed["source"]["source_root"]) == checkout
    assert installed["source"]["commit"] == git(checkout, "rev-parse", "HEAD").decode()
    checked = invoke("install", "--repo", repo, "--check")
    assert checked["healthy"] is True
    check_text = invoke("install", "--repo", repo, "--check", "--format", "text", raw=True)
    assert "VeriLantern check · 就绪" in check_text
    assert f"Skills {checkout / 'skills'}" in check_text
    assert installed["source"]["commit"] in check_text
    state = snapshot(repo), snapshot(workspace)
    second = invoke(*args, "--workspace", workspace)
    assert second["ready"] is True
    assert all(op["action"] == "unchanged" for op in second["operations"])
    assert (snapshot(repo), snapshot(workspace)) == state
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == b""

    project = installed["root_project"]
    status = invoke("status", repo, installed_workspace=True)
    assert Path(status["runtime_workspace"]["workspace"]) == workspace
    assert project in {entry["id"] for entry in status["projects"]}
    invoke("status", repo, "--write", installed_workspace=True)
    assert invoke("doctor", repo, installed_workspace=True)["status"] == "ready"
    prompt = "Recover the software task using its original prompt."
    invoke("task", "create", project, "recovery", "--repo", repo, "--prompt-file", "-", stdin=prompt)
    context = invoke("task", "context", project, "recovery", "--repo", repo, "--format", "json")
    assert context["task"]["prompt"].strip() == prompt


def test_doctor_is_ready_immediately_after_install(cli):
    repo, workspace, _, invoke = cli
    invoke("install", "--repo", repo, "--profile", "software", "--workspace", workspace)
    result = invoke("doctor", repo, installed_workspace=True)
    assert result["status"] == "ready"
    assert result["installation_health"]["healthy"] is True
    assert result["execution_readiness"] == {
        "ready": False, "status": "blocked", "effective_execution_grant": False,
        "blocking_reasons": ["execution_not_authorized"],
    }


def test_legacy_init_repo(cli):
    repo, workspace, _, invoke = cli
    result = invoke("init", "--repo", repo)
    assert Path(result["managed"]) == repo / ".verilantern/managed"
    assert (repo / ".verilantern/managed.yaml").is_file()
    assert not (repo / ".verilantern/install.yaml").exists()
    assert not workspace.exists()


@pytest.mark.parametrize(("condition", "exit_code", "reason"), [
    ("missing-install", 1, "missing_install_metadata"),
    ("invalid-profile", 2, None),
    ("non-git", 2, "not_git_root"),
    ("incompatible-flags", 2, "invalid_arguments"),
    ("dirty-source", 3, "dirty_vl_source"),
    ("version-conflict", 3, "version_conflict"),
])
def test_install_subprocess_exit_codes(cli, condition, exit_code, reason):
    repo, workspace, checkout, invoke = cli
    args = ["install", "--repo", repo]
    if condition == "missing-install":
        args += ["--check"]
    elif condition == "invalid-profile":
        args += ["--profile", "unknown"]
    elif condition == "non-git":
        target = repo.parent / "not a repository"
        target.mkdir()
        args = ["install", "--repo", target]
    elif condition == "incompatible-flags":
        args += ["--check", "--dry-run"]
    elif condition == "dirty-source":
        (checkout / "changed.txt").write_bytes(b"untracked change")
    elif condition == "version-conflict":
        invoke(*args, "--workspace", workspace)
        git(checkout, "commit", "--allow-empty", "-qm", "next revision")
        args += ["--adopt"]
    before = snapshot(repo, include_git=True), snapshot(workspace)
    result = invoke(*args, code=exit_code, argparse_error=reason is None)
    if reason:
        assert result["exit_code"] == exit_code
        assert result["ready"] is False
        assert [item["code"] for item in result["conflicts"]] == [reason]
    assert (snapshot(repo, include_git=True), snapshot(workspace)) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows pipe encoding regression")
def test_windows_pinned_cli_utf8_without_pythonioencoding(cli):
    repo, workspace, checkout, invoke = cli
    installed = invoke("install", "--repo", repo, "--profile", "software", "--workspace", workspace)
    project = installed["root_project"]
    invoke("task", "create", project, "encoding", "--repo", repo,
           "--title", "中文任务", "--prompt-file", "-", stdin="Test UTF-8.")
    local = json.loads((repo / ".verilantern/local/install.json").read_bytes())
    assert local["cli_entrypoint_kind"] == "console_script"
    assert local["cli_invocation"] == [local["vl_cli_executable"]]
    assert Path(local["python_executable"]) == Path(sys.executable)
    env = {**os.environ, "PYTHONPATH": str(checkout / "src"), "PYTHONUTF8": "0",
           "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONIOENCODING", None)
    for command, expected in (("status", "中文任务"), ("doctor", "工程")):
        process = subprocess.run([*local["cli_invocation"], command, str(repo)],
                                 cwd=repo, env=env, capture_output=True, timeout=45)
        assert process.returncode in (0, 3), process.stderr
        output = process.stdout.decode("utf-8")
        assert expected in output
        assert isinstance(json.loads(output), dict)
