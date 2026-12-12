# PyMTL3 C++17 Simulation Engine (`pymtl3.passes.sim_cpp`)

A high-performance C++17 simulation engine and hybrid RTL-to-C++ kernel compiler for PyMTL3. It serves as a drop-in replacement for PyMTL3's default Python simulation stack (`DefaultPassGroup` / `GenDAGPass` / `DynamicSchedulePass` / `PrepareSimPass` / `PythonBits`), delivering **4.3×–15.5×** speedups with zero JIT compilation latency and **433×–2,943×** speedups on pure RTL designs (up to **13.8M cycles/sec**).

---

## Architecture Overview

The engine is structured in two synergistic layers that share a single in-memory `CppBitsObject` representation:

```
┌─────────────────────────────────────────────────────────────────────────┐
│                       PyMTL3 Model (FL / CL / RTL)                      │
├─────────────────────────────────────────────────────────────────────────┤
│  CppGenDAGPass      — Records structured net specs (no net bytecode)    │
│  CppSchedulePass    — C++17 Kosaraju SCC + topo sort + intra-SCC BFS    │
│  CppPrepareSimPass  — Wires CppSimEngine + optional CppCodegen fusion   │
└───────────────┬─────────────────────────────────────────┬───────────────┘
                │                                         │
                ▼                                         ▼
┌───────────────────────────────┐         ┌───────────────────────────────┐
│   Mode A: CppSimPassGroup     │         │  Mode B: CppCompiledPassGroup │
│   (Zero JIT Compile Latency)  │         │  (Hybrid Native C++17 JIT)    │
│                               │         │                               │
│ • C++ Bits (inline uint64_t   │         │ • Everything in Mode A, PLUS: │
│   <=64b + limb array >64b)    │         │ • AST -> C++17 RTL compiler   │
│ • C++ FlipAll (tight loop)    │         │ • Contiguous native segment   │
│ • C++ NetCopy (raw bitops)    │         │   fusion (-O3 inlined .so)    │
│ • C++ SCCLoop (inline snaps)  │         │ • SHA-256 disk cache          │
│ • C++ InportCheck & dispatch  │         │ • Automatic Python fallback   │
│ • Zero-cost consolidated nets │         │   for CL/FL/greenlet blocks   │
└───────────────────────────────┘         └───────────────────────────────┘
                │                                         │
                └──────────────────┬──────────────────────┘
                                   ▼
            ┌──────────────────────────────────────────────┐
            │ Shared CppBitsObject Memory (cpp_bits_abi.h) │
            │  • Python CL/FL blocks & compiled C++ RTL    │
            │    blocks operate in-place on identical      │
            │    CppBitsObject* pointers (zero copying!)   │
            └──────────────────────────────────────────────┘
```

### Component Breakdown

| File | Responsibility |
|---|---|
| `csrc/cpp_bits_abi.h` | Shared C/C++ ABI header (`CppBitsObject` layout and inline bitwise/slice/sext/shift/copy/flip helpers) included by both the extension and JIT-compiled `.so` kernels. |
| `csrc/cpp_bits.h`, `csrc/cpp_bits.cpp` | Native CPython C++17 `Bits` type (`nbits` 1..1023) with inline `uint64_t val`/`next` for `<= 64`-bit signals, contiguous `uint64_t[]` limb storage for `> 64`-bit signals, a 2,048-slot freelist allocator, full PyMTL3 semantics (width/bounds checks, `Bits1` rich comparisons, slicing, `@=`, `<<=`, `_flip`, VCD formatting), and fast C++ `concat`, `trunc`, `zext`, `sext`, `reduce_and`, `reduce_or`, `reduce_xor`. |
| `csrc/cpp_scheduler.h`, `csrc/cpp_scheduler.cpp` | Native C++17 Kosaraju SCC decomposition, condensation DAG topological sort, and intra-SCC BFS heuristic ordering using flat `std::vector` adjacency lists. |
| `csrc/cpp_sim_engine.h`, `csrc/cpp_sim_engine.cpp` | `CppSimEngine` CPython type executing flat step schedules (`NATIVE_FN`, `PY_CALLABLE`, `FLIP_ALL`, `NET_COPY`, `SCC_LOOP`, `INPORT_CHECK`, `ADVANCE_CYCLE`), managing `dlopen`/`dlclose` lifetimes, and exposing `tick()`, `tick_n(N)`, `eval_comb()`, `run_up()`, `run_ff()`, and `cycle_count()`. |
| `csrc/module.cpp` | CPython module entrypoint `_pymtl3_cpp_sim`. |
| `build.py` | Compiles `_pymtl3_cpp_sim` with `clang++`/`g++` (`-std=c++17 -O3`). |
| `CppSchedulePass.py` | `CppGenDAGPass` (avoids compiling Python bytecode for wire nets and drops consolidated no-op nets from runtime execution) and `CppSchedulePass` (deterministic ordering + C++ SCC scheduler). |
| `CppCodegen.py` | Hybrid RTL Python-AST → C++17 kernel compiler, contiguous native segment fuser, and SHA-256 disk-cached shared-library builder. |
| `CppPrepareSimPass.py` | Lowers schedules into `CppSimEngine` steps, flattens `BitStruct` fields/flips/nets, and binds `sim_tick`, `sim_tick_n`, `sim_eval_combinational`, `sim_reset`, and `sim_cycle_count` onto `top`. |
| `PassGroups.py` | Drop-in `CppSimPassGroup` and `CppCompiledPassGroup` pass groups. |

