# PyMTL3 Unified Simulation Benchmark Suite

This benchmark suite compares **pure-Python PyMTL3**, **`yo-rust-sim` (Rust + Cranelift SIMD JIT)**, **`sim_cpp` (C++17 + LLVM/GCC AOT `-O3`)**, **PyMTL3 Verilog → Verilator** (both CFFI-wrapped and standalone zero-Python `verilator-native`), and **PyMTL3 → Chisel 7 → CIRCT `firtool` → Verilator** across 13 workloads spanning small/medium RTL, five large-scale 514–8,001-block RTL topologies, wide 128-bit datapaths, dynamic combinational Strongly Connected Component (SCC) feedback rings, hybrid RTL+CL and pure CL RISC-V processors, and a 1–32-core five-stage pipelined RTL RISC-V multicore scalability study reproducing Mamba (DAC 2018).

Every engine runs in an isolated subprocess and is checked for **100% bit-exact output signature, memory hash, and committed instruction/cycle-count equality** against `py-default`.

## Directory Structure

| File | Role |
|---|---|
| `benchmarks/models.py` | 13 unified benchmark models (`pipeline_64`, `systolic_4x4`, `checksum_rtl`, `scc_arbiter_ring`, `proc_rtl_vvadd`, `proc_cl_vvadd`, `large_netlist_1000`, `pipeline_512`, `systolic_16x16`, `butterfly_256`, `large_netlist_4000`, `riscv_multicore_1`, `riscv_multicore_32`) |
| `benchmarks/multicore_riscv.py` | Pure-RTL 1–32-core five-stage TinyRV0 RISC-V multicore (`ProcRTL` + `NullXcelRTL` + `SimpleMemRTL`) running parallel integer matrix multiplication |
| `benchmarks/worker.py` | Isolated subprocess worker executing a single `(benchmark, engine)` pair with portable native CPU flags (`-mcpu=native` on Darwin arm64, `-march=native` on x86-64/Linux) |
| `benchmarks/run_benchmarks.py` | Orchestrates the unified 13-workload suite across all available engines and writes `results.json` and `RESULTS.md` |
| `benchmarks/multicore_study.py` | Runs the Mamba (DAC 2018) 1–32-core RISC-V scalability sweep (`C = 1, 2, 4, 8, 16, 32`) across 8 engines and writes `multicore_results.json` |
| `benchmarks/ablation_study.py` | Runs progressive optimization ablations (`R0..R5`, `C1..C5`) on the five large-scale topologies and design-size scaling (`N = 64..4000`), writing `ablation_results.json` |
| `benchmarks/RESULTS.md` | Human-readable summary tables of all refreshed measurements |

## Engines Compared

| Engine | Environment / PassGroup | Description |
|---|---|---|
| `py-default` | `PYMTL_BITS=1`, `DefaultPassGroup` | Pure-Python PyMTL3 reference simulator on CPython (baseline `1.0×`) |
| `py-mamba` | `PYMTL_BITS=1`, `Mamba2020` | PyMTL3 `Mamba2020` pass run on **CPython** *(see note below on CPython vs. PyPy)* |
| `py-verilator` | `PYMTL_BITS=1`, `VerilogTranslationImportPass` (`-O3`) | PyMTL3 RTL → SystemVerilog → Verilator `-O3` CFFI co-simulation |
| `verilator-native` | Standalone C++20 binary (`-O3`, portable `-mcpu=native`/`-march=native`) | Zero-Python standalone Verilator C++ driver (`clk=1; eval(); clk=0; eval()`) |
| `chisel-verilator` | `PYMTL_BITS=1`, `ChiselTranslationPass` + `ChiselToolchain` | PyMTL3 RTL → Chisel 7 (Scala) → CIRCT `firtool` → Verilator `-O3` CFFI co-simulation |
| `rust-runtime` | `RustSimPassGroup` + `pymtl3._rust` | `yo-rust-sim` zero-JIT Rust runtime + Rust `Bits` |
| `rust-compiled` | `RustCompiledPassGroup` + `pymtl3._rust` | `yo-rust-sim` in-process Cranelift SIMD Arena JIT (`sim_tick`) |
| `rust-compiled-batch` | `RustCompiledPassGroup` + `pymtl3._rust` | Same as `rust-compiled`, stepping pure-RTL models via fused zero-copy ping-pong `sim_tick_n(N)` |
| `cpp-runtime` | `PYMTL_CPP_BITS=1`, `CppSimPassGroup` | `sim_cpp` zero-compile C++17 runtime + `CppBits` |
| `cpp-compiled` | `PYMTL_CPP_BITS=1`, `CppCompiledPassGroup` | `sim_cpp` AOT C++17 `-O3` arena-backed kernels (`sim_tick`) |
| `cpp-compiled-batch` | `PYMTL_CPP_BITS=1`, `CppCompiledPassGroup` | Same as `cpp-compiled`, stepping pure-RTL models via fused zero-copy ping-pong `sim_tick_n(N)` |

