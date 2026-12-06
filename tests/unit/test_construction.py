import pytest

from verilantern.config import load_target
from verilantern.domains.digital_ic import construction
from verilantern.domains.digital_ic.contract import freeze_contract


@pytest.fixture
def contract():
    return {
        "schema_version": 1, "module": "counter", "verification_top": "counter_tb",
        "clock": "clk", "reset": "reset_n",
        "ports": [
            {"name": "clk", "direction": "input", "width": 1},
            {"name": "reset_n", "direction": "input", "width": 1},
            {"name": "count", "direction": "output", "width": 8},
        ],
        "requirements": [{"id": "REQ-001", "text": "Synchronous active-low reset clears the count."}],
        "rtl": "ip/rtl/counter.sv", "tb": "ip/tb/counter_tb.sv", "config": "ip/sim/verilantern.toml",
        "target": "smoke", "seed": 42,
    }


def test_frozen_scope_and_oracle_paths(contract):
    digest = freeze_contract(contract, ["ip"])
    assert len(digest) == 64
    assert freeze_contract(dict(reversed(list(contract.items()))), ["ip"]) == digest
    with pytest.raises(ValueError, match="授权"):
        freeze_contract(contract, ["ip/rtl"])
    with pytest.raises(ValueError, match="路径"):
        freeze_contract({**contract, "rtl": "../elsewhere.sv"}, ["ip"])


def test_role_output_uses_common_spec_and_independent_paths(tmp_path, monkeypatch, contract):
    calls = []

    def submit(prompt, schema, archive, **kwargs):
        calls.append((prompt, archive, kwargs["profile"]))
        text = "module counter; endmodule" if archive.name == "design" else "module counter_tb; endmodule"
        return {"schema_version": 1, "source_text": text, "requirements": ["REQ-001"]}

    monkeypatch.setattr(construction, "run_prompt", submit)
    design, verification = tmp_path / "design", tmp_path / "verification"
    design.mkdir()
    verification.mkdir()
    for root in (design, verification):
        proposal = construction.request_role(contract, root.name, root, trusted_local=True)
        construction.materialize_role(root, contract, root.name, proposal, ["ip"])
    assert (design / contract["rtl"]).is_file()
    assert (design / contract["rtl"]).read_text(encoding="utf-8").startswith("\x60timescale 1ns/1ps")
    assert (verification / contract["tb"]).read_text(encoding="utf-8").startswith("\x60timescale 1ns/1ps")
    assert not (design / contract["tb"]).exists()
    assert not (verification / contract["rtl"]).exists()
    target = load_target(verification / contract["config"], "smoke")
    assert target.sources == (verification / contract["rtl"], verification / contract["tb"])
    assert all("module counter; endmodule" not in prompt for prompt, _, _ in calls)


def test_candidate_requires_all_frozen_requirements(tmp_path, contract):
    with pytest.raises(ValueError, match="需求"):
        construction.materialize_role(
            tmp_path, contract, "design", {"schema_version": 1, "source_text": "synthetic", "requirements": []}, ["ip"]
        )
    assert not list(tmp_path.iterdir())
