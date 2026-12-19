# PyMTL3 Unified Simulation Benchmark Results (Python vs Rust vs C++17 vs Verilator vs Chisel)

- **Environment**: Python 3.10.20, arm64, macOS-27.2.1-arm64-arm-64bit
- **Toolchains**: Verilator 5.054 2026-11-01 rev vUNKNOWN-built20261101 | rustc 1.100.1 (20ddd0171 2026-11-25) (Homebrew) | Chisel 7.17.0 (CIRCT firtool-1.162.0)
- **Methodology**: median of 3 steady-state runs per configuration in isolated subprocesses; bit-exact output signature verified across all engines on every workload.
- **Engines**:
  - `py-default` / `py-mamba` (CPython): Pure-Python PyMTL3 (`DefaultPassGroup` / `Mamba2020`, `PYMTL_BITS=1` on CPython; note that `Mamba2020` was co-designed for PyPy's tracing JIT + RPython `Bits` in DAC'18, so on CPython `py-mamba` matches `py-default`)
  - `py-verilator`: PyMTL3 `VerilogTranslationImportPass` (`-O3`) + `DefaultPassGroup`
  - `chisel-verilator`: PyMTL3 `ChiselTranslationPass` → `scala-cli` + Chisel 7 + CIRCT `firtool` → `VerilogVerilatorImportPass` (`-O3`) + `DefaultPassGroup`
  - `rust-runtime` / `rust-compiled` / `rust-compiled-batch`: `yo-rust-sim` (`RustSimPassGroup` zero-JIT / `RustCompiledPassGroup` Cranelift JIT `sim_tick` & `sim_tick_n`)
  - `cpp-runtime` / `cpp-compiled` / `cpp-compiled-batch`: `sim_cpp` (`CppSimPassGroup` zero-compile / `CppCompiledPassGroup` AOT C++17 `-O3` `sim_tick` & `sim_tick_n`)

## 1. Per-Cycle `sim_tick()` Throughput (Cycles / Second & Speedup vs `py-default`)

