import pytest

from verilantern.wave import query_wave


@pytest.mark.parametrize("token", ["#bogus", "#1_0", "#+2", "#-2", "#١", "#"])
def test_malformed_timestamp_names_the_vcd_token(tmp_path, token):
    trace = tmp_path / "bad.vcd"
    trace.write_text(
        f"$var wire 1 ! clk $end\n$enddefinitions $end\n{token}\n1!\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as error:
        query_wave(trace, "clk", 0, 10, 5)
    assert "VCD" in str(error.value) and token in str(error.value)
