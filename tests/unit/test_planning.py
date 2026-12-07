from copy import deepcopy

import pytest

from verilantern.agents.codex import CodexBlockedError
from verilantern.domains.digital_ic import planning
from verilantern.domains.digital_ic.planning import _planned


INVENTORY = {"resources": [{
    "id": "tb", "kind": "verification_environment", "method": "sv_tb",
    "supported_simulators": ["verilator"], "targets": [{"id": "counter-smoke"}],
}]}
PROPOSAL = {"status": "planned", "objective": "verify", "summary": "检查计数器",
            "target_ids": ["counter-smoke"], "clarification": ""}


def test_plan_uses_registered_targets_and_mandatory_gates():
    spec, plan = _planned({"id": "counter"}, "smoke", 1, "1" * 64, INVENTORY, PROPOSAL)
    stage = spec["domain_config"]["verification"]["stages"][0]
    assert stage["target_ids"] == ["counter-smoke"]
    assert stage["required"]
    assert spec["policy"]["protect_existing_oracles"]
    assert not spec["policy"]["allow_implementation_changes"]
    assert spec["acceptance"]["required_gates"] == [node["gates"][0] for node in plan["nodes"]]
    assert [node["depends_on"] for node in plan["nodes"]] == [[], ["evaluation"], ["regression"]]


@pytest.mark.parametrize("changes", [
    {"target_ids": []}, {"target_ids": ["counter-smoke", "counter-smoke"]},
    {"target_ids": ["forged"]}, {"command": "git push"},
    {"objective": "design"}, {"status": "completed"}, {"summary": " "},
])
def test_invalid_proposals_fail_closed(changes):
    with pytest.raises(ValueError):
        _planned({"id": "counter"}, "smoke", 1, "1" * 64, INVENTORY, {**PROPOSAL, **changes})


def test_lint_and_unsupported_simulator_cannot_be_substituted():
    invalid = deepcopy(INVENTORY)
    invalid["resources"][0]["supported_simulators"] = ["vcs"]
    with pytest.raises(ValueError, match="Verilator"):
        _planned({"id": "counter"}, "smoke", 1, "1" * 64, invalid, PROPOSAL)
    invalid["resources"][0]["kind"] = "lint_environment"
    with pytest.raises(ValueError, match="仿真环境"):
        _planned({"id": "counter"}, "smoke", 1, "1" * 64, invalid, PROPOSAL)


def test_structured_clarification():
    clarification = {**PROPOSAL, "status": "blocked", "target_ids": [],
                     "clarification": "请给出目标测试。"}
    with pytest.raises(CodexBlockedError, match="目标测试"):
        _planned({"id": "counter"}, "smoke", 1, "1" * 64, INVENTORY, clarification)


def test_reuse_binds_plan_to_scope_and_archives(tmp_path, monkeypatch):
    task = tmp_path / "smoke"
    task.mkdir()
    (task / "prompt.md").write_text("Verify smoke", encoding="utf-8")
    inventory = deepcopy(INVENTORY)
    inventory["resources"][0]["top"] = "counter_tb"
    inventory["resources"][0]["targets"][0].update(target="smoke", config="counter/verilantern.toml")
    monkeypatch.setattr(planning, "discover", lambda _: inventory)
    calls = []

    def submit(text, *args, **kwargs):
        calls.append(text)
        return PROPOSAL

    monkeypatch.setattr(planning, "run_prompt", submit)
    project = {"id": "counter", "scope": {"read": ["counter"]}}
    first = planning.plan_existing(task, tmp_path, project, trusted_local=True)
    assert first["status"] == "planned"
    assert first["execution_status"] == "pending"
    assert planning.plan_existing(task, tmp_path, project, trusted_local=True) == first
    assert len(calls) == 1
    with pytest.raises(ValueError, match="--replan"):
        planning.plan_existing(task, tmp_path, {**project, "scope": {"read": ["elsewhere"]}},
                               trusted_local=True)
    (task / first["archive"] / "task.yaml").write_text("forged!", encoding="utf-8")
    with pytest.raises(ValueError, match="归档"):
        planning.plan_existing(task, tmp_path, project, trusted_local=True)


def test_replan_keeps_previous_mandatory_targets_after_a_rejected_candidate(tmp_path, monkeypatch):
    task = tmp_path / "smoke"
    task.mkdir()
    prompt = task / "prompt.md"
    prompt.write_text("Verify original smoke", encoding="utf-8")
    original = {"id": "counter-smoke", "target": "smoke", "config": "counter.toml"}
    alternative = {"id": "counter-new", "target": "new", "config": "counter.toml"}
    inventory = deepcopy(INVENTORY)
    inventory["resources"][0].update(top="counter_tb", targets=[original, alternative])
    monkeypatch.setattr(planning, "discover", lambda _: inventory)
    choices = iter([["counter-smoke"], ["counter-new"], ["counter-new"], ["counter-smoke", "counter-new"]])
    monkeypatch.setattr(planning, "run_prompt", lambda *args, **kwargs: {**PROPOSAL, "target_ids": next(choices)})
    project = {"id": "counter"}
    initial = planning.plan_existing(task, tmp_path, project, trusted_local=True)
    prompt.write_text("Verify original and new target", encoding="utf-8")
    for _ in range(2):
        rejected = planning.plan_existing(task, tmp_path, project, trusted_local=True, replan=True)
        assert rejected["status"] == "blocked" and "强制" in rejected["reason"]
    updated = planning.plan_existing(task, tmp_path, project, trusted_local=True, replan=True)
    assert updated["status"] == "planned" and updated["revision"] == 4
    assert (task / initial["archive"] / "prompt.md").read_text(encoding="utf-8") == "Verify original smoke"