| Benchmark | Type | Cycles | `py-default` | `py-mamba` (CPython) | `rust-runtime` | `cpp-runtime` | `rust-compiled` | `cpp-compiled` | `py-verilator` (-O3) | `chisel-verilator` (-O3) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | pure_rtl | 20,000 | 3.3K/s (1.0x) | 3.3K/s (**1.0x**) | 19.9K/s (**6.0x**) | 48.5K/s (**14.6x**) | 23.40M/s (**7053.5x**) | 11.71M/s (**3530.8x**) | 473.9K/s (**142.9x**) | 466.8K/s (**140.7x**) |
| `systolic_4x4` | pure_rtl | 20,000 | 21.4K/s (1.0x) | 21.6K/s (**1.0x**) | 85.5K/s (**4.0x**) | 145.2K/s (**6.8x**) | 23.78M/s (**1112.7x**) | 29.15M/s (**1363.5x**) | 463.5K/s (**21.7x**) | 462.0K/s (**21.6x**) |
| `checksum_rtl` | pure_rtl | 20,000 | 15.6K/s (1.0x) | 15.6K/s (**1.0x**) | 100.7K/s (**6.5x**) | 206.5K/s (**13.3x**) | 11.87M/s (**762.0x**) | 30.58M/s (**1962.6x**) | 441.5K/s (**28.3x**) | 456.2K/s (**29.3x**) |
| `scc_arbiter_ring` | pure_rtl | 10,000 | 3.5K/s (1.0x) | 3.5K/s (**1.0x**) | 58.9K/s (**16.9x**) | 35.5K/s (**10.2x**) | 12.03M/s (**3459.8x**) | 13.44M/s (**3862.8x**) | 453.6K/s (**130.4x**) | — |
| `proc_rtl_vvadd` | proc | 1,213 | 5.8K/s (1.0x) | 5.9K/s (**1.0x**) | 17.3K/s (**3.0x**) | 25.4K/s (**4.4x**) | 48.3K/s (**8.4x**) | 50.1K/s (**8.7x**) | 6.8K/s (**1.2x**) | 6.8K/s (**1.2x**) |
| `proc_cl_vvadd` | proc | 1,212 | 17.9K/s (1.0x) | 23.6K/s (**1.3x**) | 30.4K/s (**1.7x**) | 32.6K/s (**1.8x**) | 32.9K/s (**1.8x**) | 36.6K/s (**2.1x**) | — | — |
| `large_netlist_1000` | pure_rtl | 2,000 | 528/s (1.0x) | 534/s (**1.0x**) | 1.8K/s (**3.4x**) | 2.2K/s (**4.2x**) | 9.23M/s (**17473.9x**) | 10.50M/s (**19874.0x**) | 492.4K/s (**932.0x**) | 471.7K/s (**892.9x**) |
| `pipeline_512` | pure_rtl | 5,000 | 396/s (1.0x) | 404/s (**1.0x**) | 2.1K/s (**5.4x**) | 4.8K/s (**12.2x**) | 9.61M/s (**24278.7x**) | 11.45M/s (**28902.2x**) | 455.6K/s (**1150.5x**) | 413.0K/s (**1042.8x**) |
| `systolic_16x16` | pure_rtl | 5,000 | 1.5K/s (1.0x) | 1.5K/s (**1.0x**) | 5.2K/s (**3.5x**) | 8.5K/s (**5.8x**) | 4.39M/s (**2976.7x**) | 9.60M/s (**6504.9x**) | 433.9K/s (**294.0x**) | 426.1K/s (**288.7x**) |
| `butterfly_256` | pure_rtl | 5,000 | 698/s (1.0x) | 656/s (**0.9x**) | 2.9K/s (**4.2x**) | 5.1K/s (**7.3x**) | 5.01M/s (**7175.4x**) | 7.31M/s (**10478.4x**) | 391.3K/s (**560.6x**) | 450.2K/s (**645.1x**) |
| `large_netlist_4000` | pure_rtl | 1,000 | 129/s (1.0x) | 124/s (**1.0x**) | 442/s (**3.4x**) | 551/s (**4.3x**) | 3.01M/s (**23423.2x**) | 3.48M/s (**27033.2x**) | 439.5K/s (**3415.2x**) | 433.6K/s (**3369.0x**) |
| `riscv_multicore_1` | pure_rtl | 2,000 | 3.5K/s (1.0x) | 3.3K/s (**1.0x**) | 14.6K/s (**4.2x**) | 29.1K/s (**8.4x**) | 10.97M/s (**3179.4x**) | 13.33M/s (**3863.9x**) | 326.5K/s (**94.6x**) | 316.3K/s (**91.7x**) |
| `riscv_multicore_32` | pure_rtl | 500 | 102/s (1.0x) | 98/s (**1.0x**) | 493/s (**4.8x**) | 921/s (**9.0x**) | 784.2K/s (**7687.8x**) | 707.3K/s (**6934.8x**) | 192.0K/s (**1882.1x**) | 140.1K/s (**1373.3x**) |

## 2. Batched Pure-RTL `sim_tick_n(N)` Throughput (Zero Per-Cycle Python Overhead)

