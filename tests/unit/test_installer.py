import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from verilantern.core import installer, policy, storage


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Test",
         "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
        timeout=30,
    ).strip()


def init_repo(path, *, commit=True):
    path.mkdir()
    git(path, "init", "-q")
    if commit:
        git(path, "commit", "--allow-empty", "-qm", "base")
    return path


def snapshot(root, *, include_git=False):
    return {
        path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
        if include_git or ".git" not in path.relative_to(root).parts
    }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = init_repo(tmp_path / "VL source", commit=False)
    for relative in installer.REQUIRED:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Test skill\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-qm", "source")
    git(source, "remote", "add", "origin", f"{installer.OFFICIAL_REPOSITORY}.git")
    # 单元测试仅替换模块位置，源码完整性及 Git 检查仍走真实路径。
    monkeypatch.setattr(installer.verilantern, "__file__", str(source / "src/verilantern/__init__.py"))
    repo = init_repo(tmp_path / "Example Software")
    workspace = tmp_path / "outer folder" / "runtime workspace"

    def run(target=repo, **kwargs):
        kwargs.setdefault("workspace", workspace)
        return installer.run_install(target, source_root=source, **kwargs)

    return repo, source, workspace, run


def success(result):
    assert result["exit_code"] == 0, result["conflicts"]
    assert result["ready"] is True
    assert result["conflicts"] == []


def conflict(result, exit_code, code):
    assert result["exit_code"] == exit_code, result
    assert result["ready"] is False
    assert [item["code"] for item in result["conflicts"]] == [code]


def pin_source(repo, source):
    commit = git(source, "rev-parse", "HEAD").decode()
    (repo / "AGENTS.md").write_bytes(f"# Electrix-3D\r\nVeriLantern commit: {commit}\r\n".encode())


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "unborn"])
def test_fresh_install_and_dry_run(setup, committed):
    repo, _, workspace, run = setup
    if not committed:
        repo = init_repo(repo.parent / "Unborn Repo", commit=False)
    before = snapshot(repo, include_git=True)
    plan = run(repo, dry_run=True)
    success(plan)
    assert plan["operations"]
    assert snapshot(repo, include_git=True) == before
    assert not workspace.parent.exists()

    result = run(repo)
    success(result)
    project = result["root_project"]
    for relative in (
        installer.SHARED, installer.LOCAL, installer.MANAGED, ".verilantern/policy.yaml",
        f".verilantern/managed/projects/{project}/project.yaml", "AGENTS.md", ".gitignore",
    ):
        assert (repo / relative).is_file(), relative
    assert storage.managed_manifest(repo)["projects"][project] == f"projects/{project}/project.yaml"
    binding = json.loads((workspace / "repo-binding.json").read_bytes())
    assert binding["repo_fingerprint"] == result["target"]["repo_fingerprint"]
    assert Path(binding["repo_root"]) == repo
    for grant in ("execution", "branch_publication", "issue_delivery", "main_integration",
                  "branch_delete", "force_push"):
        assert policy.resolve_effective_policy(repo)["effective_grants"][grant] is False
    shared = (repo / installer.SHARED).read_text(encoding="utf-8")
    assert installer.OFFICIAL_REPOSITORY in shared
    assert not re.search(r"\b[A-Z]:[\\/]|/(?:Users|home|mnt)/", shared, re.I)


def test_software_preserves_bytes_and_is_idempotent(setup):
    repo, _, workspace, run = setup
    owned = {"README.md": b"# README\r\n", "app.py": b"value = 1\r\n"}
    bounds = {}
    for name, (start, end) in installer.MARKERS.items():
        prefix = b"\xef\xbb\xbf# user prefix\r\n" + start.encode()
        suffix = end.encode() + b"\r\n# user suffix"
        bounds[name] = prefix, suffix
        (repo / name).write_bytes(prefix + b"\r\nold generated content\r\n" + suffix)
    for name, raw in owned.items():
        (repo / name).write_bytes(raw)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "software")
    owned.update({"app.py": b"value = 2\r\n", "scratch.txt": b"\xff\x00"})
    for name, raw in owned.items():
        (repo / name).write_bytes(raw)

    success(run(profile="software"))
    for name, raw in owned.items():
        assert (repo / name).read_bytes() == raw
    for name, (prefix, suffix) in bounds.items():
        raw = (repo / name).read_bytes()
        assert raw.startswith(prefix) and raw.endswith(suffix)
        assert b"old generated content" not in raw
    state = snapshot(repo), snapshot(workspace)
    second = run(profile="software")
    success(second)
    assert all(op["action"] == "unchanged" for op in second["operations"])
    assert (snapshot(repo), snapshot(workspace)) == state


