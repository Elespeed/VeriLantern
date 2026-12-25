
import json
import os
import sys
from pathlib import Path

import pytest

from elantio import cli, runner
from elantio.core import host_exec as host


@pytest.mark.parametrize(("target", "system", "resolved"), [
    ("native", "windows", "windows"), ("native", "linux", "linux"),
    ("windows", "windows", "windows"), ("linux", "linux", "linux"),
    ("wsl", "windows", "wsl"),
])
def test_resolve(target, system, resolved):
    assert host.resolve_target(target, system) == resolved


@pytest.mark.parametrize(("target", "system", "reason"), [
    ("linux", "windows", "explicit 'wsl'"),
    ("windows", "linux", "unavailable"),
    ("wsl", "linux", "unavailable"),
    ("elsewhere", "windows", "Unknown"),
])
def test_incompatible_target(target, system, reason):
    with pytest.raises(ValueError, match=reason):
        host.resolve_target(target, system)


def test_path_round_trip():
    windows = r"D:\工程 文件\测试"
    assert host.windows_to_wsl(windows) == "/mnt/d/工程 文件/测试"
    assert host.wsl_to_windows("/mnt/d/工程 文件/测试") == windows
    with pytest.raises(ValueError, match="drive path"):
        host.windows_to_wsl(r"\\server\share\project")
    with pytest.raises(ValueError):
        host.wsl_to_windows("/mnt/d/../escape")


def test_workspace_blocks_outside_cwd_and_invalid_gitdir(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    command = [sys.executable, "-c", "raise AssertionError('launched')"]
    outcome = host.run_host_command(command, cwd=tmp_path, repo_root=root)
    assert outcome.status == "blocked"
    assert "outside repository root" in outcome.block_reason
    (root / ".git").write_text("gitdir: /mnt/z/missing/worktrees/test\n", encoding="utf-8")
    outcome = host.run_host_command(command, cwd=root, repo_root=root)
    assert outcome.status == "blocked"
    assert "worktree pointer" in outcome.block_reason


def test_native_command_and_missing_tool(tmp_path):
    result = host.run_host_command(
        [sys.executable, "-c", "import sys; print(sys.argv[1]); print('err', file=sys.stderr)", "hello & bye"],
        cwd=tmp_path, target="native",
    )
    assert result.status == "ok"
    assert result.target_resolved == ("windows" if os.name == "nt" else "linux")
    assert result.returncode == 0
    assert result.stdout.strip() == "hello & bye"
    assert result.stderr.strip() == "err"
    assert host.probe_host_tool(sys.executable)
    name = "missing-t04-tool-13b26fd"
    assert not host.probe_host_tool(name)
    assert host.run_host_command([name], cwd=tmp_path).status == "blocked"


def test_timeout(tmp_path):
    result = host.run_host_command(
        [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
        cwd=tmp_path, timeout_s=1,
    )
    assert result.status == "timeout"
    assert result.timed_out and not result.cancelled
    assert result.stdout.strip() == "started"


def test_explicit_environment_boundary(monkeypatch):
    monkeypatch.setenv("WSLENV", "T04_SECRET/u")
    monkeypatch.setenv("T04_SECRET", "inherited")
    env = host._wsl_env({"T04_ARGUMENT": "abc & xyz"})
    assert env["WSLENV"] == "T04_ARGUMENT/u"
    assert "T04_SECRET" not in env
    with pytest.raises(ValueError):
        host._wsl_env({"BAD/u": "value"})


def test_real_wsl_or_blocked(tmp_path, monkeypatch):
    availability = host.detect_wsl_availability()
    cwd = tmp_path / "中文 space"
    cwd.mkdir()
    monkeypatch.setenv("WSLENV", "T04_SECRET/u")
    monkeypatch.setenv("T04_SECRET", "inherited")
    token = '中文 space; $(echo injected) & "literal"'
    command = ["python3", "-c",
               "import json, os, sys; print(json.dumps([os.getcwd(), sys.argv[1], "
               "os.getenv('T04_ARGUMENT'), os.getenv('T04_SECRET')]))", token]
    result = host.run_host_command(command, cwd=cwd, target="wsl", repo_root=tmp_path,
                                   wsl_distro=availability.default_distro,
                                   env={"T04_ARGUMENT": "value with spaces"}, timeout_s=30)
    if not availability.available:
        assert result.status == "blocked"
        assert result.block_reason
        print(f"Real WSL unavailable. Verified blocked: {result.block_reason}")
        return
    assert result.status == "ok", result
    assert json.loads(result.stdout) == [host.windows_to_wsl(cwd), token, "value with spaces", None]
    assert host.probe_host_tool("python3", target="wsl")
    missing = "missing-t04-tool-13b26fd"
    assert not host.probe_host_tool(missing, target="wsl")
    blocked = host.run_host_command([missing], cwd=cwd, target="wsl")
    assert blocked.status == "blocked"
    assert "Executable unavailable in WSL" in blocked.block_reason
    assert not host.detect_wsl_availability("missing-t04-distro-13b26fd").available
    print(f"Real WSL executed successfully in {availability.default_distro}")


@pytest.mark.parametrize(("config_options", "cli_options", "target", "distro"), [
    ("", [], "native", None),
    ('execution_target = "wsl"\nwsl_distro = "Debian"\n', [], "wsl", "Debian"),
    ('execution_target = "windows"\nwsl_distro = "Debian"\n',
     ["--execution-target", "wsl", "--wsl-distro", "Ubuntu"], "wsl", "Ubuntu"),
])
def test_cli_records_execution_target(tmp_path, monkeypatch, capsys, config_options, cli_options, target, distro):
    config = tmp_path / "elantio.toml"
    config.write_text('version = 1\n[targets.check]\nmode = "lint"\nsources = ["test.sv"]\n'
                      + config_options, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["elantio", "run", "check", "--config", str(config),
                                    "--output-root", str(tmp_path / "runs"), *cli_options])

    def fake_run(config_target, run_dir, executable, evidence, deadline, cancelled, **options):
        assert options == {"execution_target": target, "wsl_distro": distro}
        evidence.update(status="pass", phase="complete", reason=None)

    monkeypatch.setattr(runner, "_version", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "_run", fake_run)
    assert cli.main() == 0
    result_path = Path(json.loads(capsys.readouterr().out)["result"])
    evidence = json.loads(result_path.read_text(encoding="utf-8"))
    assert evidence["execution_target"] == target
    assert evidence["wsl_distro"] == distro
