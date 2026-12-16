# PyMTL3 Unified Simulation Benchmark Results

- **Environment**: Python 3.10.20, `arm64`, `macOS-27.2.1-arm64-arm-64bit` (Apple M4 Pro, 192 KiB P-core L1I, 128 KiB L1D, 128B cache lines)
- **Toolchains**: `Verilator 5.054 2026-11-01 rev vUNKNOWN-built20261101`, `rustc 1.100.1 (20ddd0171 2026-11-25) (Homebrew)`, `Chisel 7.17.0 (CIRCT firtool-1.162.0)`
- **Protocol**: Isolated subprocess per engine, explicit warmup + verification run at Verify Cyc, median of 3 steady-state runs (>= 30 ms window), 100% bit-exact verified against `py-default`. Both `cpp-compiled` and `verilator-native` compiled with `-O3 -mcpu=native`.
- **Engines**:
  - `py-default` / `py-mamba`: Pure-Python PyMTL3 (`DefaultPassGroup` / `Mamba2020`, `PYMTL_BITS=1`)
  - `py-verilator`: PyMTL3 `VerilogTranslationImportPass` (`-O3`) + `DefaultPassGroup`
  - `verilator-native`: Standalone zero-Python Verilator C++ (`-O3 -mcpu=native -std=c++20`)
  - `chisel-verilator`: PyMTL3 `ChiselTranslationPass` → `scala-cli` + Chisel 7 + CIRCT `firtool` → `VerilogVerilatorImportPass` (`-O3`)
  - `rust-runtime` / `rust-compiled` / `rust-compiled-batch`: `sim_rust` (`RustSimPassGroup` / `RustCompiledPassGroup` Cranelift SIMD JIT `sim_tick` & `sim_tick_n`)
  - `cpp-runtime` / `cpp-compiled` / `cpp-compiled-batch`: `sim_cpp` (`CppSimPassGroup` / `CppCompiledPassGroup` AOT C++17 `-O3 -mcpu=native` `sim_tick` & `sim_tick_n`)

## 1. Per-Cycle `sim_tick()` Throughput (Cycles / Second & Speedup vs `py-default`)

