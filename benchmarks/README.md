# PyMTL3 Unified Simulation Benchmark Suite

This benchmark suite compares **original Python PyMTL3**, **`yo-rust-sim` (Rust + Cranelift JIT)**, **`sim_cpp` (C++17 + AOT `-O3`)**, **PyMTL3 Verilog → Verilator**, and **PyMTL3 → Chisel 7 → CIRCT `firtool` → Verilator** across 7 diverse hardware workloads spanning pure RTL, wide 128-bit datapaths, dynamic combinational SCC loops, hybrid RTL+CL RISC-V processor co-simulation, pure CL simulation, and large-scale 1,000-stage netlists.

Every engine runs in an isolated subprocess and is checked for **bit-exact output signature / memory-image and cycle-count equality** against `py-default`.

## Engines Compared

| Engine | Environment / PassGroup | Description |
|---|---|---|
| `py-default` | `PYMTL_BITS=1`, `DefaultPassGroup` | Pure-Python PyMTL3 reference simulator (baseline `1.0×`) |
| `py-mamba` | `PYMTL_BITS=1`, `Mamba2020` | Pure-Python PyMTL3 Mamba trace-breaking pass on CPython |
| `py-verilator` | `PYMTL_BITS=1`, `VerilogTranslationImportPass` (`fast=True`) | PyMTL3 RTL → SystemVerilog → Verilator `-O3` CFFI co-simulation |
| `chisel-verilator` | `PYMTL_BITS=1`, `ChiselTranslationPass` + `ChiselToolchain` (`fast=True`) | PyMTL3 RTL → Chisel 7 (Scala) → CIRCT `firtool` → SystemVerilog → Verilator `-O3` CFFI co-simulation |
| `rust-runtime` | `RustSimPassGroup` + `pymtl3._rust` | `yo-rust-sim` Tier 1.5 zero-JIT Rust runtime + Rust `Bits` |
| `rust-compiled` | `RustCompiledPassGroup` + `pymtl3._rust` | `yo-rust-sim` Tier 2 in-process Cranelift JIT (`sim_tick`) |
| `rust-compiled-batch` | `RustCompiledPassGroup` + `pymtl3._rust` | Same as `rust-compiled`, stepping pure-RTL models via `sim_tick_n(N)` |
| `cpp-runtime` | `PYMTL_CPP_BITS=1`, `CppSimPassGroup` | `sim_cpp` Tier 1.5 zero-compile C++17 runtime + `CppBits` |
| `cpp-compiled` | `PYMTL_CPP_BITS=1`, `CppCompiledPassGroup` | `sim_cpp` Tier 2 AOT C++17 `-O3` fused kernels (`sim_tick`) |
| `cpp-compiled-batch` | `PYMTL_CPP_BITS=1`, `CppCompiledPassGroup` | Same as `cpp-compiled`, stepping pure-RTL models via `sim_tick_n(N)` |

Unavailable backends (if `pymtl3._rust`, `_pymtl3_cpp_sim`, `verilator`, or `scala-cli`/JDK are not installed) are automatically skipped.

## Workloads (`models.py`)

1. **`pipeline_64`** — 64-stage heterogeneous 32-bit ALU pipeline (`PipeStageRTL(0..63)` + `RegRst`) driven by an on-chip 32-bit LFSR and CRC sink (20,000 cycles).
2. **`systolic_4x4`** — 4×4 32-bit multiply-accumulate systolic array (16 PEs, 20,000 cycles).
3. **`checksum_rtl`** — 128-bit `ChecksumRTL` from `examples/ex02_cksum` (8 chained `StepUnit`s + 128-bit `PipeQueueRTL` + 16-bit/32-bit slicing, 20,000 cycles).
4. **`scc_arbiter_ring`** — 16-node combinational feedback ring exercising Kosaraju SCC scheduling and multi-iteration runtime fixed-point convergence (10,000 cycles). *(Skipped by `chisel-verilator` because CIRCT `firtool` enforces FIRRTL §2.3 static acyclicity.)*
5. **`proc_rtl_vvadd`** — Full 5-stage pipelined TinyRV0 RISC-V `ProcRTL` co-simulated with `MagicMemoryCL`, `TestSrcCL`, and `TestSinkCL` running `vvadd-unopt` (1,213 cycles).
6. **`proc_cl_vvadd`** — Pure cycle-level `ProcCL` + `MagicMemoryCL` running `vvadd-unopt` (1,212 cycles). *(Skipped by `py-verilator` and `chisel-verilator`.)*
7. **`large_netlist_1000`** — Large-scale 1,000-stage register+adder chain (2,001 update blocks, 1,000 flip-flops, 2,000 cycles), measuring both `apply()` latency and steady-state throughput.

## Building & Running

Build the optional native extensions (Rust and/or C++17):

```bash
# Build Rust extension (yo-rust-sim)
cargo build --release --manifest-path rust/Cargo.toml
# Copy target/release/lib_rust.{dylib,so} -> pymtl3/_rust.abi3.so

# Build C++17 extension (sim_cpp)
python pymtl3/passes/sim_cpp/build.py
```

Run the unified benchmark suite:

```bash
python benchmarks/run_benchmarks.py --repeats 3
```

Run a subset of workloads or engines:

```bash
python benchmarks/run_benchmarks.py --benches pipeline_64 proc_rtl_vvadd --engines py-default rust-compiled cpp-compiled chisel-verilator
```

Results are saved to [RESULTS.md](RESULTS.md) and [results.json](results.json).
