# PyMTL3 Unified Simulation Benchmark Results (Python vs Rust vs C++17 vs Verilator vs Chisel)

- **Environment**: Python 3.10.20, arm64, macOS-27.2.1-arm64-arm-64bit
- **Toolchains**: Verilator 5.054 2026-11-01 rev vUNKNOWN-built20261101 | rustc 1.100.1 (20ddd0171 2026-11-25) (Homebrew) | Chisel 7.17.0 (CIRCT firtool-1.162.0)
- **Methodology**: median of 3 steady-state runs per configuration in isolated subprocesses; bit-exact output signature verified across all engines on every workload.
- **Engines**:
  - `py-default` / `py-mamba`: Pure-Python PyMTL3 (`DefaultPassGroup` / `Mamba2020`, `PYMTL_BITS=1`)
  - `py-verilator`: PyMTL3 `VerilogTranslationImportPass` (`-O3`) + `DefaultPassGroup`
  - `chisel-verilator`: PyMTL3 `ChiselTranslationPass` → `scala-cli` + Chisel 7 + CIRCT `firtool` → `VerilogVerilatorImportPass` (`-O3`) + `DefaultPassGroup`
  - `rust-runtime` / `rust-compiled` / `rust-compiled-batch`: `yo-rust-sim` (`RustSimPassGroup` zero-JIT / `RustCompiledPassGroup` Cranelift JIT `sim_tick` & `sim_tick_n`)
  - `cpp-runtime` / `cpp-compiled` / `cpp-compiled-batch`: `sim_cpp` (`CppSimPassGroup` zero-compile / `CppCompiledPassGroup` AOT C++17 `-O3` `sim_tick` & `sim_tick_n`)

## 1. Per-Cycle `sim_tick()` Throughput (Cycles / Second & Speedup vs `py-default`)

| Benchmark | Type | Cycles | `py-default` | `py-mamba` | `rust-runtime` | `cpp-runtime` | `rust-compiled` | `cpp-compiled` | `py-verilator` (-O3) | `chisel-verilator` (-O3) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | pure_rtl | 20,000 | 3.4K/s (1.0x) | 3.4K/s (**1.0x**) | 19.8K/s (**5.9x**) | 49.8K/s (**14.8x**) | 7.84M/s (**2332.6x**) | 8.43M/s (**2507.7x**) | 483.4K/s (**143.9x**) | 441.6K/s (**131.4x**) |
| `systolic_4x4` | pure_rtl | 20,000 | 22.2K/s (1.0x) | 22.5K/s (**1.0x**) | 89.5K/s (**4.0x**) | 146.9K/s (**6.6x**) | 12.60M/s (**568.2x**) | 10.67M/s (**481.5x**) | 464.1K/s (**20.9x**) | 479.1K/s (**21.6x**) |
| `checksum_rtl` | pure_rtl | 20,000 | 14.5K/s (1.0x) | 14.5K/s (**1.0x**) | 107.8K/s (**7.5x**) | 211.7K/s (**14.6x**) | 7.18M/s (**496.5x**) | 11.15M/s (**771.2x**) | 472.0K/s (**32.7x**) | 471.3K/s (**32.6x**) |
| `scc_arbiter_ring` | pure_rtl | 10,000 | 3.5K/s (1.0x) | 3.7K/s (**1.1x**) | 57.4K/s (**16.3x**) | 33.7K/s (**9.6x**) | 8.49M/s (**2417.8x**) | 6.48M/s (**1843.0x**) | 470.2K/s (**133.8x**) | — |
| `proc_rtl_vvadd` | proc | 1,213 | 5.4K/s (1.0x) | 6.0K/s (**1.1x**) | 17.6K/s (**3.2x**) | 26.0K/s (**4.8x**) | 47.5K/s (**8.7x**) | 50.5K/s (**9.3x**) | 6.8K/s (**1.2x**) | 6.6K/s (**1.2x**) |
| `proc_cl_vvadd` | proc | 1,212 | 17.6K/s (1.0x) | 24.2K/s (**1.4x**) | 30.9K/s (**1.8x**) | 33.9K/s (**1.9x**) | 33.5K/s (**1.9x**) | 36.4K/s (**2.1x**) | — | — |
| `large_netlist_1000` | pure_rtl | 2,000 | 560/s (1.0x) | 547/s (**1.0x**) | 1.7K/s (**3.0x**) | 2.2K/s (**4.0x**) | 236.6K/s (**422.2x**) | 258.2K/s (**460.6x**) | 447.5K/s (**798.4x**) | 442.8K/s (**790.0x**) |

