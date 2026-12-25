import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
import yaml

from elantio.core import installer, launcher, migration, paths, policy
from elantio.core.lifecycle import _git_run

SHA = "1" * 40
OLD_SHA = "2" * 40


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode())
    return path


def snapshot(root):
    return {p.relative_to(root).as_posix(): None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*")}


@pytest.fixture
def pool(tmp_path, monkeypatch):
    home = tmp_path / "Elantio home"
    home.mkdir()
    monkeypatch.setenv("ELANTIO_HOME", str(home))
    monkeypatch.delenv("ELANTIO_WORKSPACE", raising=False)
    monkeypatch.delenv("VERILANTERN_WORKSPACE", raising=False)
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as package:
        for relative in ("__main__.py", "cli.py", "core/launcher.py"):
            package.writestr("src/elantio/" + relative, "")
    release = {"software_version": "0.2.0-candidate", "commit_sha": SHA,
               "source_origin": installer.OFFICIAL_ORIGIN, "release_status": "candidate",
               "digest_sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    put(home, "trust.json", {"releases": [release]})
    launcher.update(from_source=archive)
    return home


def legacy_repo(tmp_path, *, candidate=False):
    repo = tmp_path / "设计工程 legacy project"
    repo.mkdir()
    assert _git_run(repo, "init", "-q")[0] == 0
    legacy = repo / ".verilantern"
    task = "managed/projects/dsp/tasks/fix-fir"
    for path, value in {
        "managed.yaml": {"schema_version": 1, "projects": {"dsp": "projects/dsp/project.yaml"}},
        "managed/projects/dsp/project.yaml": {"schema_version": 1, "id": "dsp", "vendor": "legacy"},
        f"{task}/task.yaml": {"schema_version": 1, "id": "fix-fir", "commit": OLD_SHA},
        f"{task}/state.json": {"state": "done", "vendor_state": {"approved": True}},
        f"{task}/evidence/receipt.json": {"tested_sha": OLD_SHA, "passed": True},
        f"{task}/evidence/audit.jsonl": b'{"event":"verified"}\n',
        "agents.yaml": {"schema_version": 1, "agents": {"worker": {"custom": "retained"}}},
        "local/policy.json": {
            "schema_version": 1,
            **policy.repo_identity_fingerprint(repo),
            "grants": {"force_push": False, "execution": True, "branch_publication": True},
            "audit_history": [{"operation": "grant", "actor": "maintainer"}],
        },
    }.items():
        put(legacy, path, value)
    put(repo, "src/fir.v", b"module fir; endmodule\n")
    put(repo, "README.md", b"Legacy project\r\n")
    put(repo, "verilantern.toml", b"version = 1\n\n[targets]\n")
    workspace = None
    if candidate:
        fingerprint = policy.repo_identity_fingerprint(repo)["repo_fingerprint"]
        workspace = tmp_path / "运行时 workspace"
        put(workspace, "workspace.yaml", {"schema_version": 1})
        put(workspace, "repo-binding.json", {"schema_version": 1, "repo_root": str(repo),
                                            "repo_fingerprint": fingerprint})
        put(legacy, "install.yaml", {"schema_version": 1, "source": {"commit": OLD_SHA},
                                     "custom": {"future": "preserved", "api_token": "private-example"}})
        put(legacy, "local/install.json", {"schema_version": 1, "repo_root": str(repo),
                                          "repo_fingerprint": fingerprint, "workspace_path": str(workspace),
                                          "vl_source_root": str(tmp_path / "removed source"),
                                          "custom_local": {"machine": "preserved"}})
        put(repo, "AGENTS.md", b"Custom prefix\r\n<!-- VERILANTERN:BOOTSTRAP:START -->\r\n"
            b"old bootstrap\r\n<!-- VERILANTERN:BOOTSTRAP:END -->\r\nCustom suffix\r\n")
        put(repo, ".gitignore", b"keep.me\n# >>> VERILANTERN:IGNORE:START >>>\n"
            b".verilantern/local/\n# <<< VERILANTERN:IGNORE:END <<<\n")
    return repo, workspace


def cli(repo, *args, code=0):
    source = Path(__file__).resolve().parents[2] / "src"
    output_format = ("--format", "json") if args[0] in launcher.MANAGEMENT else ()
    process = subprocess.run([sys.executable, "-m", "elantio", *args, *output_format],
                             cwd=repo, env={**os.environ, "PYTHONPATH": str(source), "PYTHONDONTWRITEBYTECODE": "1"},
                             capture_output=True, encoding="utf-8", timeout=30)
    assert process.returncode == code, (process.stdout, process.stderr)
    return json.loads(process.stdout)


@pytest.mark.parametrize("candidate", [False, True], ids=["electrix-early", "dsp-candidate"])
def test_lossless_cli_upgrade_and_rollback(tmp_path, pool, candidate):
    repo, workspace = legacy_repo(tmp_path, candidate=candidate)
    legacy = repo / ".verilantern"
    before = snapshot(repo)
    historical = snapshot(legacy)
    before_policy = policy.resolve_effective_policy(repo)
    assert before_policy["healthy"] and before_policy["effective_grants"]["execution"]
    external_before = snapshot(workspace) if workspace else None
    pool_before = snapshot(pool)
    assert cli(repo, "version")["schema_version"] == 1
    assert cli(repo, "versions")["kernels"][0]["verified"]
    assert cli(repo, "upgrade", "--dry-run", "--to-commit", SHA)["status"] == "planned"
    assert cli(repo, "upgrade", code=2)["status"] == "error"
    assert snapshot(repo) == before
    assert snapshot(pool) == pool_before
    assert not workspace or snapshot(workspace) == external_before

    result = cli(repo, "upgrade", "--confirm", "--to-version", "0.2.0-candidate")
    assert result["status"] == "upgraded"
    assert bool(result["diagnostics"]) == candidate
    current = repo / ".elantio"
    assert snapshot(legacy) == historical
    after = snapshot(current)
    for path, digest in historical.items():
        if path not in {"install.yaml", "local/install.json"}:
            assert after[path] == digest, path
    for business in ("src/fir.v", "README.md", "verilantern.toml"):
        assert snapshot(repo)[business] == before[business]
    after_policy = policy.resolve_effective_policy(repo)
    assert after_policy["healthy"]
    assert after_policy["effective_grants"] == before_policy["effective_grants"]
    active = cli(repo, "version")
    assert active["schema_version"] == 2 and active["kernel"]["commit_sha"] == SHA
    if candidate:
        assert b"Custom prefix\r\n" in (repo / "AGENTS.md").read_bytes()
        assert b"Custom suffix\r\n" in (repo / "AGENTS.md").read_bytes()
        pin = yaml.safe_load((current / "install.yaml").read_bytes())
        assert pin["custom"] == {"future": "preserved"}
        local = json.loads((current / "local/install.json").read_bytes())
        assert local["migration_private_install_history"][0]["custom"]["api_token"] == "private-example"
        assert installer.resolve_installed_workspace(repo) == str(workspace)
    assert cli(repo, "upgrade", "--confirm")["status"] == "unchanged"
    put(repo, "untracked user notes.txt", b"keep me")
    before_rollback = snapshot(repo)
    assert cli(repo, "rollback", "--dry-run")["status"] == "planned"
    assert snapshot(repo) == before_rollback
    restored = cli(repo, "rollback", "--confirm", "--migration-id", result["migration_id"])
    assert restored["status"] == "rolled_back"
    assert not current.exists()
    assert (repo / "untracked user notes.txt").read_bytes() == b"keep me"
    assert snapshot(legacy) == historical
    assert not workspace or snapshot(workspace) == external_before
    assert cli(repo, "version")["schema_version"] == 1


@pytest.mark.parametrize("kind", ["claim", "handoff", "worktree", "traversal", "conflict"])
def test_preflight_blocks_unsafe_upgrade(tmp_path, pool, kind):
    repo, _ = legacy_repo(tmp_path, candidate=kind == "worktree")
    if kind == "claim":
        put(repo, ".verilantern/local/claims/dsp/fix-fir.json", {"expires_at_epoch": time.time() + 3600})
    elif kind == "handoff":
        put(repo, ".verilantern/local/handoff/repo-issue-1.json",
            {"transactions": {"1": {"state": "claimed", "lease_expires_at": "2100-01-01T00:00:00Z"}}})
    elif kind == "worktree":
        put(repo, ".verilantern/local/install.json", {"repo_root": str(tmp_path / "different repo")})
    elif kind == "traversal":
        put(repo, ".verilantern/managed.yaml", {"schema_version": 1, "projects": {"dsp": "../project.yaml"}})
    else:
        put(repo, ".elantio/user-file", b"already present")
    before = snapshot(repo)
    assert cli(repo, "upgrade", "--dry-run", code=2)["status"] == "error"
    assert snapshot(repo) == before


def test_symlink_or_junction_is_rejected(tmp_path, pool):
    repo, _ = legacy_repo(tmp_path)
    destination = tmp_path / "outside"
    destination.mkdir()
    link = repo / ".verilantern" / "linked directory"
    if os.name == "nt":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(destination)], capture_output=True)
        if result.returncode:
            pytest.skip("Junction creation is unavailable")
    else:
        link.symlink_to(destination, target_is_directory=True)
    assert cli(repo, "upgrade", "--dry-run", code=2)["status"] == "error"
    assert not (repo / ".elantio").exists()


