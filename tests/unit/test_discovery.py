from pathlib import Path
import subprocess

from verilantern.core.storage import create_project, init_workspace
from verilantern.domains.digital_ic import discovery


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_discovery_reads_authorized_committed_configuration(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for folder in ("allowed", "outside"):
        (repo / folder).mkdir()
    allowed = repo / "allowed/verilantern.toml"
    allowed.write_text(
        '''
version = 1
[targets.smoke]
top = "sim_tb"
filelists = ["tb.f"]
[targets.directed]
top = "sim_tb"
sources = ["tb.sv"]
[targets.class_test]
top = "sim_tb"
uvm_test = "some_test"
sources = ["${UVM_HOME}/src/uvm_pkg.sv", "uvm.sv"]
[targets.lint]
mode = "lint"
sources = ["design.sv"]
[targets.broken]
mode = "test"
'''.strip(),
        encoding="utf-8",
    )
    (repo / "outside/verilantern.toml").write_text(allowed.read_text(), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "--all")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "ic", repo, "digital_ic", ["allowed"])
    allowed.write_text("dirty TOML", encoding="utf-8")
    (repo / "allowed/scratch").mkdir()
    (repo / "allowed/scratch/verilantern.toml").write_text("untracked", encoding="utf-8")
    monkeypatch.setattr(discovery, "_capabilities", lambda: {"verilator": {"status": "unavailable"}})
    result = discovery.discover(project)
    assert result["observed_commit"] == project["repository"]["base_commit"]
    assert result["fingerprint"] == discovery.discover(project)["fingerprint"]
    assert len(result["resources"]) == 3
    assert [entry["target"] for entry in result["diagnostics"]] == ["broken"]
    grouped = {item.get("method", "lint"): item for item in result["resources"]}
    assert {entry["target"] for entry in grouped["sv_tb"]["targets"]} == {"smoke", "directed"}
    assert grouped["uvm"]["targets"][0]["uvm_test"] == "some_test"
    assert grouped["uvm"]["targets"][0]["declared_inputs"]["sources"][0] == "${UVM_HOME}/src/uvm_pkg.sv"
    assert grouped["lint"]["kind"] == "lint_environment"
    all_targets = [entry for environment in result["resources"] for entry in environment["targets"]]
    assert len({entry["id"] for entry in all_targets}) == 4
    assert {entry["config"] for entry in all_targets} == {"allowed/verilantern.toml"}
    assert {entry["status"] for entry in result["resources"]} == {"discovered"}


def test_capabilities_do_not_infer_license_from_version(tmp_path, monkeypatch):
    package = tmp_path / "src/uvm_pkg.sv"
    package.parent.mkdir()
    package.touch()
    monkeypatch.setenv("UVM_HOME", str(tmp_path))
    calls = []

    def probe(command, flag, cwd):
        assert Path(cwd).is_dir()
        calls.append((command, flag))
        if command == "vsim":
            return {"status": "available", "executable": "vsim", "version": "ModelSim version"}
        return {"status": "unavailable", "executable": None, "version": None}

    monkeypatch.delenv("VERILATOR", raising=False)
    monkeypatch.setattr(discovery, "_probe", probe)
    capabilities = discovery._capabilities()
    assert calls == [("verilator", "--version"), ("vcs", "-ID"), ("vsim", "-version")]
    assert capabilities["modelsim"] == {
        "status": "available", "executable": "vsim", "version": "ModelSim version",
        "license": "unknown",
    }
    assert capabilities["questa"]["status"] == "unknown"
    assert capabilities["uvm"]["status"] == "available"
