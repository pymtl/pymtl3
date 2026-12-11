# PyMTL3 Simulation Engine Benchmark Suite

This benchmark suite compares PyMTL3's original Python simulation engines against the C++17 simulation engine across 7 diverse hardware workloads spanning pure RTL, wide-bitwidth datapaths, dynamic combinational SCC loops, hybrid RTL+CL processor co-simulation, pure CL simulation, and large-scale netlists.

## Engines Compared

| Engine | Configuration | Description |
|---|---|---|
| `py-default` | `DefaultPassGroup` + `PythonBits` | Upstream PyMTL3 default Python simulator (baseline `1.0×`) |
| `py-mamba` | `Mamba2020` + `PythonBits` | Upstream PyMTL3 Mamba trace-breaking pass on CPython |
| `py-verilator` | `VerilogTranslationImportPass` (`fast=True`, `-O3`) + `DefaultPassGroup` | Upstream PyMTL3 RTL → SystemVerilog → Verilator CFFI path (skipped automatically if `verilator` is not in `PATH` or on pure-CL models) |
| `cpp-runtime` | `CppSimPassGroup` + `CppBits` | Zero-compile-latency C++17 runtime engine + native `Bits` |
| `cpp-compiled` | `CppCompiledPassGroup` + `CppBits` | C++17 runtime + native compiled RTL kernels & fused segments (`sim_tick`) |
| `cpp-compiled-batch` | `CppCompiledPassGroup` + `CppBits` | Same as `cpp-compiled`, stepping pure-RTL models via `sim_tick_n(N)` |

## Workloads (`models.py`)

1. **`pipeline_64`** — 64-stage 32-bit ALU pipeline (`PipeStageRTL` + `RegRst`) driven by an on-chip 32-bit LFSR and CRC sink (20,000 cycles).
2. **`systolic_4x4`** — 4×4 32-bit multiply-accumulate systolic array (16 PEs, 20,000 cycles).
3. **`checksum_rtl`** — 128-bit `ChecksumRTL` from `examples/ex02_cksum` (8 chained `StepUnit`s + 128-bit `PipeQueueRTL` + 16-bit/32-bit slicing, 20,000 cycles).
4. **`scc_arbiter_ring`** — 16-node combinational feedback ring exercising Kosaraju SCC scheduling and multi-iteration runtime fixed-point convergence (10,000 cycles).
5. **`proc_rtl_vvadd`** — Full 5-stage pipelined TinyRV0 RISC-V `ProcRTL` co-simulated with `MagicMemoryCL`, `TestSrcCL`, and `TestSinkCL` running `vvadd-unopt` (1,213 cycles).
6. **`proc_cl_vvadd`** — Pure cycle-level `ProcCL` + `MagicMemoryCL` running `vvadd-unopt` (1,212 cycles).
7. **`large_netlist_1000`** — Large-scale 1,000-stage register+adder chain (2,001 update blocks, 1,000 flip-flops, 2,000 cycles), measuring both `apply()` latency and steady-state throughput.

## Running the Benchmarks

First build the C++17 extension:

```bash
python pymtl3/passes/sim_cpp/build.py
```

Then run the full suite (each engine runs in an isolated subprocess with deterministic cross-engine output signature verification):

```bash
python benchmarks/run_benchmarks.py --repeats 3
```

Run a subset of workloads:

```bash
python benchmarks/run_benchmarks.py --benches pipeline_64 proc_rtl_vvadd --repeats 3
```

Results are saved to [RESULTS.md](RESULTS.md) and [results.json](results.json).
