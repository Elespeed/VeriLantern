import json
import os
from pathlib import Path
import subprocess
import sys

import elantio
import pytest

from elantio.config import tomllib
from elantio.core import installer, paths, policy, review_protocol, storage

from test_installer import git, init_repo, setup, snapshot


REPO = Path(__file__).resolve().parents[2]


def cli(repo, *args):
    return subprocess.run(
        [sys.executable, "-m", "elantio", *args],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(REPO / "src")},
        capture_output=True, encoding="utf-8", timeout=30,
    )


def test_package_and_official_skills():
    assert elantio.__file__
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "elantio"
    assert project["scripts"] == {"elantio": "elantio.core.launcher:dispatch"}
    executable = REPO / ".venv" / ("Scripts/elantio.exe" if os.name == "nt" else "bin/elantio")
    command = [str(executable)] if executable.is_file() else [sys.executable, "-m", "elantio"]
    result = subprocess.run([*command, "--help"], env={**os.environ, "PYTHONPATH": str(REPO / "src")},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("usage: elantio")
    skills = {"elantio", "elantio-debug", "elantio-engineering", "elantio-ic", "elantio-software"}
    assert {relative.split("/")[1] for relative in installer.REQUIRED if relative.startswith("skills/")} == skills
    assert all((REPO / relative).is_file() for relative in installer.REQUIRED)
    for skill in skills:
        assert f"name: {skill}\n" in (REPO / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("marker", ["BEGIN", "START"])
def test_fresh_install_replaces_legacy_bootstrap(setup, marker):
    repo, _, _, install = setup
    (repo / "AGENTS.md").write_text(
        f"# Local instructions\n<!-- VERILANTERN:BOOTSTRAP:{marker} -->\nold\n"
        "<!-- VERILANTERN:BOOTSTRAP:END -->\n# Footer\n", encoding="utf-8",
    )
    result = install()
    assert result["exit_code"] == 0, result
    assert result["source"]["origin_kind"] == "canonical"
    assert (repo / paths.CONFIG_FILE).read_bytes() == paths.DEFAULT_CONFIG
    record = storage.read_doc(repo / installer.LOCAL)
    assert "elantio_cli_executable" in record
    agents = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert "ELANTIO:BOOTSTRAP:BEGIN" in agents
    assert "ELANTIO:BOOTSTRAP:END" in agents
    assert "VERILANTERN:BOOTSTRAP" not in agents
    assert agents.startswith("# Local instructions") and agents.endswith("# Footer\n")


def test_init_and_legacy_cli_reads_preserve_authorization(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "target")
    git(repo, "remote", "add", "origin", installer.OFFICIAL_ORIGIN)
    result = cli(repo, "init", "--repo", str(repo))
    assert result.returncode == 0, result.stderr
    assert (repo / paths.CONFIG_FILE).read_bytes() == paths.DEFAULT_CONFIG
    assert "ELANTIO:BOOTSTRAP:BEGIN" in (repo / "AGENTS.md").read_text(encoding="utf-8")
    storage.create_managed_project(repo, "original-id")
    storage.create_managed_task(repo, "original-id", "historical-task", title="Historical task")
    primary = repo / paths.METADATA_DIR
    (primary / "agents.yaml").write_text(
        "schema_version: 1\nagents:\n  bob:\n    roles: [reviewer]\n", encoding="utf-8",
    )
    policy.grant_trusted_policy(repo, grants={"execution": True}, actor="owner", reason="existing authorization")
    trusted = primary / "local/policy.json"
    original = storage.read_doc(trusted)
    storage.write_doc(trusted, {**original, "custom_field": {"keep": 42}})
    fixture = tmp_path / "issue.json"
    fixture.write_text(json.dumps({
        "issue": {"number": 5, "title": "Pending", "state": "open", "body": ""},
        "comments": [],
    }), encoding="utf-8")
    monkeypatch.delenv("ELANTIO_AGENT", raising=False)
    for old_layout in (False, True):
        if old_layout:
            primary.rename(repo / paths.LEGACY_METADATA_DIR)
            monkeypatch.setenv("VERILANTERN_AGENT", "bob")
        else:
            monkeypatch.setenv("ELANTIO_AGENT", "bob")
        before = snapshot(repo)
        status = cli(repo, "status", str(repo))
        assert status.returncode == 0, status.stderr
        data = json.loads(status.stdout)
        assert data["projects"][0]["id"] == "original-id"
        assert data["tasks"][0]["task"] == "historical-task"
        doctor = cli(repo, "doctor", str(repo))
        assert doctor.returncode == 3 and json.loads(doctor.stdout)["policy"]["effective_grants"]["execution"]
        shown = cli(repo, "policy", "show", "--format", "json")
        assert shown.returncode == 0, shown.stderr
        assert json.loads(shown.stdout)["effective_grants"]["execution"]
        inbox = cli(repo, "inbox", "--issue", "5", "--issue-json", str(fixture), "--format", "json")
        assert inbox.returncode == 0, inbox.stderr
        if old_layout:
            for response in (status, doctor, shown, inbox):
                assert paths.MIGRATION_NOTICE in response.stdout
            for args in (("init", "--repo", str(repo)), ("status", str(repo), "--write"),
                         ("policy", "revoke", "--actor", "owner", "--reason", "test")):
                response = cli(repo, *args)
                assert response.returncode != 0
                assert paths.MIGRATION_NOTICE in response.stderr
            assert installer.run_install(repo)["conflicts"][0]["code"] == "legacy_metadata_requires_migration"
        else:
            monkeypatch.delenv("ELANTIO_AGENT")
        history = review_protocol.read_review_history(repo, "original-id", "historical-task")
        assert history["events"] == []
        assert snapshot(repo) == before


def test_config_and_environment_discovery_precedence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for prefix in (paths.ENV_PREFIX, paths.LEGACY_ENV_PREFIX):
        monkeypatch.delenv(prefix + "CONFIG", raising=False)
    Path(paths.LEGACY_CONFIG_FILE).write_bytes(paths.DEFAULT_CONFIG)
    assert paths.config_path() == Path(paths.LEGACY_CONFIG_FILE)
    Path(paths.CONFIG_FILE).write_bytes(paths.DEFAULT_CONFIG)
    assert paths.config_path() == Path(paths.CONFIG_FILE)
    monkeypatch.setenv("VERILANTERN_CONFIG", "legacy-override.toml")
    assert paths.environment("ELANTIO_CONFIG") is None
    assert paths.environment("ELANTIO_CONFIG", legacy_read=True) == "legacy-override.toml"
    monkeypatch.setenv("ELANTIO_CONFIG", "primary-override.toml")
    assert paths.config_path() == Path("primary-override.toml")
    assert paths.config_path(Path("explicit.toml")) == Path("explicit.toml")
