from verilantern.wave import query_wave
import pytest


def test_malformed_timestamp_names_the_vcd_token(tmp_path):
    trace = tmp_path / "bad.vcd"
    trace.write_text(
        "$var wire 1 ! clk $end\n$enddefinitions $end\n#bogus\n1!\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"VCD.*#bogus"):
        query_wave(trace, "clk", 0, 10, 5)