def test_adopt_existing_electrix_project_and_task(setup):
    repo, source, _, run = setup
    storage.init_managed(repo)
    storage.create_managed_project(repo, "electrix-3d", title="Electrix-3D")
    task = storage.create_managed_task(repo, "electrix-3d", "gpu-bringup", title="GPU bring-up")
    state = storage.read_doc(task / "state.json")
    state["status"] = "running"
    storage.write_doc(task / "state.json", state)
    (task / "evidence").mkdir(exist_ok=True)
    (task / "evidence" / "hardware.txt").write_bytes(b"existing evidence\r\n")
    (repo / ".verilantern/policy.yaml").write_bytes(b"schema_version: 1\r\n")
    pin_source(repo, source)
    storage.create_managed_project(repo, "gpu", parent_id="electrix-3d")
    (repo / ".gitignore").write_bytes(b"sim/\r\n")
    before = snapshot(repo)
    result = run(adopt=True, profile="digital_ic")
    success(result)
    assert result["root_project"] == "electrix-3d"
    assert yaml.safe_load((repo / installer.SHARED).read_bytes())["adopted"] is True
    after = snapshot(repo)
    for name, raw in before.items():
        if name in installer.MARKERS:
            assert after[name].startswith(raw)
        else:
            assert after[name] == raw, name
    assert storage.managed_manifest(repo)["projects"]["electrix-3d"].endswith("/project.yaml")
    assert storage.read_doc(task / "task.yaml")["id"] == "gpu-bringup"


@pytest.mark.parametrize("name", ["AGENTS.md", ".gitignore"])
@pytest.mark.parametrize("damage", ["unpaired", "duplicate", "embedded"])
def test_invalid_markers_are_atomic(setup, name, damage):
    repo, _, workspace, run = setup
    start, end = installer.MARKERS[name]
    contents = {"unpaired": start, "duplicate": f"{start}\n{start}\n{end}",
                "embedded": f"x{start}\n{end}"}
    (repo / name).write_text(contents[damage], encoding="utf-8")
    before = snapshot(repo, include_git=True)
    conflict(run(), 1, "invalid_bootstrap_markers")
    assert snapshot(repo, include_git=True) == before
    assert not workspace.parent.exists()


@pytest.mark.parametrize(("condition", "code"), [
    ("fresh", "nothing_to_adopt"), ("manifest-pin", "version_conflict"),
    ("agents-pin", "version_conflict"), ("corrupt-managed", "corrupted_managed_state"),
    ("dirty-source", "dirty_vl_source"), ("missing-skills", "incomplete_vl_source"),
])
def test_blocked_install_leaves_target_untouched(setup, condition, code):
    repo, source, workspace, run = setup
    adopt = condition not in {"dirty-source", "missing-skills"}
    if condition in {"manifest-pin", "agents-pin", "corrupt-managed"}:
        storage.init_managed(repo)
    if condition == "manifest-pin":
        source_doc = installer.inspect_vl_source(source)
        source_doc["commit"] = "0" * 40
        shared = installer._shared(source_doc, "general", "example-software", False)
        storage.write_doc(repo / installer.SHARED, shared)
    if condition == "agents-pin":
        (repo / "AGENTS.md").write_text(f"VeriLantern commit: {'0' * 40}\n", encoding="utf-8")
    if condition == "corrupt-managed":
        pin_source(repo, source)
        (repo / installer.MANAGED).write_bytes(b"projects: [")
    if condition == "dirty-source":
        (source / "dirty.txt").write_bytes(b"dirty")
    if condition == "missing-skills":
        git(source, "rm", "-qr", "skills")
        git(source, "commit", "-qm", "remove skills")
    before = snapshot(repo, include_git=True)
    conflict(run(adopt=adopt), 3, code)
    assert snapshot(repo, include_git=True) == before
    assert not workspace.parent.exists()