def test_failed_transaction_and_user_additions(tmp_path, pool):
    repo, _ = legacy_repo(tmp_path)
    legacy = snapshot(repo / ".verilantern")

    def interrupt(event, path):
        if path.name == "managed.yaml":
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        migration.upgrade(repo, confirm=True, fault_hook=interrupt)
    assert not (repo / ".elantio").exists()
    assert not (repo / "AGENTS.md").exists()
    assert snapshot(repo / ".verilantern") == legacy
    migration.upgrade(repo, confirm=True)
    put(repo, ".elantio/user notes.md", b"new")
    private = ".elantio/local/user-notes.txt"
    put(repo, private, b"private")
    put(repo, ".elantio/agents.yaml", b"user-edited")
    rolled_back = migration.rollback(repo, confirm=True)
    assert rolled_back["preserved_modified_files"] == [".elantio/agents.yaml"]
    assert rolled_back["remaining_current_metadata"]
    assert (repo / ".elantio/user notes.md").read_bytes() == b"new"
    assert (repo / ".elantio/agents.yaml").read_bytes() == b"user-edited"
    assert not (repo / ".elantio/install.yaml").exists()
    assert paths.metadata_dir(repo) == ".verilantern"
    assert policy.resolve_effective_policy(repo)["effective_grants"]["execution"]
    assert (repo / private).read_bytes() == b"private"
    assert _git_run(repo, "check-ignore", "--quiet", "--", private)[0] == 0