| Benchmark | Cycles | `py-default` | `rust-compiled` (`sim_tick_n`) | `cpp-compiled` (`sim_tick_n`) | `py-verilator` (`sim_tick`) | `verilator-native` (C++) | `chisel-verilator` (`sim_tick`) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 20,000 | 3.3K/s (1.0x) | 136.87M/s (**41260.9x**) | 135.02M/s (**40701.5x**) | 473.9K/s (**142.9x**) | 26.10M/s (**7868.0x**) | 466.8K/s (**140.7x**) |
| `systolic_4x4` | 20,000 | 21.4K/s (1.0x) | 140.31M/s (**6564.0x**) | 161.50M/s (**7555.0x**) | 463.5K/s (**21.7x**) | 29.28M/s (**1369.9x**) | 462.0K/s (**21.6x**) |
| `checksum_rtl` | 20,000 | 15.6K/s (1.0x) | 20.05M/s (**1286.5x**) | 146.32M/s (**9389.8x**) | 441.5K/s (**28.3x**) | 28.41M/s (**1822.9x**) | 456.2K/s (**29.3x**) |
| `scc_arbiter_ring` | 10,000 | 3.5K/s (1.0x) | 19.62M/s (**5639.7x**) | 26.93M/s (**7742.6x**) | 453.6K/s (**130.4x**) | 17.28M/s (**4968.2x**) | — |
| `large_netlist_1000` | 2,000 | 528/s (1.0x) | 29.49M/s (**55829.0x**) | 28.06M/s (**53123.1x**) | 492.4K/s (**932.0x**) | 15.63M/s (**29583.5x**) | 471.7K/s (**892.9x**) |
| `pipeline_512` | 5,000 | 396/s (1.0x) | 17.86M/s (**45105.7x**) | 20.70M/s (**52263.4x**) | 455.6K/s (**1150.5x**) | 11.80M/s (**29810.4x**) | 413.0K/s (**1042.8x**) |
| `systolic_16x16` | 5,000 | 1.5K/s (1.0x) | 11.16M/s (**7560.9x**) | 20.86M/s (**14136.2x**) | 433.9K/s (**294.0x**) | 5.58M/s (**3782.8x**) | 426.1K/s (**288.7x**) |
| `butterfly_256` | 5,000 | 698/s (1.0x) | 6.94M/s (**9943.8x**) | 12.15M/s (**17411.0x**) | 391.3K/s (**560.6x**) | 2.23M/s (**3191.2x**) | 450.2K/s (**645.1x**) |
| `large_netlist_4000` | 1,000 | 129/s (1.0x) | 7.26M/s (**56438.0x**) | 7.45M/s (**57860.8x**) | 439.5K/s (**3415.2x**) | 5.48M/s (**42567.2x**) | 433.6K/s (**3369.0x**) |
| `riscv_multicore_1` | 2,000 | 3.5K/s (1.0x) | 25.30M/s (**7331.4x**) | 22.92M/s (**6642.8x**) | 326.5K/s (**94.6x**) | 15.70M/s (**4550.3x**) | 316.3K/s (**91.7x**) |
| `riscv_multicore_32` | 500 | 102/s (1.0x) | 862.8K/s (**8459.0x**) | 750.6K/s (**7358.4x**) | 192.0K/s (**1882.1x**) | 508.9K/s (**4988.8x**) | 140.1K/s (**1373.3x**) |

## 3. Elaboration + Compilation (`apply()`) Latency & Compiled Block Coverage

| Benchmark | `py-default` | `rust-runtime` | `rust-compiled` (JIT) | `cpp-runtime` | `cpp-compiled` (cold / cached) | `py-verilator` (cold / cached) | `chisel-verilator` (cold / cached) | Rust / C++ RTL Blocks |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 9.7 ms | 9.2 ms | 17.8 ms | 9.3 ms | 118 / 14.2 ms | 2233 / 50.5 ms | 5750 / 2262.9 ms | 129/129 / 129/129 |
| `systolic_4x4` | 2.6 ms | 2.4 ms | 7.8 ms | 2.4 ms | 100 / 4.5 ms | 2195 / 13.2 ms | 3157 / 2170.1 ms | 34/34 / 34/34 |
| `checksum_rtl` | 2.7 ms | 2.5 ms | 7.9 ms | 2.5 ms | 124 / 3.4 ms | 2222 / 12.6 ms | 3062 / 2166.0 ms | 15/15 / 15/15 |
| `scc_arbiter_ring` | 1.9 ms | 1.6 ms | 7.5 ms | 1.6 ms | 107 / 2.7 ms | 2175 / 9.6 ms | — | 18/18 / 18/18 |
| `proc_rtl_vvadd` | 13.2 ms | 12.3 ms | 36.0 ms | 12.6 ms | 202 / 18.5 ms | 2296 / 47.2 ms | 3941 / 2301.3 ms | 79/97 / 79/97 |
| `proc_cl_vvadd` | 4.4 ms | 4.2 ms | 6.7 ms | 4.3 ms | 96 / 5.3 ms | — | — | 9/24 / 9/24 |
| `large_netlist_1000` | 91.9 ms | 106.6 ms | 199.5 ms | 123.8 ms | 233 / 171.9 ms | 2891 / 386.2 ms | 4598 / 2746.6 ms | 2001/2001 / 2001/2001 |
| `pipeline_512` | 79.6 ms | 97.3 ms | 166.7 ms | 94.7 ms | 220 / 142.8 ms | 2902 / 403.6 ms | 12532 / 3470.1 ms | 1025/1025 / 1025/1025 |
| `systolic_16x16` | 33.0 ms | 30.5 ms | 86.5 ms | 30.1 ms | 167 / 54.8 ms | 2912 / 141.5 ms | 5614 / 2848.7 ms | 514/514 / 514/514 |
| `butterfly_256` | 32.4 ms | 30.5 ms | 102.8 ms | 30.6 ms | 177 / 72.4 ms | 2879 / 166.7 ms | 5653 / 2750.3 ms | 514/514 / 514/514 |
| `large_netlist_4000` | 575.2 ms | 602.1 ms | 998.1 ms | 616.4 ms | 912 / 866.2 ms | 7261 / 1774.5 ms | 12747 / 6586.7 ms | 8001/8001 / 8001/8001 |
| `riscv_multicore_1` | 15.0 ms | 13.8 ms | 61.6 ms | 13.7 ms | 375 / 21.7 ms | 2302 / 48.8 ms | 6006 / 2332.3 ms | 87/87 / 87/87 |
| `riscv_multicore_32` | 771.9 ms | 785.4 ms | 1423.5 ms | 851.8 ms | 4052 / 4117.5 ms | 9047 / 1784.5 ms | 19682 / 14929.1 ms | 2753/2753 / 2753/2753 |

