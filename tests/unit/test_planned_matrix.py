import hashlib
import json

import pytest

from verilantern.core.storage import read_doc, write_doc
from verilantern.domains.digital_ic.planned_matrix import matrix_from_planning


def _fixture(task):
    task.mkdir()
    prompt = b"verify counter\n"
    (task / "prompt.md").write_bytes(prompt)
    archive = task / "planning" / "rev-1"
    archive.mkdir(parents=True)
    project = {"id": "counter", "scope": {"read": ["rtl"]}}
    approved = {
        "id": task.name, "project_id": "counter", "domain": "digital_ic",
        "inputs": {"sha256": hashlib.sha256(prompt).hexdigest()},
        "domain_config": {"verification": {"stages": [{
            "id": "stage-1", "method": "sv_tb", "strategy": "reuse",
            "environment_id": "env", "simulator": "verilator",
            "target_ids": ["target-one"], "required": True,
        }]}},
    }
    plan = {"task_id": task.name, "revision": 1}
    inventory = {"project_id": "counter", "resources": [{
        "id": "env", "kind": "verification_environment", "method": "sv_tb",
        "supported_simulators": ["verilator"], "targets": [{
            "id": "target-one", "target": "smoke", "mode": "simulation",
            "config": "rtl/verilantern.toml",
        }],
    }]}
    for name, value in (("task.yaml", approved), ("plan.yaml", plan), ("inventory.yaml", inventory)):
        write_doc(archive / name, value)
    latest = {
        "status": "planned", "task_id": task.name, "archive": "planning/rev-1",
        "revision": 1, "prompt_sha256": hashlib.sha256(prompt).hexdigest(),
        "scope_sha256": hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest(),
        "documents": {name: hashlib.sha256((archive / name).read_bytes()).hexdigest()
                      for name in ("task.yaml", "plan.yaml", "inventory.yaml")},
    }
    write_doc(task / "planning" / "latest.json", latest)
    return project


def test_maps_approved_stage_and_uses_stable_seed_default(tmp_path):
    task = tmp_path / "task-a"
    project = _fixture(task)
    matrix, digest = matrix_from_planning(task, project)
    assert matrix == {"schema_version": 1, "stages": [{
        "id": "evaluation", "simulator": "verilator", "required": True,
        "depends_on": [], "cases": [{"id": "target-one", "target": "smoke",
                                     "config": "rtl/verilantern.toml", "seeds": [1]}],
    }, {
        "id": "regression", "simulator": "verilator", "required": True,
        "depends_on": ["evaluation"], "cases": [{"id": "target-one", "target": "smoke",
                                                "config": "rtl/verilantern.toml", "seeds": [1]}],
    }]}
    assert digest == hashlib.sha256(b"verify counter\n").hexdigest()


@pytest.mark.parametrize("tamper", ["prompt", "archive", "environment", "simulator"])
def test_fails_closed_on_changed_or_substituted_planning_inputs(tmp_path, tamper):
    task = tmp_path / "task-a"
    project = _fixture(task)
    if tamper == "prompt":
        (task / "prompt.md").write_text("changed", encoding="utf-8")
    elif tamper == "archive":
        (task / "planning" / "rev-1" / "plan.yaml").write_text("forged", encoding="utf-8")
    else:
        path = task / "planning" / "rev-1" / "task.yaml"
        data = read_doc(path)
        stage = data["domain_config"]["verification"]["stages"][0]
        stage["environment_id" if tamper == "environment" else "simulator"] = "fake"
        write_doc(path, data)
        latest_path = task / "planning" / "latest.json"
        latest = json.loads(latest_path.read_text(encoding="utf-8"))
        latest["documents"]["task.yaml"] = hashlib.sha256(path.read_bytes()).hexdigest()
        write_doc(latest_path, latest)
    with pytest.raises(ValueError):
        matrix_from_planning(task, project)


def test_maps_first_stage_to_evaluation_and_regression_depends_on_leaves(tmp_path):
    task = tmp_path / "task-a"
    project = _fixture(task)
    approved_path = task / "planning" / "rev-1" / "task.yaml"
    approved = read_doc(approved_path)
    original = approved["domain_config"]["verification"]["stages"][0]
    second = {**original, "id": "stage-2", "target_ids": ["target-two"], "depends_on": ["stage-1"]}
    approved["domain_config"]["verification"]["stages"].append(second)
    write_doc(approved_path, approved)
    inventory_path = task / "planning" / "rev-1" / "inventory.yaml"
    inventory = read_doc(inventory_path)
    inventory["resources"][0]["targets"].append({
        "id": "target-two", "target": "regress", "mode": "simulation",
        "config": "rtl/verilantern.toml", "seed": 13,
    })
    write_doc(inventory_path, inventory)
    latest_path = task / "planning" / "latest.json"
    latest = read_doc(latest_path)
    latest["documents"]["task.yaml"] = hashlib.sha256(approved_path.read_bytes()).hexdigest()
    latest["documents"]["inventory.yaml"] = hashlib.sha256(inventory_path.read_bytes()).hexdigest()
    write_doc(latest_path, latest)

    matrix, _ = matrix_from_planning(task, project)
    assert [stage["id"] for stage in matrix["stages"]] == ["evaluation", "stage-2", "regression"]
    assert matrix["stages"][1]["depends_on"] == ["evaluation"]
    assert matrix["stages"][2]["depends_on"] == ["stage-2"]
    assert [case["id"] for case in matrix["stages"][2]["cases"]] == ["target-one", "target-two"]
    assert matrix["stages"][2]["cases"][1]["seeds"] == [13]
