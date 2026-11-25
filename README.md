# VeriLantern

VeriLantern runs Verilator test cases and records the evidence needed to investigate and reproduce a failure. Each invocation saves the actual command arguments, tool version, filelist, logs, and a small JSON result. The companion AI skill uses those files to locate a failure and check the result after a fix.

## Quick start

Use Python 3.10+, GNU Make, a C++ compiler with coroutine support, and Verilator 5.048 or newer. The examples can run on Linux or inside WSL. The UVM example uses Verilator 5.052 or newer and the Accellera UVM 2020.3.2 reference implementation.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'

verilantern run smoke --config examples/counter/verilantern.toml
verilantern run lint --config examples/counter/verilantern.toml
make -f make/verilantern.mk TB=smoke VERILANTERN_CONFIG=examples/counter/verilantern.toml run-batch
```

The `bad_expectation` target in the counter example intentionally fails an assertion. Its result points to the simulation log and the assertion text.

```sh
verilantern run bad_expectation --config examples/counter/verilantern.toml
```

## Bring your own project

Put a `verilantern.toml` at your project root or pass its location with `--config`. Each target has its own name, so several cases can share a testbench and use different runtime arguments.

```toml
version = 1

[targets.fifo_smoke]
top = "fifo_tb"
filelists = ["sim/fifo.f"]
include_dirs = ["rtl/include"]
run_args = ["+TRANSACTIONS=100"]
seed = 24
run_timeout = 30
```

| Field | Purpose |
| --- | --- |
| `mode`, `top` | Default mode is `simulation`, which requires a top module. Use `mode = "lint"` for a static check. |
| `filelists`, `sources` | Existing Verilator filelists and ordered explicit source paths. Filelists use native `-F`, which resolves their internal paths relative to the filelist. |
| `include_dirs`, `library_dirs` | Header include paths and Verilator module search directories. |
| `build_args`, `run_args` | Additional Verilator compiler arguments and simulation arguments, each as an array of separate arguments. |
| `runtime_files` | Project-relative files staged inside the run directory with the same relative paths. Use this for memory images and other runtime inputs. |
| `trace_file` | A run-relative VCD path. The testbench supplies the matching dump filename and calls the dump tasks. |
| `reporter` | `markers` expects a line beginning with `PASS` and treats `FAIL` as an error. Use `exit_code` for exit-status-only testbenches, or `uvm` for UVM reports. |
| `uvm_test`, `seed` | Optional UVM test class and deterministic Verilator seed. Selecting a UVM test class enables the UVM reporter by default. |
| `jobs`, `build_timeout`, `run_timeout` | Build job count and per-stage timeout in seconds. |

Source paths in the TOML resolve from the directory containing the configuration. Source paths can contain environment variables such as `${UVM_HOME}`. Builds run from the configuration directory. Simulation runs from its own artifact directory, so concurrent runs can write the same relative output filename. Set `VERILATOR` or pass `--verilator` to select a specific executable.

## Read the evidence

The CLI prints a one-line JSON summary with the path to `result.json`. By default the run artifacts go under the configuration directory.

```text
.verilantern/runs/<target>/<run-id>/
├── result.json
├── resolved.f
├── build.log
├── sim.log       # When simulation starts
├── trace.vcd     # When the configured waveform is emitted
└── build/
```

`result.json` records the schema version, outcome, phase, diagnostics with log line numbers, and the argument list and working directory for each executed stage. `resolved.f` is the generated input list passed to Verilator, including references to any project filelists. Reproduction uses the recorded inputs with the same source and library revisions. Artifact paths in the result are relative to the run directory. See the [result schema](src/verilantern/schemas/result-v1.schema.json).

Run these commands with the path printed by the CLI. VCD time bounds are integer ticks in the file's declared timescale.

```sh
verilantern inspect path/to/result.json
verilantern signals path/to/trace.vcd --match count
verilantern wave path/to/trace.vcd counter_tb.count --start 0 --end 40000 --limit 12
```

Exit codes are `0` for pass, `1` for failure, `2` for invalid CLI input or configuration, and `3` for an inconclusive run. The [VeriLantern Debug skill](skills/verilantern-debug/SKILL.md) explains how to use the result, logs and wave queries in an AI-assisted debug session.

## UVM example

Set `UVM_HOME` to the extracted Accellera library directory containing `src/uvm_pkg.sv`. The example shares one DUT and one UVM top across two test classes. The second case intentionally reports a scoreboard error.

```sh
export UVM_HOME=/path/to/1800.2-2020.3.2
verilantern run uvm_smoke --config examples/uvm_counter/verilantern.toml
verilantern run uvm_scoreboard_error --config examples/uvm_counter/verilantern.toml
```

The UVM reporter records the selected test and severity counts. A passing run requires successful execution, confirmation of the requested test class, and a final summary with zero errors and fatals. Compatibility depends on the UVM and Verilator versions and the features exercised by the project. [Accellera UVM downloads](https://accellera.org/downloads/standards/uvm) · [Verilator UVM support](https://github.com/verilator/verilator/issues/1538)

## Tests

```sh
python -m pytest -q
```

`tests/unit/` covers parsers and verdicts. `tests/integration/` runs the CLI against Verilator and checks the generated artifacts. `tests/cases/` holds input and expected-result fixtures for dedicated cases. Set `UVM_HOME` to include the UVM integration tests. The basic integration suite also covers a lint target without a testbench, a missing RTL module, and an assertion failure.