---

## Shared `CppBitsObject` Memory Layout & Hybrid Co-Simulation

```cpp
struct CppBitsObject {
    PyObject_HEAD
    uint32_t  nbits;
    uint32_t  nwords;      // 1 if nbits <= 64, else (nbits + 63) / 64
    uint64_t  val;         // inline current value (<= 64-bit signals)
    uint64_t  next;        // inline next-state for double-buffered FFs
    uint64_t* big_val;     // contiguous heap array for > 64-bit signals
    uint64_t* big_next;    // points to big_val + nwords
};
```

When `lock_in_simulation()` replaces DSL `Signal` objects with live `CppBitsObject` (and `BitStruct` containing `CppBitsObject` leaves), both compiled C++ RTL blocks and uncompiled Python CL/FL blocks reference the **exact same `CppBitsObject*` pointers**:

- **Pure RTL models**: Every `@update`, `@update_ff`, net copy, SCC convergence loop, and posedge register flip fuses into a single `-O3` native C++ function. Calling `sim_tick()` or `sim_tick_n(N)` runs end-to-end in native machine code.
- **Hybrid RTL + CL models** (e.g., `ProcRTL` + `MagicMemoryCL` + `TestSrcCL` + `TestSinkCL`): All RTL blocks compile into fused native C++ segments while CL blocks remain `PyCallableStep` callbacks sharing the same `CppBitsObject` memory—zero marshalling or boundary copying.
- **Pure CL/FL models** (arbitrary Python, method ports, greenlets): Automatically fall back per-block to `PyCallableStep`, still benefiting from native C++ `Bits`, C++ scheduling, and the C++ dispatch loop.

### Supported RTL Codegen Subset (with Automatic Fallback)

`CppCodegen` compiles `@update` / `@update_ff` blocks (including `//=` lambda blocks) using:
- Blocking (`@=`) and non-blocking (`<<=`) assignments to `Bits` (`<= 64`-bit arithmetic and `> 64`-bit copy/zero/slice), `BitStruct` instances, and dynamically indexed signal arrays (`s.in_[s.sel]`, `s.regs[s.raddr[i]]`).
- Arithmetic, bitwise, shift, comparison, boolean, ternary (`IfExp`), and unary operations with exact PyMTL3 bit-masking and shift-overflow semantics.
- Static and dynamic bit/range slicing (including named `slice` constants like `s.inst_D[RS1]`), plus `zext`, `sext`, `trunc`, `concat`, `reduce_and`, `reduce_or`, `reduce_xor`, `BitsN(...)`, and `int(...)`.
- `if`/`elif`/`else`, local temporaries, and `for i in range(...)` loops (unrolling constant loops `<= 64` iterations so component-array accesses like `s.pes[r][c].acc` or `s.nodes[i].stop` resolve directly to static `CppBitsObject*` slots).

Any block containing unsupported constructs (method port calls, greenlets, Python containers, attribute mutations on plain Python objects, `print`, etc.) raises an internal `UnsupportedRTL` exception and seamlessly falls back to Python execution for that block alone.

---

## Building & Usage

### 1. Build the C++17 Extension

Requires a C++17 compiler (`clang++` on macOS, `g++` on Linux) and Python development headers:

```bash
python pymtl3/passes/sim_cpp/build.py
```

### 2. Enable C++ `Bits` and Apply a C++ PassGroup

Set `PYMTL_CPP_BITS=1` in the environment to select `CppBits` (coexists cleanly with `yo-rust-sim`: `PYMTL_BITS=1` forces pure Python `Bits`, `PYMTL_CPP_BITS=1` selects `CppBits`, and leaving both unset uses `pymtl3._rust` if built or falls back to pure Python):

```python
from pymtl3 import *
from pymtl3.passes.sim_cpp import CppSimPassGroup, CppCompiledPassGroup

dut = MyRTLModel()

# Option A: Zero-compile C++ runtime engine
dut.apply(CppSimPassGroup(linetrace=False))

# Option B: Native C++17 compiled RTL kernels + fused segments (disk-cached)
# dut.apply(CppCompiledPassGroup(linetrace=False))

dut.sim_reset()
dut.sim_tick()

# Optional fast batched stepping for pure-RTL workloads:
dut.sim_tick_n(10000)
```

You can inspect compilation coverage via `dut._sim.cpp_stats` (reports `compiled_blocks`, `python_blocks`, `signal_slots`, `flip_bits`, `tick_segments`, and `freshly_compiled`).

