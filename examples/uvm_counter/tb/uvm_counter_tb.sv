interface counter_if(input logic clk);
    logic reset_n = 0;
    logic [7:0] count;
endinterface

package counter_tests;
    import uvm_pkg::*;
    `include "uvm_macros.svh"

    class counter_scoreboard extends uvm_component;
        `uvm_component_utils(counter_scoreboard)

        function new(string name, uvm_component parent);
            super.new(name, parent);
        endfunction

        function void check_count(logic [7:0] observed, logic [7:0] expected);
            if (observed !== expected)
                `uvm_error("COUNT_MISMATCH",
                           $sformatf("Expected %0d, observed %0d", expected, observed))
        endfunction
    endclass

    class counter_smoke extends uvm_test;
        `uvm_component_utils(counter_smoke)

        virtual counter_if bus;
        counter_scoreboard scoreboard;
        logic [7:0] expected = 8'd3;

        function new(string name, uvm_component parent);
            super.new(name, parent);
        endfunction

        function void build_phase(uvm_phase phase);
            super.build_phase(phase);
            if (!uvm_config_db#(virtual counter_if)::get(this, "", "bus", bus))
                `uvm_fatal("NO_BUS", "counter_if was not configured")
            scoreboard = counter_scoreboard::type_id::create("scoreboard", this);
        endfunction

        task run_phase(uvm_phase phase);
            phase.raise_objection(this);
            @(negedge bus.clk);
            bus.reset_n = 1;
            repeat (3) @(negedge bus.clk);
            scoreboard.check_count(bus.count, expected);
            phase.drop_objection(this);
        endtask
    endclass

    class counter_bad_expectation extends counter_smoke;
        `uvm_component_utils(counter_bad_expectation)

        function new(string name, uvm_component parent);
            super.new(name, parent);
            expected = 8'd4;
        endfunction
    endclass
endpackage

module uvm_counter_tb;
    timeunit 1ns;
    timeprecision 1ps;

    import uvm_pkg::*;
    import counter_tests::*;

    logic clk = 0;
    counter_if bus(clk);
    counter dut (.clk, .reset_n(bus.reset_n), .count(bus.count));

    always #5ns clk = ~clk;

    initial begin
        uvm_config_db#(virtual counter_if)::set(null, "uvm_test_top", "bus", bus);
        run_test();
    end
endmodule