| Benchmark | Type | Verify Cyc | `py-default` | `py-mamba` | `rust-runtime` | `cpp-runtime` | `rust-compiled` | `cpp-compiled` | `py-verilator` (-O3) | `chisel-verilator` (-O3) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | pure_rtl | 20,000 | 3.4K/s (1.0x) | 3.2K/s (**0.9x**) | 20.2K/s (**5.9x**) | 48.5K/s (**14.2x**) | 23.17M/s (**6775.9x**) | 28.03M/s (**8199.1x**) | 472.8K/s (**138.3x**) | 466.1K/s (**136.3x**) |
| `systolic_4x4` | pure_rtl | 20,000 | 21.8K/s (1.0x) | 22.7K/s (**1.0x**) | 90.4K/s (**4.1x**) | 142.0K/s (**6.5x**) | 23.52M/s (**1079.1x**) | 28.95M/s (**1327.7x**) | 470.6K/s (**21.6x**) | 435.6K/s (**20.0x**) |
| `checksum_rtl` | pure_rtl | 20,000 | 15.6K/s (1.0x) | 14.9K/s (**1.0x**) | 105.7K/s (**6.8x**) | 208.3K/s (**13.3x**) | 11.80M/s (**755.5x**) | 29.30M/s (**1876.8x**) | 474.4K/s (**30.4x**) | 454.7K/s (**29.1x**) |
| `scc_arbiter_ring` | pure_rtl | 10,000 | 3.4K/s (1.0x) | 3.3K/s (**1.0x**) | 59.5K/s (**17.5x**) | 34.9K/s (**10.2x**) | 12.31M/s (**3614.4x**) | 13.17M/s (**3866.8x**) | 467.1K/s (**137.2x**) | — |
| `proc_rtl_vvadd` | proc | 1,213 | 5.7K/s (1.0x) | 5.9K/s (**1.0x**) | 17.6K/s (**3.1x**) | 25.1K/s (**4.4x**) | 47.9K/s (**8.4x**) | 49.9K/s (**8.7x**) | 6.9K/s (**1.2x**) | 6.7K/s (**1.2x**) |
| `proc_cl_vvadd` | proc | 1,212 | 18.3K/s (1.0x) | 23.8K/s (**1.3x**) | 30.5K/s (**1.7x**) | 33.1K/s (**1.8x**) | 31.7K/s (**1.7x**) | 36.4K/s (**2.0x**) | — | — |
| `large_netlist_1000` | pure_rtl | 2,000 | 567/s (1.0x) | 562/s (**1.0x**) | 1.8K/s (**3.2x**) | 2.2K/s (**3.9x**) | 8.84M/s (**15586.2x**) | 10.04M/s (**17697.5x**) | 469.8K/s (**828.4x**) | 456.3K/s (**804.5x**) |
| `pipeline_512` | pure_rtl | 5,000 | 396/s (1.0x) | 395/s (**1.0x**) | 2.3K/s (**5.7x**) | 4.8K/s (**12.1x**) | 9.49M/s (**23958.4x**) | 11.25M/s (**28396.8x**) | 440.4K/s (**1111.6x**) | 409.9K/s (**1034.5x**) |
| `systolic_16x16` | pure_rtl | 5,000 | 1.5K/s (1.0x) | 1.5K/s (**1.0x**) | 6.0K/s (**4.1x**) | 8.6K/s (**5.9x**) | 4.32M/s (**2956.7x**) | 9.59M/s (**6556.2x**) | 445.6K/s (**304.7x**) | 429.4K/s (**293.7x**) |
| `butterfly_256` | pure_rtl | 5,000 | 689/s (1.0x) | 664/s (**1.0x**) | 3.1K/s (**4.5x**) | 5.0K/s (**7.2x**) | 5.04M/s (**7306.5x**) | 7.51M/s (**10889.7x**) | 390.2K/s (**566.1x**) | 435.4K/s (**631.8x**) |
| `large_netlist_4000` | pure_rtl | 1,000 | 128/s (1.0x) | 116/s (**0.9x**) | 421/s (**3.3x**) | 510/s (**4.0x**) | 3.01M/s (**23438.3x**) | 3.47M/s (**27019.4x**) | 441.9K/s (**3438.6x**) | 402.7K/s (**3134.0x**) |

## 2. Batched Pure-RTL `sim_tick_n(N)` Throughput (Zero Per-Cycle Python Overhead)

| Benchmark | Verify Cyc | `py-default` | `rust-compiled` (`sim_tick_n`) | `cpp-compiled` (`sim_tick_n`) | `py-verilator` (`sim_tick`) | `verilator-native` (`-O3 -mcpu=native`) | `chisel-verilator` (`sim_tick`) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 20,000 | 3.4K/s (1.0x) | 136.58M/s (**39945.3x**) | 132.31M/s (**38696.2x**) | 472.8K/s (**138.3x**) | 26.10M/s (**7634.1x**) | 466.1K/s (**136.3x**) |
| `systolic_4x4` | 20,000 | 21.8K/s (1.0x) | 143.64M/s (**6588.8x**) | 155.69M/s (**7141.2x**) | 470.6K/s (**21.6x**) | 28.73M/s (**1318.0x**) | 435.6K/s (**20.0x**) |
| `checksum_rtl` | 20,000 | 15.6K/s (1.0x) | 18.84M/s (**1206.8x**) | 130.63M/s (**8366.1x**) | 474.4K/s (**30.4x**) | 28.53M/s (**1827.1x**) | 454.7K/s (**29.1x**) |
| `scc_arbiter_ring` | 10,000 | 3.4K/s (1.0x) | 20.03M/s (**5882.9x**) | 26.54M/s (**7794.8x**) | 467.1K/s (**137.2x**) | 17.34M/s (**5092.5x**) | — |
| `large_netlist_1000` | 2,000 | 567/s (1.0x) | 29.34M/s (**51728.4x**) | 27.67M/s (**48789.2x**) | 469.8K/s (**828.4x**) | 15.64M/s (**27573.2x**) | 456.3K/s (**804.5x**) |
| `pipeline_512` | 5,000 | 396/s (1.0x) | 17.86M/s (**45072.3x**) | 20.68M/s (**52192.3x**) | 440.4K/s (**1111.6x**) | 11.64M/s (**29386.0x**) | 409.9K/s (**1034.5x**) |
| `systolic_16x16` | 5,000 | 1.5K/s (1.0x) | 10.96M/s (**7493.4x**) | 20.33M/s (**13902.2x**) | 445.6K/s (**304.7x**) | 5.75M/s (**3932.9x**) | 429.4K/s (**293.7x**) |
| `butterfly_256` | 5,000 | 689/s (1.0x) | 6.97M/s (**10111.4x**) | 11.36M/s (**16483.0x**) | 390.2K/s (**566.1x**) | 2.14M/s (**3101.2x**) | 435.4K/s (**631.8x**) |
| `large_netlist_4000` | 1,000 | 128/s (1.0x) | 7.15M/s (**55662.2x**) | 7.81M/s (**60767.4x**) | 441.9K/s (**3438.6x**) | 5.42M/s (**42207.0x**) | 402.7K/s (**3134.0x**) |

