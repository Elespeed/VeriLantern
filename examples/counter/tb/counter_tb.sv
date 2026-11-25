module counter_tb;
    timeunit 1ns;
    timeprecision 1ps;

    logic clk = 0;
    logic reset_n = 0;
    logic [7:0] count;
    logic [7:0] expected;
    counter dut (.clk, .reset_n, .count);

    always #5ns clk = ~clk;

    initial begin
        $dumpfile("trace.vcd");
        $dumpvars(0, counter_tb);
        @(negedge clk);
        reset_n = 1;
        repeat (3) @(negedge clk);
        expected = $test$plusargs("BAD_EXPECTATION") ? 8'd4 : 8'd3;
        assert (count == expected)
            else $fatal(1, "counter expected %0d, got %0d", expected, count);
        $display("PASS counter");
        $finish;
    end
endmodule
