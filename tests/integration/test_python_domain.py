import subprocess
import sys

from verilantern.core.engine import run_task
from verilantern.core.storage import create_project, create_task, init_workspace


def test_python_project_reuses_workflow_core(tmp_path):
    repo = tmp_path / "python_project"
    repo.mkdir()
    operator = repo / "vector.py"
    operator.write_text(
        "import json, sys\n"
        "left, right = json.loads(sys.stdin.read())\n"
        "print(json.dumps([a + b for a, b in zip(left, right, strict=True)]))\n",
        encoding="utf-8",
    )
    for arguments in (["init", "-q"], ["add", "vector.py"], ["-c", "user.name=Test", "-c",
                      "user.email=test@example.invalid", "commit", "-qm", "vector addition"]):
        subprocess.run(["git", "-C", str(repo), *arguments], check=True)
    workspace = init_workspace(tmp_path / "workspace")
    project = create_project(workspace, "vectors", repo, "python", ["vector.py"])
    task = create_task(workspace, "vectors", "vector-add", "Verify integer vector addition.")
    outcome = run_task(task, project)
    assert outcome["status"] == "completed"
    assert outcome["source"] == "mock"
    assert outcome["acceptance"]["verdict"] == "unknown"
    observed = subprocess.run([sys.executable, str(operator)], input="[[1,-3],[2,5]]",
                              capture_output=True, text=True, check=True)
    assert observed.stdout.strip() == "[3, 2]"