def test_workspace_already_bound(setup):
    repo, _, workspace, run = setup
    success(run())
    other = init_repo(repo.parent / "other")
    before = snapshot(other, include_git=True), snapshot(workspace)
    conflict(run(other), 3, "workspace_repo_mismatch")
    assert (snapshot(other, include_git=True), snapshot(workspace)) == before


def test_reject_non_root_and_internal_workspace(setup):
    repo, _, workspace, run = setup
    non_git = repo.parent / "non-git"
    nested = repo / "nested"
    non_git.mkdir()
    nested.mkdir()
    for target in (non_git, nested):
        conflict(run(target), 2, "not_git_root")
    conflict(run(workspace=nested / "workspace"), 2, "unsafe_path")
    assert not (repo / ".verilantern").exists()
    assert not list(nested.iterdir())
    assert not workspace.parent.exists()


@pytest.mark.parametrize("location", ["repo", "managed-file", "managed-dir"])
def test_reject_links(setup, location):
    repo, _, workspace, run = setup
    outside = repo.parent / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.yaml"
    sentinel.write_bytes(b"outside\n")
    if location == "repo":
        link, target = repo.parent / "repo alias", repo
    elif location == "managed-dir":
        link, target = repo / ".verilantern", outside
    else:
        (repo / ".verilantern").mkdir()
        link, target = repo / installer.MANAGED, sentinel
    junction = os.name == "nt" and target.is_dir()
    if junction:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True, timeout=15)
    else:
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            pytest.skip(f"当前环境无法创建符号链接: {exc}")
    try:
        conflict(run(link if location == "repo" else repo), 2, "unsafe_path")
        assert sentinel.read_bytes() == b"outside\n"
        assert not workspace.parent.exists()
    finally:
        if junction:
            link.rmdir()


@pytest.mark.parametrize("concurrent", [False, True])
def test_rollback_restores_only_installer_writes(setup, concurrent):
    repo, _, workspace, run = setup
    agents, ignores = repo / "AGENTS.md", repo / ".gitignore"
    agents.write_bytes(b"original agents\r\n")
    ignores.write_bytes(b"original ignores\n")
    before = snapshot(repo, include_git=True)
    edited = b"user saved a concurrent edit\n"
    invocations = []

    def fail(event, path):
        invocations.append((event, path))
        if path == workspace / "repo-binding.json":
            if concurrent:
                agents.write_bytes(edited)
            raise OSError("injected failure")

    result = run(_fault_hook=fail)
    conflict(result, 1, "invalid_install_state")
    assert not result.get("rollback_errors")
    assert ("after_write", agents) in invocations
    assert invocations[-1] == ("after_write", workspace / "repo-binding.json")
    if concurrent:
        before["AGENTS.md"] = edited
    after = snapshot(repo, include_git=True)
    assert after.pop(".git/verilantern-bootstrap.lock") == b""
    assert after == before
    assert not workspace.exists()
    assert len(list(workspace.parent.glob(".vl-bootstrap-*.lock"))) == 1


@pytest.mark.parametrize("url", [
    "https://GitHub.COM/elespeed/verilantern.git",
    "ssh://git@github.com/Elespeed/VeriLantern",
    "git@github.com:Elespeed/VeriLantern.git",
])
def test_official_remote_and_release_status(setup, url):
    _, source, _, run = setup
    git(source, "remote", "set-url", "origin", url)
    git(source, "branch", "-M", "main")
    git(source, "tag", "local-tag")
    candidate = run(dry_run=True)
    success(candidate)
    assert candidate["source"]["repository"] == installer.OFFICIAL_REPOSITORY
    assert candidate["source"]["release_status"] == "candidate"
    git(source, "update-ref", "refs/remotes/origin/main", "HEAD")
    official = run(dry_run=True)
    success(official)
    assert official["source"]["release_status"] == "official"


@pytest.mark.parametrize("url", [None, "https://github.com/private/VeriLantern.git",
                                 "ssh://GIT@github.com/Elespeed/VeriLantern.git",
                                 "https://github.com/Elespeed/VeriLantern.git?mirror=true"])