> **Notes**:
> - `proc_cl_vvadd` is pure cycle-level (CL) Python and cannot be translated to SystemVerilog/Chisel (`—`).
> - `scc_arbiter_ring` contains a static combinational ring broken dynamically at runtime; Chisel translates it to valid Scala, while CIRCT `firtool` rejects static combinational cycles per FIRRTL Specification §2.3 (`—`).
> - Every engine that ran on a given workload produced the **exact same bit-level output signature / memory hash and cycle count** as `py-default`.

## 4. Mamba (DAC 2018) 1–32-Core RISC-V Multicore Scalability Study

Reproducing Mamba (DAC 2018, Section 5 & Figure 4) across 1, 2, 4, 8, 16, and 32 five-stage pipelined RTL RISC-V cores (`ProcRTL` + `NullXcelRTL` + `SimpleMemRTL`) running parallel integer matrix multiplication (87 to 2,753 update blocks; 100% bit-exact signature & commit count verified across all 8 engines and all 6 core counts):

| Cores (`C`) | `py-mamba` (CPython) | `py-verilator` (`sim_tick`) | `verilator-native` (`-O3`) | `rust-compiled` (`sim_tick`) | **`rust-compiled-batch`** (`sim_tick_n`) | `cpp-compiled` (`sim_tick`) | **`cpp-compiled-batch`** (`sim_tick_n`) | Cold Build (VN / Rust / C++17) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **1** | 3.4K/s | 311.4K/s | 15.68M/s | 10.85M/s | **25.12M/s (1.60× VN)** | 13.41M/s | **23.42M/s (1.49× VN)** | 2.10s / **55ms** / 351ms |
| **2** | 1.7K/s | 299.7K/s | 10.03M/s | 6.24M/s | **11.63M/s (1.16× VN)** | 7.63M/s | **11.02M/s (1.10× VN)** | 2.14s / **106ms** / 863ms |
| **4** | 885/s | 306.5K/s | 5.09M/s | 4.51M/s | **7.06M/s (1.39× VN)** | 4.45M/s | **6.74M/s (1.32× VN)** | 2.23s / **127ms** / 1.44s |
| **8** | 432/s | 289.5K/s | 2.34M/s | **2.89M/s (1.24× VN)** | **3.80M/s (1.62× VN)** | **2.59M/s (1.11× VN)** | **3.24M/s (1.39× VN)** | 2.52s / **259ms** / 1.95s |
| **16** | 223/s | 253.0K/s | 1.18M/s | **1.49M/s (1.26× VN)** | **1.62M/s (1.38× VN)** | **1.41M/s (1.19× VN)** | **1.56M/s (1.32× VN)** | 3.04s / **553ms** / 2.54s |
| **32** | 98/s | 188.7K/s | 553.8K/s | **790.8K/s (1.43× VN)** | **866.2K/s (1.56× VN)** | **713.1K/s (1.29× VN)** | **758.7K/s (1.37× VN)** | 4.12s / **1.02s** / 3.68s |