### 3. Running Tests

```bash
# C++ engine equivalence tests (both CppSimPassGroup and CppCompiledPassGroup)
PYMTL_CPP_BITS=1 PYTHONPATH=. pytest -p pytest_plugin.pytest_pymtl3 pymtl3/passes/sim_cpp/test/CppSim_test.py -v

# Upstream PyMTL3 datatype & simulation tests with CppBits
PYMTL_CPP_BITS=1 PYTHONPATH=. pytest -p pytest_plugin.pytest_pymtl3 \
  pymtl3/datatypes/test pymtl3/passes/sim/test \
  examples/ex02_cksum/test/ChecksumRTL_test.py \
  examples/ex03_proc/test/ProcRTL_test.py
```

---

## Performance Summary

Measured on Python 3.10.20, Apple Silicon (`arm64`), Verilator 5.054 (`VerilogTranslationImportPass`, `fast=True`, `-O3`), median of 3 runs in isolated subprocesses with bit-exact output verification across all engines (see [benchmarks/RESULTS.md](../../../benchmarks/RESULTS.md) for full details including cold/cached compile latency):

| Benchmark | Workload Type | `py-default` | `py-verilator` (-O3) | `cpp-runtime` | `cpp-compiled` (`sim_tick`) | `cpp-compiled` (`sim_tick_n`) |
|---|---|---:|---:|---:|---:|---:|
| `pipeline_64` | Pure RTL 64-stage ALU pipeline | 3.2K/s (1.0×) | 471.4K/s (**145.8×**) | 49.3K/s (**15.2×**) | 8.49M/s (**2623.8×**) | 9.72M/s (**3003.8×**) |
| `systolic_4x4` | Pure RTL 4×4 MAC systolic array | 21.9K/s (1.0×) | 478.3K/s (**21.8×**) | 146.4K/s (**6.7×**) | 10.83M/s (**493.8×**) | 12.80M/s (**583.5×**) |
| `checksum_rtl` | Pure RTL 128-bit `ChecksumRTL` | 15.5K/s (1.0×) | 441.2K/s (**28.4×**) | 217.9K/s (**14.0×**) | 11.22M/s (**722.1×**) | 13.80M/s (**887.8×**) |
| `scc_arbiter_ring` | Pure RTL 16-node dynamic SCC ring | 3.6K/s (1.0×) | 469.5K/s (**130.8×**) | 32.5K/s (**9.1×**) | 6.80M/s (**1895.2×**) | 7.35M/s (**2048.3×**) |
| `proc_rtl_vvadd` | Hybrid RTL+CL 5-stage RISC-V `ProcRTL` | 5.6K/s (1.0×) | 6.7K/s (**1.2×**) | 25.7K/s (**4.6×**) | 50.3K/s (**9.0×**) | — |
| `proc_cl_vvadd` | Pure CL RISC-V `ProcCL` | 18.1K/s (1.0×) | — | 33.0K/s (**1.8×**) | 36.4K/s (**2.0×**) | — |
| `large_netlist_1000` | Pure RTL 1,000-stage chain (2,001 blocks) | 528/s (1.0×) | 458.1K/s (**868.3×**) | 2.2K/s (**4.1×**) | 211.0K/s (**400.0×**) | 211.3K/s (**400.5×**) |

### Comparison vs. PyMTL3's Verilator Path (`py-verilator`)

- **Small/medium pure RTL (`pipeline_64`, `systolic_4x4`, `checksum_rtl`, `scc_arbiter_ring`)**: `cpp-compiled` runs **14×–31× faster** than `py-verilator` (**6.8M–13.8M cycles/sec** vs. ~440–480K cycles/sec) with **8×–22× faster cold compile times** (~105–293 ms vs. ~2.1–2.3 s). PyMTL3's Verilator wrapper incurs ~2.1 µs/cycle of Python + CFFI port-marshalling overhead per `sim_tick()`.
- **Hybrid RTL + CL co-simulation (`proc_rtl_vvadd`)**: `cpp-compiled` runs **7.5× faster** than `py-verilator` (50.3K/s vs. 6.7K/s), and even zero-JIT `cpp-runtime` is **3.8× faster** (25.7K/s). Because `cpp-compiled` shares `CppBitsObject*` pointers directly between compiled RTL blocks and Python CL blocks (`MagicMemoryCL`, `TestSrcCL`, `TestSinkCL`), it eliminates the CFFI boundary marshalling overhead that dominates `py-verilator` on wide processor interfaces.
- **Very large pure-RTL netlists (`large_netlist_1000`)**: `py-verilator` is **2.2× faster** in steady-state throughput (458K/s vs. 211K/s) and cold-compiles faster (3.0 s vs. 7.4 s), because Verilator packs all 1,000 registers into a contiguous C++ state struct in L1 cache rather than accessing per-signal heap-allocated `CppBitsObject*` pointers.