def test_rollback_without_legacy_pin_preserves_metadata_authority(tmp_path, pool):
    repo, _ = legacy_repo(tmp_path)
    assert not (repo / ".verilantern/install.yaml").exists()
    assert cli(repo, "upgrade", "--confirm")["status"] == "upgraded"
    edited = put(repo, ".elantio/managed.yaml", {"schema_version": 1, "projects": {}})
    assert cli(repo, "rollback", "--confirm")["preserved_modified_files"] == [".elantio/managed.yaml"]
    assert edited.is_file()
    assert not (repo / ".elantio/install.yaml").exists()
    assert not (repo / ".elantio/local/migration-backups").exists()
    assert paths.metadata_dir(repo) == ".verilantern"
    version = cli(repo, "version")
    assert version["schema_version"] == 1 and version["kernel"] is None
    status = cli(repo, "status", code=3)
    assert [item["id"] for item in status["projects"]] == ["dsp"]
    assert paths.MIGRATION_NOTICE in status.values()


def test_interrupted_process_recovers_from_durable_journal(tmp_path, pool):
    repo, _ = legacy_repo(tmp_path)
    before = snapshot(repo / ".verilantern")
    source = Path(__file__).resolve().parents[2] / "src"
    process = subprocess.run([sys.executable, "-c", """
import os
from pathlib import Path
from elantio.core.migration import upgrade

def stop(event, path):
    if path.name == "managed.yaml":
        os._exit(42)

upgrade(Path.cwd(), confirm=True, fault_hook=stop)
"""], cwd=repo, env={**os.environ, "PYTHONPATH": str(source)}, timeout=30)
    assert process.returncode == 42
    assert len(list((repo / ".elantio/local/migration-backups").glob("*/journal.json"))) == 1
    assert cli(repo, "upgrade", "--confirm", code=2)["status"] == "error"
    assert cli(repo, "rollback", "--confirm")["status"] == "rolled_back"
    assert not (repo / ".elantio").exists()
    assert snapshot(repo / ".verilantern") == before


@pytest.mark.parametrize("location", ["index", "head", "other-head-file", "invalid-policy"])
def test_rejects_untrusted_legacy_local_metadata(tmp_path, pool, location):
    repo, _ = legacy_repo(tmp_path)
    relative = ".verilantern/local/policy.json"
    if location == "invalid-policy":
        put(repo, relative, {"schema_version": 1, "grants": {"execution": True}})
    else:
        if location == "other-head-file":
            relative = ".verilantern/local/authorization/other.json"
            put(repo, relative, {"authorization": True})
        assert _git_run(repo, "add", "-f", "--", relative)[0] == 0
        if location != "index":
            assert _git_run(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "-c", "commit.gpgsign=false", "commit", "-qm", "legacy local data")[0] == 0
            assert _git_run(repo, "rm", "--cached", "--", relative)[0] == 0
    with pytest.raises(ValueError, match="legacy local"):
        migration.upgrade(repo, confirm=True)
    assert not (repo / ".elantio").exists()
    assert (repo / relative).is_file()


def test_claim_cannot_start_during_upgrade(tmp_path, pool, monkeypatch):
    from elantio.core import scheduler, storage

    repo, _ = legacy_repo(tmp_path)
    lock_path = installer.migration_lock_path(repo)
    original_lock = storage.file_lock_retry

    def immediate_lock(path, **kwargs):
        return original_lock(path, **({"timeout": 0} if path == lock_path else kwargs))

    monkeypatch.setattr(storage, "file_lock_retry", immediate_lock)

    def check_claim(event, path):
        if path.name == "managed.yaml":
            with pytest.raises(ValueError, match="verilantern-bootstrap.lock"):
                scheduler.claim_task(repo, "dsp", "fix-fir", owner_id="worker", authorized=True)
            assert not (repo / ".elantio/local/claims").exists()

    assert migration.upgrade(repo, confirm=True, fault_hook=check_claim)["status"] == "upgraded"
