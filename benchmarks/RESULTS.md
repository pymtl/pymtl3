# PyMTL3 C++ Simulation Engine Benchmark Results

- **Environment**: Python 3.10.20, arm64, macOS-27.2.1-arm64-arm-64bit, Verilator 5.054 2026-11-01 rev vUNKNOWN-built20261101
- **Repeats**: median of 3 runs per configuration (isolated subprocesses, bit-exact signature verified across all engines)
- **Verilator path (`py-verilator`)**: original PyMTL3 `VerilogTranslationImportPass` (`fast=True`, `-O3`) + `DefaultPassGroup` + `PythonBits`

## Simulation Throughput (Cycles / Second & Speedup vs `py-default`)

| Benchmark | Type | Cycles | `py-default` | `py-mamba` | `py-verilator` (-O3) | `cpp-runtime` (zero-JIT) | `cpp-compiled` (`sim_tick`) | `cpp-compiled` (`sim_tick_n`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | pure_rtl | 20,000 | 3.2K/s (1.0x) | 3.2K/s (**1.0x**) | 471.4K/s (**145.8x**) | 49.3K/s (**15.2x**) | 8.49M/s (**2623.8x**) | 9.72M/s (**3003.8x**) |
| `systolic_4x4` | pure_rtl | 20,000 | 21.9K/s (1.0x) | 21.9K/s (**1.0x**) | 478.3K/s (**21.8x**) | 146.4K/s (**6.7x**) | 10.83M/s (**493.8x**) | 12.80M/s (**583.5x**) |
| `checksum_rtl` | pure_rtl | 20,000 | 15.5K/s (1.0x) | 14.7K/s (**0.9x**) | 441.2K/s (**28.4x**) | 217.9K/s (**14.0x**) | 11.22M/s (**722.1x**) | 13.80M/s (**887.8x**) |
| `scc_arbiter_ring` | pure_rtl | 10,000 | 3.6K/s (1.0x) | 3.7K/s (**1.0x**) | 469.5K/s (**130.8x**) | 32.5K/s (**9.1x**) | 6.80M/s (**1895.2x**) | 7.35M/s (**2048.3x**) |
| `proc_rtl_vvadd` | proc | 1,213 | 5.6K/s (1.0x) | 5.9K/s (**1.1x**) | 6.7K/s (**1.2x**) | 25.7K/s (**4.6x**) | 50.3K/s (**9.0x**) | — |
| `proc_cl_vvadd` | proc | 1,212 | 18.1K/s (1.0x) | 24.8K/s (**1.4x**) | — | 33.0K/s (**1.8x**) | 36.4K/s (**2.0x**) | — |
| `large_netlist_1000` | pure_rtl | 2,000 | 528/s (1.0x) | 511/s (**1.0x**) | 458.1K/s (**868.3x**) | 2.2K/s (**4.1x**) | 211.0K/s (**400.0x**) | 211.3K/s (**400.5x**) |

## Elaboration + Scheduling + Compilation (`apply()`) Latency

| Benchmark | `py-default` | `py-verilator` (cold) | `py-verilator` (cached) | `cpp-runtime` | `cpp-compiled` (cold) | `cpp-compiled` (cached) | RTL Blocks Compiled |
|---|---:|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | 9.4 ms | 2342 ms | 49.6 ms | 8.8 ms | 292.8 ms | 11.3 ms | 129/129 |
| `systolic_4x4` | 2.5 ms | 2137 ms | 13.1 ms | 2.2 ms | 147.3 ms | 3.0 ms | 34/34 |
| `checksum_rtl` | 2.6 ms | 2149 ms | 10.8 ms | 2.4 ms | 121.8 ms | 2.6 ms | 15/15 |
| `scc_arbiter_ring` | 1.9 ms | 2267 ms | 9.8 ms | 1.5 ms | 104.8 ms | 2.0 ms | 18/18 |
| `proc_rtl_vvadd` | 14.2 ms | 2367 ms | 52.0 ms | 11.9 ms | 296.8 ms | 15.7 ms | 79/97 |
| `proc_cl_vvadd` | 4.5 ms | — | — | 4.1 ms | 100.3 ms | 4.9 ms | 9/24 |
| `large_netlist_1000` | 94.8 ms | 2997 ms | 401.8 ms | 99.5 ms | 7358.0 ms | 146.3 ms | 2001/2001 |
