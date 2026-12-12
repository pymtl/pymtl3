# PyMTL3 Rust Simulation Backend (`pymtl3.passes.sim_rust`)

Optional native Rust + Cranelift JIT acceleration backend for PyMTL3,
built as a single `abi3-py39` PyO3 extension (`pymtl3._rust`) with
transparent fallback to pure-Python PyMTL3 whenever `_rust` is not
compiled or `PYMTL_BITS=1` is set.

## Acceleration Tiers

| Tier | PassGroup / API | What Runs in Rust | Genericity | Compile Latency |
|---|---|---|---|---|
| **Tier 1** | `DefaultPassGroup()` | `Bits` (1..1023-bit arithmetic, slicing, helpers) | 100% | 0 ms |
| **Tier 1.5** | `RustSimPassGroup()` | Tier 1 + Kosaraju SCC scheduler, `FlipAll`, coalesced `NetCopy`, stack-buffered `SccLoop`, `InportCheck`, dispatch loop | 100% (RTL, CL, FL, greenlets, VCD) | 0 ms |
| **Tier 2** | `RustCompiledPassGroup()` | Tier 1.5 + in-process Cranelift JIT compilation of pure-RTL `@update` / `@update_ff` blocks & fused segments | 100% via per-block `PyCallable` fallback | ~25–350 ms in-process (no `clang++`) |

## Choosing Between `RustSimPassGroup` and `RustCompiledPassGroup` (Trade-Offs)

**`RustCompiledPassGroup` (Tier 2)** is the recommended default for most
simulations, while **`RustSimPassGroup` (Tier 1.5)** remains useful for
very short unit tests, pure CL/FL workloads, debugging, and minimal
builds.

| Dimension | `RustSimPassGroup` (Tier 1.5, zero-JIT) | `RustCompiledPassGroup` (Tier 2, Cranelift JIT) |
|---|---|---|
| **Pure-RTL throughput (`sim_tick`)** | 3×–16× over pure Python | **400×–3,400×** over pure Python |
| **Pure-RTL batched (`sim_tick_n`)** | Same as `sim_tick` (Python interpreter dominates) | **980×–8,100×** (hoists `InportCheck`, runs `[ff, update]` once/cycle) |
| **Hybrid RTL+CL (e.g. `ProcRTL`)** | ~3× | **~7.7×** |
| **Pure CL + greenlets (e.g. `ProcCL`)** | ~1.7× | ~1.8× (nearly identical; Python CL dominates) |
| **Startup (`apply()`) overhead** | **0 ms** extra (same as `DefaultPassGroup`) | ~30–80 ms small/medium; ~180 ms on 2,000 blocks; ~950 ms extra on 4×4 `MeshNetworkRTL` |
| **Extension size & dependencies** | **~795 KB** (`PYMTL_NO_JIT=1`, `pyo3` only) | **~3.2 MB** (`pyo3` + `cranelift`; no external compiler at runtime) |
| **Tracing (`linetrace`, VCD, `textwave`)** | 100% exact parity with `DefaultPassGroup` | 100% exact parity (Python trace hooks split the fused tick when enabled) |
| **Debugging (`print`, `pdb`)** | All blocks execute original Python bytecode | Blocks containing `print()`/`pdb` fall back to Python automatically while other blocks stay JIT-compiled |
| **Code complexity** | Simpler runtime (~600 LOC Rust) | Adds AST-to-IR lowering (`RustCodegen.py`) + Cranelift codegen (`rust/jit.rs`) |

### When to Pick Which

- **Use `RustCompiledPassGroup` (Tier 2)** for RTL simulations longer than
  ~50 cycles, NoC benchmarks (`pymtl3-net`), processors, and regression
  sweeps. Even on large designs like 4×4 `MeshNetworkRTL`, JIT compile
  time pays back within ~45 cycles vs pure Python (~230 cycles vs
  `RustSimPassGroup`).
- **Use `RustSimPassGroup` (Tier 1.5)** when:
  - Running hundreds of tiny 5–20 cycle unit tests where 30–80 ms of
    per-test JIT compilation exceeds simulation runtime.
  - Running pure CL/FL models with few or no pure-RTL blocks.
  - Cross-checking a suspected JIT issue against a zero-JIT native
    reference, or shipping a compact `PYMTL_NO_JIT=1` build without
    Cranelift.
- **Use `PYMTL_BITS=1`** whenever you want to compare against or fall
  back to 100% pure-Python PyMTL3 (`PythonBits` + `DefaultPassGroup`).

## Quick Usage

