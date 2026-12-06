from copy import deepcopy

import pytest

from verilantern.agents import review as review_agent


REQUIREMENTS = ["R1", "R2"]
REFERENCES = ["diff:1", "test:unit"]
VALID = {
    "schema_version": 1,
    "verdict": "approve",
    "findings": [],
    "uncovered_requirements": [],
    "evidence_refs": {"R1": ["diff:1"], "R2": ["test:unit"]},
    "limitations": [],
}


def test_review_passes_catalog_to_codex_and_validates_result(tmp_path, monkeypatch):
    calls = {}

    def fake_run(prompt, schema, archive, **kwargs):
        calls.update(prompt=prompt, schema=schema, archive=archive, kwargs=kwargs)
        return deepcopy(VALID)

    monkeypatch.setattr(review_agent, "run_prompt", fake_run)
    result = review_agent.review(
        {"requirement_ids": REQUIREMENTS, "allowed_refs": REFERENCES, "change": "diff"},
        tmp_path, trusted_local=True,
    )
    assert result == VALID
    assert calls["kwargs"]["trusted_local"] is True
    assert '"requirement_ids": ["R1", "R2"]' in calls["prompt"]


@pytest.mark.parametrize("change", [
    {"verdict": "approve", "uncovered_requirements": ["R1"]},
    {"verdict": "approve", "findings": [{"severity": "major", "requirement_id": "R1",
                                             "reference": "diff:1", "message": "缺陷"}]},
    {"evidence_refs": {"R1": ["diff:1"], "R2": ["forged"]}},
    {"evidence_refs": {"R1": ["diff:1"]}},
    {"findings": [{"severity": "minor", "requirement_id": "UNKNOWN",
                    "reference": "diff:1", "message": "无效需求"}]},
    {"findings": [{"severity": "minor", "requirement_id": "R1",
                    "reference": "forged", "message": "无效引用"}]},
    {"schema_version": True},
])
def test_invalid_review_candidates_fail_closed(change):
    candidate = deepcopy(VALID)
    candidate.update(change)
    with pytest.raises(ValueError):
        review_agent.validate_review(candidate, REQUIREMENTS, REFERENCES)


@pytest.mark.parametrize("payload", [
    {"allowed_refs": REFERENCES},
    {"requirement_ids": REQUIREMENTS},
    {"requirement_ids": [], "allowed_refs": REFERENCES},
])
def test_review_requires_requirement_and_reference_catalogs(payload, tmp_path):
    with pytest.raises(ValueError):
        review_agent.review(payload, tmp_path, trusted_local=True)
