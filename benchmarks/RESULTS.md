# PyMTL3 C++ Simulation Engine Benchmark Results

- **Environment**: Python 3.10.20, arm64, macOS-27.2.1-arm64-arm-64bit
- **Repeats**: median of 3 runs per configuration (isolated subprocesses, bit-exact signature verified across all engines)

## Simulation Throughput (Cycles / Second & Speedup vs `py-default`)

| Benchmark | Type | Cycles | `py-default` | `py-mamba` | `cpp-runtime` (zero-JIT) | `cpp-compiled` (`sim_tick`) | `cpp-compiled` (`sim_tick_n`) |
|---|---|---:|---:|---:|---:|---:|---:|
| `pipeline_64` | pure_rtl | 20,000 | 3.2K/s (1.0x) | 3.3K/s (**1.0x**) | 50.2K/s (**15.5x**) | 8.44M/s (**2601.7x**) | 9.55M/s (**2943.3x**) |
| `systolic_4x4` | pure_rtl | 20,000 | 20.8K/s (1.0x) | 22.4K/s (**1.1x**) | 139.4K/s (**6.7x**) | 10.27M/s (**495.0x**) | 12.64M/s (**609.0x**) |
| `checksum_rtl` | pure_rtl | 20,000 | 14.4K/s (1.0x) | 15.3K/s (**1.1x**) | 206.9K/s (**14.4x**) | 11.15M/s (**774.8x**) | 13.80M/s (**959.1x**) |
| `scc_arbiter_ring` | pure_rtl | 10,000 | 3.1K/s (1.0x) | 3.5K/s (**1.1x**) | 32.9K/s (**10.6x**) | 6.53M/s (**2099.0x**) | 7.48M/s (**2401.7x**) |
| `proc_rtl_vvadd` | proc | 1,213 | 5.5K/s (1.0x) | 5.8K/s (**1.0x**) | 24.8K/s (**4.5x**) | 47.0K/s (**8.5x**) | — |
| `proc_cl_vvadd` | proc | 1,212 | 17.5K/s (1.0x) | 23.0K/s (**1.3x**) | 32.9K/s (**1.9x**) | 35.3K/s (**2.0x**) | — |
| `large_netlist_1000` | pure_rtl | 2,000 | 507/s (1.0x) | 507/s (**1.0x**) | 2.2K/s (**4.3x**) | 219.5K/s (**433.1x**) | 206.7K/s (**407.9x**) |

## Elaboration + Scheduling + Compilation (`apply()`) Latency

| Benchmark | `py-default` apply | `cpp-runtime` apply | `cpp-compiled` (cold JIT) | `cpp-compiled` (cached) | RTL Blocks Compiled |
|---|---:|---:|---:|---:|---:|
| `pipeline_64` | 9.9 ms | 9.3 ms | 296.6 ms | 11.2 ms | 129/129 |
| `systolic_4x4` | 2.8 ms | 2.5 ms | 163.4 ms | 3.2 ms | 34/34 |
| `checksum_rtl` | 2.8 ms | 2.5 ms | 132.4 ms | 3.0 ms | 15/15 |
| `scc_arbiter_ring` | 2.1 ms | 1.7 ms | 104.2 ms | 2.2 ms | 18/18 |
| `proc_rtl_vvadd` | 13.7 ms | 12.6 ms | 303.8 ms | 15.7 ms | 79/97 |
| `proc_cl_vvadd` | 4.8 ms | 4.4 ms | 106.3 ms | 5.2 ms | 9/24 |
| `large_netlist_1000` | 102.6 ms | 106.2 ms | 7768.3 ms | 126.4 ms | 2001/2001 |