> **Note on `py-mamba` (CPython vs. PyPy):** PyMTL3's `Mamba2020` trace-breaking and unrolling passes were originally co-designed for PyPy's tracing JIT paired with the custom RPython `mamba.Bits` interpreter module from DAC 2018. In this suite, `py-mamba` is executed on standard **CPython 3.10** (`PYMTL_BITS=1`), where it performs comparably to `py-default` (3.5K/s on 1-core RISC-V, 95/s on 32-core RISC-V). We also verified `Mamba2020` on stock PyPy 3.10.16 (macOS arm64, without the custom DAC'18 RPython `mamba.Bits` interpreter fork), which falls back to `PythonBits` and achieves ~1.3K/s on 1-core RISC-V.

> **Cross-Architecture Portability (macOS Apple Silicon & x86-64 / ARM64 Linux):** All compiler drivers (`CppCodegen.py`, `worker.py`, `multicore_study.py`, `ablation_study.py`) automatically select `-mcpu=native` on Darwin arm64 and `-march=native` on Linux/x86-64, and inspect executable code size via `size -m`/`otool -l` on macOS and `size -A` on Linux. Unavailable optional backends (`pymtl3._rust`, `_pymtl3_cpp_sim`, `verilator`, `scala-cli`/JDK) are automatically skipped.

## Building & Running

### 1. Build the Native Extensions (Rust and/or C++17)

```bash
# Build Rust extension (yo-rust-sim)
cargo build --release
# macOS:
cp target/release/lib_rust.dylib pymtl3/_rust.abi3.so
# Linux:
# cp target/release/lib_rust.so pymtl3/_rust.abi3.so

# Build C++17 extension (sim_cpp)
python pymtl3/passes/sim_cpp/build.py
```

### 2. Run the Verification Test Suites

```bash
pytest pymtl3/passes/sim_rust/ pymtl3/passes/backends/chisel/ pymtl3/passes/sim/ -q
PYMTL_CPP_BITS=1 pytest pymtl3/passes/sim_cpp/ -q
```

### 3. Run the Benchmarks

```bash
# Full unified 13-workload benchmark suite (writes benchmarks/results.json & RESULTS.md)
python benchmarks/run_benchmarks.py --repeats 3

# Run a subset of workloads or engines
python benchmarks/run_benchmarks.py --benches pipeline_64 riscv_multicore_32 \
  --engines py-default verilator-native rust-compiled-batch cpp-compiled-batch

# Mamba (DAC'18) 1..32-core RISC-V multicore scalability study (writes benchmarks/multicore_results.json)
python benchmarks/multicore_study.py --repeats 3

# Incremental ablation & N=64..4000 scaling study (writes benchmarks/ablation_results.json)
python benchmarks/ablation_study.py
```

Refreshed results are summarized in [RESULTS.md](RESULTS.md).
