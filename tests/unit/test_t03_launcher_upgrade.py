import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from elantio.core import launcher

COMMIT = "1" * 40
VERSION = "0.2.0-candidate"


def bundle(home, *, extra=None, with_launcher=False):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        if with_launcher:
            source = Path(__file__).resolve().parents[2] / "src/elantio"
            for path in source.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    archive.write(path, "src/elantio/" + path.relative_to(source).as_posix())
        else:
            for name in ("__main__.py", "cli.py", "core/launcher.py"):
                archive.writestr("src/elantio/" + name, "")
        if extra:
            archive.writestr(*extra)
    data = payload.getvalue()
    record = {
        "software_version": VERSION, "commit_sha": COMMIT,
        "source_origin": "https://github.com/Elespeed/Elantio",
        "digest_sha256": hashlib.sha256(data).hexdigest(), "release_status": "candidate",
    }
    home.mkdir(exist_ok=True)
    source = home.parent / "release.zip"
    source.write_bytes(data)
    return source, record


def trust(home, *records):
    (home / "trust.json").write_text(json.dumps({"releases": records}), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "shared home"
    monkeypatch.setenv("ELANTIO_HOME", str(home))
    return home


def test_trusted_kernel_and_project_pin(home, tmp_path):
    source, release = bundle(home)
    with pytest.raises(ValueError, match="trusted release"):
        launcher.update(from_source=source)
    trust(home, {**release, "source_origin": "https://github.com/untrusted/Elantio"})
    with pytest.raises(ValueError, match="untrusted"):
        launcher.update(from_source=source)
    trust(home, release)
    assert launcher.check_updates()["available"] == [release]
    assert launcher.check_updates()["cached"] is True
    installed = launcher.update(from_source=source)
    assert Path(installed["shim"]).is_file()
    assert launcher.update(from_source=source)["kernel"] == installed["kernel"]
    assert launcher.check_updates()["available"] == []

    repo = tmp_path / "工程 project"
    meta = repo / ".elantio"
    meta.mkdir(parents=True)
    pin = meta / "install.yaml"
    for key, wrong in (("digest_sha256", "0" * 64), ("commit_sha", "0" * 40),
                       ("software_version", "9.0.0")):
        pin.write_text(json.dumps({**release, key: wrong}), encoding="utf-8")
        with pytest.raises(ValueError, match="missing or ambiguous"):
            launcher.resolve_project_kernel(repo)
    pin.write_text(json.dumps(release), encoding="utf-8")
    root = launcher.resolve_project_kernel(repo)
    (root / "src/elantio/cli.py").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="digest differs"):
        launcher.resolve_project_kernel(repo)
    assert launcher.versions()[0]["verified"] is False


def test_release_download_digest_and_offline(home, monkeypatch):
    _, release = bundle(home)
    trust(home, {**release, "default": True, "url": "https://releases.example/elantio.zip"})
    monkeypatch.setattr(launcher, "_download", lambda url: b"wrong")
    with pytest.raises(ValueError, match="digest mismatch"):
        launcher.update()

    def offline(url):
        raise OSError("offline")

    monkeypatch.setattr(launcher, "_download", offline)
    assert launcher.update()["status"] == "offline"
    assert launcher.check_updates()["status"] == "checked"


@pytest.mark.parametrize("name", ["../outside", "src/../../outside", "x:stream", "CON"])
def test_archive_traversal_is_rejected(home, name):
    source, release = bundle(home, extra=(name, "unsafe"))
    trust(home, release)
    with pytest.raises(ValueError):
        launcher.update(from_source=source)
    assert launcher.versions() == []


def test_failed_launcher_self_update_keeps_registry(home, monkeypatch):
    source, release = bundle(home)
    trust(home, release)
    launcher.update(from_source=source)
    before = (home / "registry.json").read_bytes()
    trust(home, {**release, "launcher": True})
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1))
    with pytest.raises(ValueError, match="startup validation failed"):
        launcher.update(from_source=source)
    assert (home / "registry.json").read_bytes() == before


def test_launcher_shim_dispatches_verified_kernel(home, tmp_path):
    source, release = bundle(home, with_launcher=True)
    trust(home, {**release, "launcher": True})
    shim = Path(launcher.update(from_source=source)["shim"])
    process = subprocess.run([str(shim), "version", "--format", "json"], cwd=tmp_path,
                             capture_output=True, encoding="utf-8", timeout=30)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["launcher_version"] == VERSION


def test_pinned_remote_index_ttl_and_offline_cache(home, monkeypatch):
    _, release = bundle(home)
    index = json.dumps({"releases": [release]}).encode()
    (home / "trust.json").write_text(json.dumps({"index": {
        "url": "https://releases.example/index.json", "digest_sha256": hashlib.sha256(index).hexdigest(),
    }}), encoding="utf-8")
    calls = []

    def online(url):
        calls.append(url)
        return index

    monkeypatch.setattr(launcher, "_download", online)
    assert launcher.check_updates()["available"] == [release]
    assert launcher.check_updates()["cached"]
    assert len(calls) == 1

    def offline(url):
        raise OSError("offline")

    monkeypatch.setattr(launcher, "_download", offline)
    result = launcher.check_updates(ttl=0)
    assert result["available"] == [release]
    assert "offline" in result["diagnostic"]
    monkeypatch.setattr(launcher, "_download", lambda url: b"unexpected")
    with pytest.raises(ValueError, match="index digest mismatch"):
        launcher.check_updates(ttl=0)


def test_shim_install_dispatch_upgrade_and_check(home, tmp_path):
    from elantio.core import installer
    from test_installer import init_repo

    first, initial = bundle(home, with_launcher=True)
    trust(home, {**initial, "launcher": True})
    shim = Path(launcher.update(from_source=first)["shim"])
    repo = init_repo(tmp_path / "fresh")

    def cli(*args, cwd=repo):
        process = subprocess.run([str(shim), *args, "--format", "json"], cwd=cwd,
                                 capture_output=True, encoding="utf-8", timeout=30)
        assert process.returncode == 0, (process.stdout, process.stderr)
        return json.loads(process.stdout)

    assert cli("install", "--repo", str(repo), cwd=tmp_path)["ready"]
    assert cli("version")["schema_version"] == 2
    assert (launcher.resolve_project_kernel(repo) / "src/elantio/cli.py").is_file()
    assert cli("install", "--check")["cli_entrypoint"]["cli_entrypoint_kind"] == "global_shim"

    second, release = bundle(home, with_launcher=True, extra=("revision.txt", "second"))
    release.update(commit_sha="e" * 40, software_version="0.2.1-candidate")
    trust(home, {**initial, "launcher": True}, release)
    cli("update", "--from-source", str(second))
    cli("upgrade", "--confirm", "--to-commit", release["commit_sha"])
    assert cli("version")["kernel"]["commit_sha"] == release["commit_sha"]
    record = json.loads((repo / installer.LOCAL).read_bytes())
    assert record["cli_invocation"] == [str(shim)]
    checked = cli("install", f"--repo={repo}", "--check", cwd=tmp_path)
    assert checked["healthy"] and checked["source"]["commit"] == release["commit_sha"]