def test_unofficial_source(setup, url):
    _, source, _, run = setup
    if url is None:
        git(source, "remote", "remove", "origin")
    else:
        git(source, "remote", "set-url", "origin", url)
    conflict(run(), 3, "unofficial_vl_source")
    conflict(run(check=True), 1, "unofficial_vl_source")


def test_required_file_must_be_in_head(setup):
    _, source, _, run = setup
    required = "docs/templates/task/README.md"
    git(source, "rm", "--cached", "--", required)
    git(source, "commit", "-qm", "untrack required file")
    (source / ".git/info/exclude").write_text(f"/{required}\n", encoding="utf-8")
    result = run()
    conflict(result, 3, "incomplete_vl_source")
    assert result["source"]["source_clean"]
    assert result["source"]["missing_files"] == [required]


def test_legacy_adoption_requires_known_pin(setup):
    repo, _, _, run = setup
    storage.create_managed_project(repo, "legacy")
    conflict(run(adopt=True), 3, "unknown_prior_version")


def test_ambiguous_root_project_requires_explicit_choice(setup):
    repo, source, _, run = setup
    pin_source(repo, source)
    storage.create_managed_project(repo, "alpha")
    storage.create_managed_project(repo, "beta")
    result = run(adopt=True)
    conflict(result, 1, "ambiguous_root_project")
    assert "alpha, beta" in result["conflicts"][0]["message"]
    success(run(adopt=True, project="beta"))


@pytest.mark.parametrize("adopt", [False, True])
def test_invalid_manifest_at_same_commit_blocks_reinstall(setup, adopt):
    repo, _, _, run = setup
    success(run())
    manifest = repo / installer.SHARED
    doc = storage.read_doc(manifest)
    doc["skills"]["entry"] = "missing.md"
    storage.write_doc(manifest, doc)
    conflict(run(adopt=adopt), 1, "invalid_install_state")
    assert storage.read_doc(manifest) == doc


@pytest.mark.parametrize(("relative", "code"), [
    ("agents.yaml", "corrupted_agent_registry"),
    ("managed/projects/example-software/tasks/broken/task.yaml", "corrupted_managed_state"),
])
def test_corrupt_authoritative_records(setup, relative, code):
    repo, _, workspace, run = setup
    success(run())
    storage.create_managed_task(repo, "example-software", "broken", title="Broken")
    (repo / ".verilantern" / relative).write_bytes(b"invalid: [")
    before = snapshot(repo), snapshot(workspace)
    conflict(run(adopt=True), 3, code)
    conflict(run(check=True), 1, code)
    assert (snapshot(repo), snapshot(workspace)) == before


@pytest.mark.parametrize("relative", ["workspace.yaml", "config/existing.txt", "projects/existing.txt",
                                      "worktrees/existing.txt", "knowledge/existing.txt"])
@pytest.mark.parametrize("invalid_binding", [False, True])
def test_unowned_populated_workspace(setup, relative, invalid_binding):
    _, _, workspace, run = setup
    content = workspace / relative
    content.parent.mkdir(parents=True)
    content.write_bytes(b"existing content")
    if invalid_binding:
        (workspace / "repo-binding.json").write_bytes(b"{")
    before = snapshot(workspace)
    conflict(run(), 3, "unowned_populated_workspace")
    conflict(run(check=True), 1, "unowned_populated_workspace")
    assert snapshot(workspace) == before


@pytest.mark.parametrize("relative", [installer.LOCAL, ".verilantern/local/other.json"])
def test_index_blocks_tracked_local_metadata(setup, relative):
    repo, _, _, run = setup
    local = repo / relative
    local.parent.mkdir(parents=True)
    local.write_bytes(b"{")
    git(repo, "add", "-f", "--", relative)
    conflict(run(), 1, "local_metadata_tracked")
    conflict(run(check=True), 1, "local_metadata_tracked")


def test_check_detects_tracked_run_probe(setup):
    repo, _, _, run = setup
    success(run())
    relative = ".verilantern/runs/.vl-check"
    probe = repo / relative
    probe.parent.mkdir()
    probe.write_bytes(b"")
    git(repo, "add", "-f", "--", relative)
    conflict(run(check=True), 1, "gitignore_coverage_missing")