```python
from pymtl3 import *
from pymtl3.passes.sim_rust import RustSimPassGroup, RustCompiledPassGroup

# Tier 1.5: zero-JIT native runtime
dut.apply( RustSimPassGroup( linetrace=False, vcdwave=None ) )

# Tier 2: in-process Cranelift JIT with automatic Python fallback for CL/FL
dut.apply( RustCompiledPassGroup( linetrace=False, vcdwave=None ) )

dut.sim_reset()
dut.sim_tick()        # single cycle (interactive Python testbench)
dut.sim_tick_n( 100 ) # batched N cycles (pure-RTL fast path)
```

Inspection stats after `RustCompiledPassGroup`:

```python
print( dut._sim.rust_stats )
# {'mode': 'jit', 'compiled_blocks': ..., 'python_blocks': ...,
#  'failed_reasons': {...}, 'signal_slots': ..., 'tick_segments': ...}
```

## Architecture Overview

```text
  Python RTL/CL/FL Component
            |
            v
  RustGenDAGPass + RustSchedulePass  -->  rust/scheduler.rs (Kosaraju SCC + forward-root BFS)
            |
            v
  RustPrepareSimPass
   |- compile_rtl=False  -->  RustSimEngine steps (FlipAll, NetCopy, SccLoop, PyCallable)
   '- compile_rtl=True   -->  RustCodegen.py (AST -> compact IR tuples, block-boundary fusion)
                                   |
                                   v
                              rust/jit.rs (Cranelift JIT -> native ARM64 / x86-64 kernels)
                                   |
                                   v
                    Zero-copy SignalPtrs directly into live `pymtl3._rust.Bits`
                    (Python CL/FL/greenlet/VCD blocks share the exact same memory)
```

### Source Layout

- **Rust crate (`pymtl3/rust/`)**:
  - `rust/lib.rs` — PyO3 module entrypoint (`pymtl3._rust`) and `has_jit()`.
  - `rust/bits.rs` — Full-parity 1..1023-bit `Bits` implementation (`Narrow` inline `u64` + `Wide` multi-limb + Knuth Algorithm D `//`/`%`) and `pub(crate)` runtime helpers.
  - `rust/scheduler.rs` — Iterative O(V + E) Kosaraju SCC decomposition, condensation-DAG Kahn topological sort, and intra-SCC forward-root BFS heuristic.
  - `rust/sim_engine.rs` — `RustSimEngine` executing flat schedules, re-entrant `AtomicU64` cycle counter, `FastTickPlan`, and `FastBatchPlan`.
  - `rust/jit.rs` — Optional (`feature = "jit"`) in-process Cranelift JIT compiler with straight-line register forwarding (`val_cache`/`next_cache`), wide (> 64b) C-ABI helpers, dynamic array tables, and native fixed-point SCC loops.
- **Python passes (`pymtl3/pymtl3/passes/sim_rust/`)**:
  - `PassGroups.py` — `RustSimPassGroup` and `RustCompiledPassGroup` with automatic `DefaultPassGroup` fallback.
  - `RustSchedulePass.py` — `RustGenDAGPass` (placeholder net nodes) and `RustSchedulePass`.
  - `RustPrepareSimPass.py` — Signal/slice/`BitStruct` resolution, zero-JIT lowering, and Tier 2 block-boundary segment fusion.
  - `RustCodegen.py` — Python AST-to-IR lowering (`UnsupportedRTL` cleanly triggers per-block Python fallback).
  - `test/RustSim_test.py` — Equivalence and edge-case test suite parametrized across both pass groups and verified under `PYMTL_BITS=1`.

## Build & Environment Variables

| Variable | Effect |
|---|---|
| `PYMTL_BITS=1` | Runtime switch: force pure-Python `PythonBits` and `DefaultPassGroup` fallback. |
| `PYMTL_NO_RUST=1` | Build switch (`setup.py`): skip Cargo and install pure-Python PyMTL3. |
| `PYMTL_NO_JIT=1` | Build switch (`setup.py`): compile lightweight zero-JIT `_rust` (`Bits` + `RustSimEngine` without Cranelift). |
| `PYMTL_REQUIRE_RUST=1` | Build switch (`setup.py`): fail installation if Cargo fails instead of falling back to pure Python. |

### Style & Testing

```bash
# Rust formatting, Clippy, and cbatten Mode-B style checks
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo clippy --no-default-features --features abi3 --all-targets -- -D warnings

# Run equivalence tests in both native Rust and pure-Python fallback modes
pytest pymtl3/passes/sim_rust/test/RustSim_test.py
PYMTL_BITS=1 pytest pymtl3/passes/sim_rust/test/RustSim_test.py
```
