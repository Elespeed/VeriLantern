from verilantern.wave import list_signals, query_wave


def test_window_and_truncation(tmp_path):
    trace = tmp_path / "sample.vcd"
    trace.write_text(
        "$timescale 1 ns $end\n"
        "$scope module top $end\n"
        "$var wire 2 ! count [1:0] $end\n"
        "$var wire 1 % clk $end\n"
        "$upscope $end $enddefinitions $end\n"
        "$dumpvars b00 ! 0% $end\n"
        "#5 b01 ! 1%\n"
        "#10 b10 ! 0%\n"
        "#15 b11 ! 1%\n",
        encoding="utf-8",
    )
    assert list_signals(trace, "count", 1) == {
        "timescale": "1ns", "signals": ["top.count"], "truncated": False
    }

    exact = query_wave(trace, "top.count", 5, 10, 2)
    assert exact["value_before_start"] == "00"
    assert exact["changes"] == [{"tick": 5, "value": "01"}, {"tick": 10, "value": "10"}]
    assert not exact["truncated"]
    assert query_wave(trace, "top.count", 5, 15, 2)["truncated"]