## 2. Batched Pure-RTL `sim_tick_n(N)` Throughput (Zero Per-Cycle Python Overhead)

| Benchmark | Cycles | `py-default` | `rust-compiled` (`sim_tick_n`) | `cpp-compiled` (`sim_tick_n`) | `py-verilator` (`sim_tick`) | `chisel-verilator` (`sim_tick`) |
|---|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 20,000 | 3.4K/s (1.0x) | 14.62M/s (**4350.9x**) | 9.73M/s (**2896.6x**) | 483.4K/s (**143.9x**) | 441.6K/s (**131.4x**) |
| `systolic_4x4` | 20,000 | 22.2K/s (1.0x) | 22.19M/s (**1001.0x**) | 12.72M/s (**573.5x**) | 464.1K/s (**20.9x**) | 479.1K/s (**21.6x**) |
| `checksum_rtl` | 20,000 | 14.5K/s (1.0x) | 17.21M/s (**1190.6x**) | 13.82M/s (**956.2x**) | 472.0K/s (**32.7x**) | 471.3K/s (**32.6x**) |
| `scc_arbiter_ring` | 10,000 | 3.5K/s (1.0x) | 19.58M/s (**5573.0x**) | 7.40M/s (**2106.6x**) | 470.2K/s (**133.8x**) | — |
| `large_netlist_1000` | 2,000 | 560/s (1.0x) | 277.2K/s (**494.6x**) | 263.5K/s (**470.1x**) | 447.5K/s (**798.4x**) | 442.8K/s (**790.0x**) |

## 3. Elaboration + Compilation (`apply()`) Latency & Compiled Block Coverage

| Benchmark | `py-default` | `rust-runtime` | `rust-compiled` (JIT) | `cpp-runtime` | `cpp-compiled` (cold / cached) | `py-verilator` (cold / cached) | `chisel-verilator` (cold / cached) | Rust / C++ RTL Blocks |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 9.6 ms | 8.9 ms | 22.2 ms | 8.9 ms | 288 / 10.9 ms | 2202 / 49.0 ms | 5641 / 2234.5 ms | 129/129 / 129/129 |
| `systolic_4x4` | 2.6 ms | 2.3 ms | 6.0 ms | 2.3 ms | 151 / 3.1 ms | 2161 / 13.5 ms | 3121 / 2143.6 ms | 34/34 / 34/34 |
| `checksum_rtl` | 2.6 ms | 2.3 ms | 4.7 ms | 2.3 ms | 125 / 2.7 ms | 2165 / 10.8 ms | 3220 / 2143.8 ms | 15/15 / 15/15 |
| `scc_arbiter_ring` | 1.9 ms | 1.6 ms | 4.7 ms | 1.6 ms | 102 / 2.2 ms | 2140 / 9.1 ms | — | 18/18 / 18/18 |
| `proc_rtl_vvadd` | 14.1 ms | 11.9 ms | 28.2 ms | 12.0 ms | 286 / 14.7 ms | 2420 / 49.4 ms | 4419 / 2302.6 ms | 79/97 / 79/97 |
| `proc_cl_vvadd` | 4.4 ms | 4.2 ms | 6.0 ms | 4.2 ms | 99 / 4.8 ms | — | — | 9/24 / 9/24 |
| `large_netlist_1000` | 94.0 ms | 98.3 ms | 198.8 ms | 96.5 ms | 7314 / 117.2 ms | 2971 / 414.8 ms | 4708 / 2753.5 ms | 2001/2001 / 2001/2001 |

> **Notes**:
> - `proc_cl_vvadd` is pure cycle-level (CL) Python and cannot be translated to SystemVerilog/Chisel (`—`).
> - `scc_arbiter_ring` contains a static combinational ring broken dynamically at runtime; Chisel translates it to valid Scala, while CIRCT `firtool` rejects static combinational cycles per FIRRTL Specification §2.3 (`—`).
> - Every engine that ran on a given workload produced the **exact same bit-level output signature / memory hash and cycle count** as `py-default`.
