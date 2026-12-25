import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from elantio.core import launcher

COMMIT = "1" * 40
VERSION = "0.2.0-candidate"


def bundle(home, *, extra=None, with_launcher=False, marker=None):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        if with_launcher:
            source = Path(__file__).resolve().parents[2] / "src/elantio"
            for path in source.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    name = "src/elantio/" + path.relative_to(source).as_posix()
                    if marker and name == "src/elantio/cli.py":
                        code = path.read_text(encoding="utf-8").replace(
                            "def main() -> int:\n",
                            f"def main() -> int:\n"
                            f"    print({marker!r}, os.environ.get('_ELANTIO_DISPATCHED'), file=sys.stderr)\n",
                        )
                        archive.writestr(name, code)
                    else:
                        archive.write(path, name)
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
    source = home.parent / (f"{marker}.zip" if marker else "release.zip")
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
    assert launcher.check_updates()["guidance"][0].startswith("elantio update → elantio upgrade")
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


def test_public_entries_dispatch_to_target_pin(home, tmp_path):
    from elantio.config import tomllib
    from elantio.core import installer, storage
    from test_installer import init_repo

    source = Path(__file__).resolve().parents[2]
    first, release_a = bundle(home, with_launcher=True, marker="kernel-a")
    trust(home, {**release_a, "launcher": True})
    launcher.update(from_source=first)
    second, release_b = bundle(home, with_launcher=True, marker="kernel-b")
    release_b.update(commit_sha="e" * 40, software_version="0.2.1-candidate")
    trust(home, {**release_a, "launcher": True}, release_b)
    launcher.update(from_source=second)
    repo_a, repo_b = (init_repo(tmp_path / name) for name in ("repo A", "repo B"))
    for repo, record in ((repo_a, release_a), (repo_b, release_b)):
        installer.init_repository(repo)
        storage.write_doc(repo / installer.SHARED, {**record, "schema_version": 2})
    subdir = repo_b / "nested"
    subdir.mkdir()

    script = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]["elantio"]
    console = ("from importlib.metadata import EntryPoint; "
               f"raise SystemExit(EntryPoint('elantio', {script!r}, 'console_scripts').load()())")
    env = {**os.environ, "PYTHONPATH": str(source / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    for entry in (("-m", "elantio"), ("-c", console)):
        for args, marker in (
            (("policy", "show", "--repo", str(repo_b), "--format", "json"), "kernel-b"),
            (("policy", "show", f"--repo={repo_b}", "--format", "json"), "kernel-b"),
            (("status", str(subdir)), "kernel-b"),
            (("doctor", str(repo_b)), "kernel-b"),
            (("version", "--repo", str(repo_b), "--format", "json"), "kernel-a"),
        ):
            proc = subprocess.run([sys.executable, *entry, *args], env=env, cwd=repo_a,
                                  capture_output=True, encoding="utf-8", timeout=30)
            assert proc.returncode == (3 if args[0] == "doctor" else 0), (proc.stdout, proc.stderr)
            assert proc.stderr.strip() == f"{marker} 1"
            if args[0] == "version":
                assert json.loads(proc.stdout)["kernel"]["commit_sha"] == release_b["commit_sha"]


def test_build_release_and_install_complete_skills(home, tmp_path):
    from elantio.core import installer
    from test_installer import git, init_repo

    checkout = init_repo(tmp_path / "release source", commit=False)
    source = Path(__file__).resolve().parents[2]
    for relative in ("src/elantio", "skills", "docs"):
        shutil.copytree(source / relative, checkout / relative, ignore=shutil.ignore_patterns("__pycache__"))
    for relative in ("AGENTS.md", "README.md", "pyproject.toml", *installer.REQUIRED):
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, target)
    for relative in (".elantio/local/data.json", "src/elantio/__pycache__/ignored.pyc"):
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("exclude", encoding="utf-8")
    git(checkout, "add", "-f", ".")
    git(checkout, "commit", "-qm", "release fixture")
    git(checkout, "remote", "add", "origin", installer.OFFICIAL_ORIGIN)
    package, duplicate = (tmp_path / name for name in ("release.zip", "repeated.zip"))
    release = launcher.build_release(checkout, package, software_version=VERSION)
    assert launcher.build_release(checkout, duplicate, software_version=VERSION) == release
    assert duplicate.read_bytes() == package.read_bytes()
    assert release["commit_sha"] == git(checkout, "rev-parse", "HEAD").decode()
    assert release["digest_sha256"] == hashlib.sha256(package.read_bytes()).hexdigest()
    with zipfile.ZipFile(package) as archive:
        assert not any(".git/" in name or ".elantio/local/" in name or "__pycache__" in name
                       for name in archive.namelist())
    (checkout / "dirty").touch()
    with pytest.raises(ValueError, match="clean Git checkout"):
        launcher.build_release(checkout, package, software_version=VERSION)

    def cli(*args):
        proc = subprocess.run(
            [sys.executable, "-m", "elantio", "update", *args, "--format", "json"], cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(source / "src")}, capture_output=True, encoding="utf-8", timeout=30,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    unconfigured = cli("--check")
    assert unconfigured["diagnostic"] == "No trusted release source configured"
    assert "trust.json" in unconfigured["guidance"] and "update --from-source" in unconfigured["guidance"]
    home.mkdir()
    trust(home, release)
    checked = cli("--check")
    assert checked["available"] == [release]
    assert checked["guidance"] == [
        "elantio update --from-source <release.zip>"
        f" → elantio upgrade --repo <path> --to-commit {release['commit_sha']} --confirm"
    ]
    installed = cli("--from-source", str(package))
    assert installed["status"] == "installed"
    assert launcher.versions() == [installed["kernel"]]
    kernel = home / "kernels" / launcher._identity(release)
    skill_paths = [path.relative_to(checkout) for path in (checkout / "skills").rglob("*") if path.is_file()]
    expected = {path: subprocess.check_output(
        ["git", "-C", str(checkout), "show", f"HEAD:{path.as_posix()}"], timeout=30,
    ) for path in skill_paths}
    assert expected
    assert {path.relative_to(kernel): path.read_bytes()
            for path in (kernel / "skills").rglob("*") if path.is_file()} == expected
