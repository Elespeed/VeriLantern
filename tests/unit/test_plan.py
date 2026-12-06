import hashlib
import json

import pytest

from verilantern.agents import fake
from verilantern.core.plan import bootstrap, validate_plan


PROJECT = {"id": "counter", "domain": "digital_ic"}
PROMPT = "检查计数器的同步复位。"


def fixture_plan():
    return bootstrap(PROJECT, "reset_check", PROMPT, 1)


def test_mock_plan_orders_handlers_and_binds_prompt():
    spec, plan = fixture_plan()
    digest = hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()
    assert spec["inputs"]["sha256"] == digest
    plan["nodes"].reverse()
    ordered = validate_plan(spec, plan)
    assert [node["id"] for node in ordered] == ["intake", "review"]
    for node in ordered:
        result = fake.submit(node, "a001", PROMPT)
        fake.validate_result(result, node, "a001")
        content = json.loads(result["artifact_text"])
        assert content["prompt_sha256"] == digest
        assert content["source"] == result["source"] == "mock"
        assert content["handler"] == node["handler"]


@pytest.mark.parametrize("task_id,prompt,revision", [
    ("../a", PROMPT, 1), ("safe", "  ", 1), ("safe", PROMPT, True), ("safe", PROMPT, 0),
])
def test_bootstrap_rejects_invalid_inputs(task_id, prompt, revision):
    with pytest.raises(ValueError):
        bootstrap(PROJECT, task_id, prompt, revision)


@pytest.mark.parametrize("location,key,value", [
    ("spec", "schema_version", True),
    ("spec", "domain_config", {"shell": "ignored"}),
    ("spec", "unrecognised", "field"),
    ("inputs", "references", ["../../external"]),
    ("inputs", "sha256", "short"),
    ("policy", "allow_test_changes", True),
    ("policy", "allow_spec_changes", 0),
    ("budget", "max_agent_calls", True),
    ("budget", "max_wall_seconds", 0),
    ("acceptance", "required_gates", ["mock_review_artifact"]),
    ("plan", "workflow_id", "digital_ic.design"),
    ("plan", "task_id", "other_task"),
    ("review", "role", "design"),
    ("review", "handler", "shell.exec"),
    ("review", "depends_on", []),
    ("review", "depends_on", ["missing"]),
    ("review", "depends_on", ["intake", "intake"]),
    ("intake", "depends_on", ["review"]),
    ("review", "gates", []),
    ("review", "gates", ["mock_review_artifact", "mock_review_artifact"]),
    ("review", "command", ["unregistered"]),
])
def test_plan_rejects_invalid_protocols(location, key, value):
    spec, plan = fixture_plan()
    records = dict(spec)
    records.update(spec=spec, plan=plan, intake=plan["nodes"][0], review=plan["nodes"][1])
    records[location][key] = value
    with pytest.raises(ValueError):
        validate_plan(spec, plan)


def test_plan_requires_every_node_once():
    spec, plan = fixture_plan()
    review = plan["nodes"].pop()
    with pytest.raises(ValueError, match="every registered"):
        validate_plan(spec, plan)
    plan["nodes"].extend([review, review])
    with pytest.raises(ValueError, match="Duplicate"):
        validate_plan(spec, plan)


@pytest.mark.parametrize("key,value", [
    ("schema_version", True), ("node_id", "other"), ("attempt_id", "a002"),
    ("role", "review"), ("source", "real"), ("status", "completed"),
    ("artifact_text", "  "), ("summary", None), ("path", "../spec.md"),
])
def test_agent_cannot_complete_or_redirect_candidate(key, value):
    _, plan = fixture_plan()
    node = plan["nodes"][0]
    result = fake.submit(node, "a001", PROMPT)
    result[key] = value
    with pytest.raises(ValueError):
        fake.validate_result(result, node, "a001")
