from copy import deepcopy

import pytest

from verilantern.domains.digital_ic.matrix import _ordered, _verdict


@pytest.fixture
def matrix():
    first = {"id": "smoke", "simulator": "verilator", "required": True, "depends_on": [],
             "cases": [{"id": "counter", "config": "verilantern.toml", "target": "smoke", "seeds": [42]}]}
    second = {"id": "uvm", "simulator": "modelsim", "required": True, "depends_on": ["smoke"],
              "cases": [{"id": "counter", "registration": "uvm_counter", "target": "regress", "seeds": [1, 2]}]}
    return {"schema_version": 1, "stages": [second, first]}


def test_matrix_validates_stage_order(matrix):
    assert [stage["id"] for stage in _ordered(matrix)] == ["smoke", "uvm"]


@pytest.mark.parametrize("update", [
    {"cases": []}, {"depends_on": ["uvm"]}, {"depends_on": ["absent"]}, {"simulator": "shell"},
])
def test_matrix_rejects_invalid_dag(matrix, update):
    invalid = deepcopy(matrix)
    invalid["stages"][0].update(update)
    with pytest.raises(ValueError):
        _ordered(invalid)


def test_matrix_unknown_never_passes():
    assert _verdict(["pass", "unknown"]) == "unknown"
    assert _verdict(["pass", "blocked"]) == "blocked"
    assert _verdict(["fail", "blocked"]) == "fail"
