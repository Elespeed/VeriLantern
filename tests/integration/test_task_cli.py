import json
import os
from pathlib import Path
import subprocess
import sys


def invoke(*args, env, stdin=None, code=0):
    process = subprocess.run(
        [sys.executable, "-m", "verilantern", *map(str, args)], env=env,
        input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert process.returncode == code, process.stderr or process.stdout
    return process.stdout


def test_prompt_to_mock_report(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "--allow-empty",
                    "-qm", "base"], check=True)
    workspace = tmp_path / "workspace"
    imports = [str(Path(__file__).resolve().parents[2] / "src")]
    if os.environ.get("PYTHONPATH"):
        imports.append(os.environ["PYTHONPATH"])
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "VERILANTERN_WORKSPACE": str(workspace),
           "PYTHONPATH": os.pathsep.join(imports)}
    invoke("workspace", "init", workspace, env=env)
    invoke("project", "create", "demo", "--repo", repo, "--domain", "digital_ic",
           "--scope", ".", env=env)
    task = ("demo", "t001")
    invoke("task", "create", *task, "--prompt-file", "-", env=env,
           stdin="Review the counter reset contract.")
    invoke("task", "run", *task, env=env, code=2)
    plan = json.loads(invoke("task", "plan", *task, "--backend", "fake", env=env))
    assert plan["revision"] == 1
    result = json.loads(invoke("task", "run", *task, "--backend", "fake", env=env))
    assert result["status"] == "completed"
    assert result["acceptance"]["verdict"] != "pass"
    assert result["integration_status"] == "not_ready"
    assert json.loads(invoke("task", "status", *task, "--json", env=env))["status"] == "completed"
    assert "mock" in invoke("task", "report", *task, env=env).lower()
    assert not subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"])
