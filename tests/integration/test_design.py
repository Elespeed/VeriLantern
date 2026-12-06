import os
import shutil
import subprocess

import pytest

from verilantern.core.storage import create_project, create_task, init_workspace, read_doc
from verilantern.domains.digital_ic.construction import design_task


VERILATOR = os.environ.get("VERILATOR") or "verilator"


@pytest.mark.skipif(not shutil.which(VERILATOR), reason="Verilator is unavailable")
@pytest.mark.parametrize("kind", ["counter", "fifo"])
def test_separate_role_commits_simulate_a_new_design(tmp_path, kind, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base"], check=True)
    ws = init_workspace(tmp_path / "workspace")
    project = create_project(ws, "demo", repo, "digital_ic", ["ip"])
    task = create_task(ws, "demo", "fresh", "设计有同步复位的两位计数器")
    contract = {
        "schema_version": 1, "module": "count2", "verification_top": "count2_tb",
        "clock": "clk", "reset": "rst",
        "ports": [
            {"name": "clk", "direction": "input", "width": 1},
            {"name": "rst", "direction": "input", "width": 1},
            {"name": "count", "direction": "output", "width": 2},
        ],
        "requirements": [{"id": "REQ-001", "text": "高电平同步复位清零，否则每周期递增并回绕。"}],
        "rtl": "ip/rtl/count2.sv", "tb": "ip/test/count2_tb.sv", "config": "ip/sim/verilantern.toml",
        "target": "smoke", "seed": 123,
    }
    source = {
        "design": """module count2(input logic clk, rst, output logic [1:0] count);
    always_ff @(posedge clk) if (rst) count <= '0; else count <= count + 2'd1;
endmodule""",
        "verification": """module count2_tb;
    logic clk = 0, rst = 1;
    logic [1:0] count, expected = 0;
    int checks = 0;
    count2 dut (clk, rst, count);
    always #1 clk = ~clk;
    initial begin
        @(negedge clk);
        assert (count == 0) else $fatal(1, "reset");
        checks++;
        rst = 0;
        repeat (5) begin
            @(negedge clk);
            expected++;
            assert (count == expected) else $fatal(1, "increment");
            checks++;
        end
        $display("VL_CHECKS=%0d", checks);
        $display("PASS");
        $finish;
    end
endmodule""",
    }
    if kind == "fifo":
        contract.update(module="fifo2", verification_top="fifo2_tb",
                        rtl="ip/rtl/fifo2.sv", tb="ip/test/fifo2_tb.sv",
                        requirements=[{"id": "REQ-001", "text": "深度二，满时拒绝写入，空时拒绝读出，保持先入先出。"}])
        contract["ports"] = contract["ports"][:2] + [
            {"name": signal, "direction": direction, "width": width}
            for signal, direction, width in (("push", "input", 1), ("pop", "input", 1),
                                             ("din", "input", 8), ("dout", "output", 8),
                                             ("empty", "output", 1), ("full", "output", 1))
        ]
        source = {
            "design": """module fifo2(input logic clk, rst, push, pop,
    input logic [7:0] din, output logic [7:0] dout, output logic empty, full);
    logic [7:0] data[2];
    logic r, w;
    logic [1:0] size;
    assign empty = size == 0;
    assign full = size == 2;
    always_ff @(posedge clk) begin
        if (rst) begin r <= 0; w <= 0; size <= 0; dout <= 0; end
        else begin
            if (push && !full) begin data[w] <= din; w <= !w; end
            if (pop && !empty) begin dout <= data[r]; r <= !r; end
            case ({push && !full, pop && !empty})
                2'b10: size <= size + 1;
                2'b01: size <= size - 1;
                default: size <= size;
            endcase
        end
    end
endmodule""",
            "verification": """module fifo2_tb;
    logic clk = 0, rst = 1, push = 0, pop = 0, empty, full;
    logic [7:0] din = 0, dout;
    int checks = 0;
    fifo2 dut (clk, rst, push, pop, din, dout, empty, full);
    always #1 clk = ~clk;
    initial begin
        @(negedge clk);
        assert (empty) else $fatal(1, "reset");
        checks++;
        rst = 0;
        push = 1; din = 8'hA5;
        @(negedge clk); din = 8'h6C;
        @(negedge clk);
        assert (full) else $fatal(1, "full");
        checks++; din = 8'hFF;
        @(negedge clk); push = 0; pop = 1;
        @(negedge clk);
        assert (dout == 8'hA5) else $fatal(1, "first");
        checks++;
        @(negedge clk);
        assert (dout == 8'h6C && empty) else $fatal(1, "second and empty");
        checks++;
        $display("VL_CHECKS=%0d", checks);
        $display("PASS");
        $finish;
    end
endmodule""",
        }
    archives = []

    def submit(frozen, role, archive, **kwargs):
        assert frozen == contract
        archives.append(archive)
        return {"schema_version": 1, "source_text": source[role], "requirements": ["REQ-001"]}

    outcome = design_task(ws, task, project, contract, verilator=VERILATOR, provider=submit)
    assert outcome["status"] == "evaluated", outcome
    assert outcome["acceptance"] == "unknown"
    assert len(set(archives)) == 2
    assert len({item["commit"] for item in outcome["candidates"]}) == 2
    evidence = read_doc(task / outcome["evaluation"])
    assert evidence["snapshot"]["commit"] == outcome["integration"]["commit"]
    assert not (repo / "ip").exists()
    assert design_task(ws, task, project, contract, verilator=VERILATOR, provider=submit) == outcome
    if kind == "counter":
        from verilantern.agents import review
        from verilantern.domains.digital_ic.delivery import deliver, integrate
        from verilantern.domains.digital_ic.matrix import run_matrix

        def accepted(request, *_args, **_kwargs):
            assert len(request["tool_evidence"]) == 2
            assert all(item["checks"] > 0 for item in request["tool_evidence"].values())
            return {"schema_version": 1, "verdict": "approve", "findings": [],
                    "uncovered_requirements": [],
                    "evidence_refs": {"REQ-001": request["allowed_refs"]},
                    "limitations": []}

        stages = [{"id": stage, "simulator": "verilator", "required": True, "depends_on": dependencies,
                   "cases": [{"id": "counter", "config": contract["config"], "target": "smoke", "seeds": [seed]}]}
                  for stage, dependencies, seed in (("evaluation", [], 42), ("regression", ["evaluation"], 43))]
        matrix = run_matrix(ws, task, project, {"schema_version": 1, "stages": stages},
                            executable=VERILATOR, trusted_local=True)
        assert matrix["status"] == "pass"
        monkeypatch.setattr(review, "review", accepted)
        result = deliver(ws, task, project, contract["requirements"], executable=VERILATOR,
                         trusted_local=True)
        assert result["integration_status"] == "ready", result
        assert integrate(ws, task, project)["status"] == "conflict"
        subprocess.run(["git", "-C", str(repo), "switch", "--detach"], check=True)
        assert integrate(ws, task, project)["status"] == "merged"
        assert read_doc(task / "result.json")["integration_status"] == "merged"