def test_resolve_installed_workspace_validates_local_and_workspace_bindings(setup):
    repo, _, workspace, run = setup
    assert installer.resolve_installed_workspace(repo) is None
    success(run())
    assert installer.resolve_installed_workspace(repo) == str(workspace)
    binding = workspace / "repo-binding.json"
    doc = storage.read_doc(binding)
    binding.unlink()
    assert installer.resolve_installed_workspace(repo) is None
    storage.write_doc(binding, doc)
    local = repo / installer.LOCAL
    doc = storage.read_doc(local)
    doc["repo_fingerprint"] = "0" * 64
    storage.write_doc(local, doc)
    assert installer.resolve_installed_workspace(repo) is None


def test_os_releases_bootstrap_lock_after_process_exit(setup):
    repo, _, _, run = setup
    lock = repo / ".git/verilantern-bootstrap.lock"
    child = ("import os, sys; from pathlib import Path; "
             "from verilantern.core.storage import file_lock_retry; "
             "guard = file_lock_retry(Path(sys.argv[1])); guard.__enter__(); os._exit(0)")
    subprocess.run([sys.executable, "-c", child, str(lock)], check=True, timeout=15)
    assert lock.is_file()
    success(run(dry_run=True))
    success(run())


@pytest.mark.parametrize(("profile", "skills", "domains"), [
    ("general", ["verilantern-engineering"], []),
    ("software", ["verilantern-engineering", "verilantern-software"], ["python"]),
    ("digital_ic", ["verilantern-engineering", "verilantern-ic", "verilantern-debug"], ["digital_ic"]),
])
def test_profile_manifest(setup, monkeypatch, profile, skills, domains):
    repo, _, _, run = setup
    git_path = shutil.which("git")
    assert git_path
    monkeypatch.setenv("PATH", str(Path(git_path).parent))
    success(run(profile=profile))
    doc = yaml.safe_load((repo / installer.SHARED).read_bytes())
    assert doc["skills"] == {"entry": "skills/verilantern/SKILL.md",
                             "domain_skills": [f"skills/{name}/SKILL.md" for name in skills]}
    assert doc["runtime_support"]["declared_domains"] == domains
    note = doc["runtime_support"]["note"].lower()
    assert all((tool in note) == (profile == "digital_ic") for tool in ("verilator", "uvm"))
    assert "make" not in note


@pytest.mark.parametrize(("damage", "code"), [
    ("missing", "missing_install_metadata"), ("corrupt", "invalid_install_state"),
    ("commit", "version_conflict"), ("skills", "incomplete_vl_source"),
    ("workspace", "workspace_repo_mismatch"), ("escalation", "unhealthy_policy"),
    ("invalid-policy", "unhealthy_policy"), ("ignore", "bootstrap_block_mismatch"),
    ("ignore-overridden", "gitignore_coverage_missing"),
])
def test_check_detects_unhealthy_install(setup, damage, code):
    repo, source, workspace, run = setup
    success(run())
    assert run(check=True)["healthy"] is True
    manifest = repo / installer.SHARED
    if damage == "missing":
        manifest.unlink()
    elif damage == "corrupt":
        manifest.write_bytes(b"source: [")
    elif damage == "commit":
        git(source, "commit", "--allow-empty", "-qm", "new source revision")
    elif damage == "skills":
        (source / installer.ENTRY).unlink()
    elif damage == "workspace":
        binding = workspace / "repo-binding.json"
        doc = json.loads(binding.read_bytes())
        doc["repo_fingerprint"] = "0" * 64
        binding.write_text(json.dumps(doc), encoding="utf-8")
    elif damage in {"escalation", "invalid-policy"}:
        body = (b"grants:\n  execution: true\n" if damage == "escalation" else
                b"default_verification_tier: invalid\n")
        (repo / ".verilantern/policy.yaml").write_bytes(b"schema_version: 1\n" + body)
    else:
        ignore = repo / ".gitignore"
        contents = ignore.read_bytes()
        if damage == "ignore":
            ignore.write_bytes(contents.replace(b".verilantern/local/\n", b""))
        else:
            ignore.write_bytes(contents + b"!/.verilantern/local/\n")
    before = snapshot(repo), snapshot(workspace)
    result = run(check=True)
    conflict(result, 1, code)
    assert result["healthy"] is False
    assert (snapshot(repo), snapshot(workspace)) == before