## 3. Elaboration + Compilation (`apply()`) Latency & Compiled Block Coverage

| Benchmark | `py-default` | `rust-runtime` | `rust-compiled` (cold / warm) | `cpp-runtime` | `cpp-compiled` (cold / cached) | `verilator-native` (cold / cached) | `py-verilator` (cold / cached) | `chisel-verilator` (cold / cached) | Rust / C++ RTL Blocks |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 9.4 ms | 8.8 ms | 20 / 17.2 ms | 8.9 ms | 117 / 12.8 ms | 2103 / 53.7 ms | 2156 / 48.5 ms | 5768 / 2179.7 ms | 129/129 / 129/129 |
| `systolic_4x4` | 2.5 ms | 2.3 ms | 10 / 7.5 ms | 2.3 ms | 106 / 4.0 ms | 2112 / 11.3 ms | 2121 / 13.4 ms | 3285 / 2139.8 ms | 34/34 / 34/34 |
| `checksum_rtl` | 2.6 ms | 2.4 ms | 10 / 7.9 ms | 2.4 ms | 143 / 3.1 ms | 2101 / 8.4 ms | 2086 / 10.3 ms | 3166 / 2103.3 ms | 15/15 / 15/15 |
| `scc_arbiter_ring` | 2.0 ms | 1.6 ms | 9 / 6.7 ms | 1.6 ms | 109 / 2.7 ms | 2070 / 7.3 ms | 2123 / 9.6 ms | — | 18/18 / 18/18 |
| `proc_rtl_vvadd` | 13.1 ms | 11.9 ms | 46 / 32.4 ms | 12.0 ms | 203 / 17.9 ms | — | 2272 / 47.3 ms | 4095 / 2326.3 ms | 79/97 / 79/97 |
| `proc_cl_vvadd` | 4.3 ms | 4.1 ms | 15 / 6.6 ms | 4.3 ms | 103 / 5.1 ms | — | — | — | 9/24 / 9/24 |
| `large_netlist_1000` | 92.5 ms | 96.8 ms | 162 / 175.6 ms | 99.3 ms | 233 / 166.3 ms | 2600 / 410.2 ms | 2866 / 387.3 ms | 6015 / 2735.0 ms | 2001/2001 / 2001/2001 |
| `pipeline_512` | 87.4 ms | 97.1 ms | 141 / 155.2 ms | 97.7 ms | 225 / 122.0 ms | 2676 / 437.1 ms | 2946 / 416.4 ms | 12577 / 3537.1 ms | 1025/1025 / 1025/1025 |
| `systolic_16x16` | 33.6 ms | 28.3 ms | 76 / 78.2 ms | 28.9 ms | 158 / 47.3 ms | 2305 / 147.3 ms | 2953 / 140.7 ms | 5592 / 2833.2 ms | 514/514 / 514/514 |
| `butterfly_256` | 32.3 ms | 29.2 ms | 87 / 95.0 ms | 30.0 ms | 170 / 55.1 ms | 2438 / 190.0 ms | 3002 / 167.1 ms | 5518 / 2786.3 ms | 514/514 / 514/514 |
| `large_netlist_4000` | 587.1 ms | 606.4 ms | 822 / 960.4 ms | 626.0 ms | 837 / 789.0 ms | 4719 / 2070.3 ms | 7510 / 1797.3 ms | 13468 / 7054.8 ms | 8001/8001 / 8001/8001 |

