---
name: verilantern-debug
description: Investigate RTL build, lint, simulation, or UVM failures with VeriLantern result JSON, targeted log excerpts, and bounded VCD queries.
---

# VeriLantern Debug

在仓库内登记任务与交付证据时，使用[工程管理 Skill](../verilantern-engineering/SKILL.md)。

1. For an existing run, use `verilantern inspect <run-directory-or-result.json>`. If reproduction is needed, run `verilantern run <target> --config <config>` from the HDL project or use its documented Make wrapper. Save the JSON result path printed by the CLI.
2. Check the result's `status`, `phase`, and `reason`. Open the diagnostic's log near its one-based line number. For build failures, start with the first compiler diagnostic and consult `resolved.f` and the recorded build argv for the actual include paths, filelists, and top. For timeouts, use the recorded stage and log to locate the last event or checkpoint. Treat an `unknown` verdict as missing evidence.
3. For UVM runs, check the requested class, observed class, and report counts. Use the first error or fatal and its component path to locate the scoreboard, driver, or assertion that reported it.
4. For timing questions, use `verilantern signals <trace> --match <name>`, then `verilantern wave <trace> <full-name> --start <tick> --end <tick> --limit 30`. Interpret tick values using the returned timescale. Use the value before the window to establish the initial state. If the output is truncated, narrow the window or query a single signal.
5. Verify a proposed repair with the same target, seed, and runtime arguments. Compare the failure evidence from the original run against the new result. Cite log paths and line numbers or waveform signal names and ticks. Mark any unconfirmed causal explanation as a hypothesis.