def test_plain_install_requires_adopt_for_legacy_managed_repo(setup):
    repo, _, workspace, run = setup
    storage.init_managed(repo)
    storage.create_managed_project(repo, "legacy", title="Legacy")
    before = snapshot(repo), snapshot(workspace)
    conflict(run(), 3, "adoption_required")
    assert (snapshot(repo), snapshot(workspace)) == before


@pytest.mark.parametrize("rel", ["keep.txt", "locks/existing.lock"])
def test_unowned_workspace_rejects_arbitrary_root_and_lock_files(setup, rel):
    repo, _, workspace, run = setup
    extra = workspace / rel
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_bytes(b"occupied")
    before = snapshot(repo), snapshot(workspace)
    conflict(run(), 3, "unowned_populated_workspace")
    assert (snapshot(repo), snapshot(workspace)) == before


@pytest.mark.parametrize("bad_root", ["parent", None, "", "relative/path"])
def test_resolve_installed_workspace_rejects_mismatched_repo_root(setup, bad_root):
    repo, _, _, run = setup
    success(run())
    local_path = repo / installer.LOCAL
    doc = json.loads(local_path.read_bytes())
    doc["repo_root"] = str(repo.parent) if bad_root == "parent" else bad_root
    local_path.write_text(json.dumps(doc), encoding="utf-8")
    assert installer.resolve_installed_workspace(repo) is None


def test_install_blocks_and_rolls_back_when_gitignore_negates_local(setup):
    repo, _, workspace, run = setup
    ignore = repo / ".gitignore"
    ignore.write_bytes(b"# existing\n" + installer.MARKERS[".gitignore"][0].encode() + b"\n"
                       + b"\n".join(item.encode() for item in installer.IGNORES) + b"\n"
                       + installer.MARKERS[".gitignore"][1].encode() + b"\n"
                       + b"!/.verilantern/local/\n!/.verilantern/local/install.json\n")
    before = snapshot(repo), snapshot(workspace)
    conflict(run(), 1, "gitignore_coverage_missing")
    assert (snapshot(repo), snapshot(workspace)) == before
    assert not (repo / installer.LOCAL).exists()


@pytest.mark.parametrize("damage", ["interpreter", "missing", "foreign", "argv"])
def test_check_validates_recorded_entrypoint(setup, damage, monkeypatch):
    repo, source, workspace, run = setup
    success(run())
    path = repo / installer.LOCAL
    record = json.loads(path.read_bytes())
    python = Path(record["python_executable"])
    assert record["vl_cli_executable"] != str(python)
    checked = run(check=True)["cli_entrypoint"]
    assert checked["verified"] is True
    assert checked["cli_invocation"] == record["cli_invocation"]
    console = "verilantern.exe" if os.name == "nt" else "verilantern"
    executable, expected = {
        "interpreter": (python, "invalid_console_script_name"),
        "missing": (python.parent / console, "console_script_missing_or_not_executable"),
        "foreign": (workspace / console, "console_script_outside_pinned_environment"),
        "argv": (python.parent / console, "console_script_invocation_mismatch"),
    }[damage]
    if damage == "missing":
        is_file = type(executable).is_file
        monkeypatch.setattr(type(executable), "is_file",
                            lambda path: path != executable and is_file(path))
    if damage == "argv":
        if not record["vl_cli_executable"]:
            pytest.skip("当前环境没有 console script")
        executable = Path(record["vl_cli_executable"])
    record.update(vl_cli_executable=str(executable), cli_entrypoint_kind="console_script",
                  cli_invocation=[str(executable)] if damage != "argv" else [str(python)])
    path.write_text(json.dumps(record), encoding="utf-8")
    result = run(check=True)
    conflict(result, 1, "cli_entrypoint_invalid")
    assert result["cli_entrypoint"]["issue"] == expected