> **Notes**:
> - `proc_cl_vvadd` is pure cycle-level (CL) Python and cannot be translated to SystemVerilog/Chisel (`—`).
> - `scc_arbiter_ring` contains a static combinational ring broken dynamically at runtime; Chisel translates it to valid Scala, while CIRCT `firtool` rejects static combinational cycles per FIRRTL Specification §2.3 (`—`).
> - Every engine produced the **exact same bit-level output signature / memory hash and cycle count** as `py-default`.

---

## Mamba (DAC 2018) RISC-V Multicore Scalability Case Study (1–32 Cores)

Reproduces Section 5 & Figure 4 of the classic Mamba paper (Jiang et al., DAC 2018) using 1–32 unmodified 5-stage pipelined TinyRV0 RISC-V RTL cores (`ProcRTL` + `NullXcelRTL` + `SimpleMemRTL`, `benchmarks/multicore_riscv.py`, `benchmarks/multicore_study.py`) running a parallel integer matrix multiplication kernel with 100% bit-exact parity across all 8 engines.

| Cores | `py-mamba` CPS | `py-verilator` CPS (Setup) | `verilator-native` CPS (Setup) | `rust-compiled` Tick / Batch (Setup) | `cpp-compiled` Tick / Batch (Setup) | Batch `CPS × C` (R / C / VN / PyV) |
|---:|---:|---:|---:|---:|---:|---:|
| **1** | 3.5K/s | 324.9K/s (2.17s) | 16.11M/s (2.07s) | 10.61M / **18.37M/s** (56ms) | 13.28M / **24.04M/s** (307ms) | **18.4M** / **24.0M** / 16.1M / 0.32M |
| **2** | 1.7K/s | 316.6K/s (2.34s) | 10.15M/s (2.16s) | 5.85M / 7.45M/s (111ms) | 7.15M / 9.70M/s (583ms) | 14.9M / 19.4M / 20.3M / 0.63M |
| **4** | 883/s | 293.9K/s (2.68s) | 5.10M/s (2.29s) | 2.31M / 2.57M/s (155ms) | 3.31M / 3.58M/s (1.21s) | 10.3M / 14.3M / 20.4M / 1.18M |
| **8** | 425/s | 285.5K/s (3.42s) | 2.34M/s (2.62s) | 1.28M / 1.31M/s (336ms) | 1.56M / 1.61M/s (1.91s) | 10.5M / 12.9M / 18.7M / 2.28M |
| **16** | 213/s | 238.2K/s (5.12s) | 1.17M/s (3.29s) | 649.3K / 684.1K/s (669ms) | 746.3K / 780.4K/s (2.97s) | 10.9M / 12.5M / 18.6M / 3.81M |
| **32** | 97/s | 194.0K/s (8.89s) | 554.1K/s (4.52s) | 316.4K / 334.4K/s (**1.46s**) | 351.7K / 350.7K/s (4.71s) | 10.7M / 11.2M / 17.7M / 6.21M |

- **1-Core RISC-V**: Both `cpp-compiled-batch` (**24.04M/s**, **1.49×** > `verilator-native`, **74×** > `py-verilator`, **6,869×** > `py-mamba`) and `rust-compiled-batch` (**18.37M/s**, **1.14×** > `verilator-native`, **56.5×** > `py-verilator`, **37×** faster setup) outperform standalone zero-Python Verilator `-O3 -mcpu=native`.
- **32-Core RISC-V**: Template-Grouped Kahn Condensation Scheduling + branchless small-Mux & `sext` lowering roll 68–69 homogeneous block templates per core, yielding flat linear scaling (`10.3–10.9M` core-cycles/s in Rust, `11.2–14.3M` in C++17), **3,447×–3,626×** speedup over `py-mamba`, **1.72×–1.81×** over `py-verilator`, and higher wall-clock Average CPS (including compile+elab setup) than `verilator-native` on all 32-core runs up to **2.58M cycles** (82.5M core-cycles) via Rust's **3.1×** faster cold build (`1.46s` vs `4.52s`).
