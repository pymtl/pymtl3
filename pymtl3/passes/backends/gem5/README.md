# PyMTL3 → gem5 SimObject Co-Simulation Pass (`pymtl3.passes.backends.gem5`)

`Gem5SimObjectPass` converts any elaborated PyMTL3 **Cycle-Level (CL)** or
**Register-Transfer-Level (RTL)** `Component` into a first-class **gem5
`ClockedObject` SimObject** package (`SConscript`, `<SimObject>.py`,
`<name>.hh`, `<name>.cc`, plus backend RTL or worker files) ready to compile
directly into gem5 via `scons EXTRAS=<output_dir>` for cycle-accurate
hardware/SoC co-simulation.

For example, you can wrap one or more PyMTL3 RTL RISC-V processors (such as
the RV64GC core in `examples/ex05_gem5_cosim/rv64gc/`) or a PyMTL3 CL
processor (`examples/ex03_proc/ProcCL.py`) as gem5 `SimObject`s and connect
their memory interfaces directly to gem5's **Ruby CHI** coherent cache
hierarchy, Garnet/SimplePt2Pt NoC, Home Node directory, and DDR3/HBM DRAM
controllers.

---

## Architecture Overview

```text
Elaborated PyMTL3 CL or RTL Component
   │
   ├── InterfaceIntrospector (InterfaceIntrospector.py)
   │      ├── MemMasterIfcRTL/CL  ──► gem5 RequestPort / VectorRequestPort
   │      ├── MemMinionIfcRTL/CL  ──► gem5 ResponsePort / VectorResponsePort
   │      ├── RecvIfcRTL / Callee  ──► gem5 VectorParam stimulus FIFO
   │      ├── SendIfcRTL / Caller  ──► gem5 output queue + PyBind getter
   │      ├── XcelMasterIfcRTL/CL  ──► automatic null responder tie-off
   │      └── Scalar InPort/OutPort──► gem5 Param.UInt64 / stats / halt
   │
   ├── Backend Selection (Gem5SimObjectPass.py)
   │      ├── "sim_cpp"      : PyMTL3's own C++17 pass -> standalone zero-Python,
   │      │                    zero-Verilator C++17 model (fastest, RTL only)
   │      ├── "verilator"    : VerilogTranslationPass + Verilator C++ (RTL + VCD)
   │      ├── "python_ipc"   : POSIX pipe lock-step PyMTL3 worker (CL & RTL,
   │      │                    immune to Python version mismatch with gem5)
   │      └── "python_embed" : In-process pybind11 inside gem5's embedded Python
   │                           (CL & RTL, zero IPC overhead)
   │
   ▼
Generated gem5 EXTRAS SimObject Package (<output_dir>/)
   ├── SConscript               (SimObject, Source, DebugFlag, static RTL lib)
   ├── <SimObjectName>.py       (ClockedObject subclass + Ports + PyBindMethods)
   ├── <snake_name>.hh          (PIMPL-isolated C++17 header)
   ├── <snake_name>.cc          (Timing RequestPort/ResponsePort + AMO/LLSC + stats)
   └── Backend artifacts        (*_simcpp.{hh,cc} | verilated/* | *_worker.py)
```

---

## Execution Backends

| Backend | Supported Models | External Tools | Runtime Overhead | Key Use Case |
|---|---|---|---|---|
| **`sim_cpp`** | Pure RTL | None (uses PyMTL3's `sim_cpp` pass + gem5's C++17 compiler) | Zero Python, zero IPC (native C++17; auto-supports v1 `CppBitsObject` and v2 split-width flat-arena ABI) | Fast multicore RTL + gem5 Ruby co-simulation without Verilator |
| **`verilator`** | Pure RTL | Verilator (`>= 4.x` / `5.x`) | Zero Python, zero IPC (native C++) | RTL models requiring Verilator VCD waveforms or SystemVerilog blackboxes |
| **`python_ipc`** | **CL, RTL, hybrid** | None (POSIX pipes) | 1 pipe exchange/cycle | Arbitrary PyMTL3 CL models (`ProcCL`, `@update_once`, method ports); works even when gem5 and PyMTL3 use different Python versions |
| **`python_embed`** | **CL, RTL, hybrid** | None (uses gem5's pybind11) | In-process Python call/cycle | CL/hybrid models when gem5's embedded Python has PyMTL3 installed |
| **`auto`** (default) | CL & RTL | Automatic | Picks best available | Selects `sim_cpp` (when pure RTL and `PYMTL_CPP_BITS=1`), else `verilator` (if on PATH), else `python_ipc` |

---

## Interface & Protocol Mapping

### 1. Memory Master Interfaces (`MemMasterIfcRTL` / `MemMasterIfcCL`) → gem5 `RequestPort`

- Supports both PyMTL3 **`en`/`rdy`** (`pymtl3.stdlib.ifcs`) and **`val`/`rdy`**
  (`pymtl3.stdlib.stream.ifcs`) micro-protocols, as well as **`CL`** method
  ports (`CallerIfcCL` / `CalleeIfcCL`), single ports or lists
  (`VectorRequestPort`), and arbitrary `mk_mem_msg(opaque, addr, data)` bit
  widths (32-bit, 64-bit, 128-bit, 512-bit).
- Exact two-phase combinational evaluation on every clock edge preserves
  combinational bypass paths (such as `BypassQueueRTL`) and guarantees zero
  dropped requests under gem5 `sendTimingReq` retries (`pendingRetryPkt_` holds
  `req.rdy = 0` until `recvReqRetry()` succeeds).
- Full PyMTL3 `MemMsgType` → gem5 `MemCmd` / `Request::Flags` mapping:

| PyMTL3 `MemMsgType` | gem5 `MemCmd` & `Request::Flags` | Ruby CHI Behavior |
|---|---|---|
| `READ` (`0`) on `imem`/`inst` port | `ReadReq` + `Request::INST_FETCH` | `RubyRequestType_IFETCH` |
| `READ` (`0`) on data port | `ReadReq` | `RubyRequestType_LD` |
| `WRITE` (`1`) / `WRITE_INIT` (`2`) | `WriteReq` | `RubyRequestType_ST` |
| `AMO_ADD/AND/OR/SWAP/MIN/MAX/MINU/MAXU/XOR` (`3..11`) | `SwapReq` + `Request::ATOMIC_RETURN_OP` + `TypedAtomicOpFunctor<T>` (32b & 64b) | `RubyRequestType_ATOMIC_RETURN` |
| `LR` (`12`) | `LoadLockedReq` + `Request::LLSC` | `RubyRequestType_Load_Linked` (sets L1 reservation monitor) |
| `SC` (`13`) | `StoreCondReq` + `Request::LLSC` | `RubyRequestType_Store_Conditional` (`resp.test = 0` on success, `1` on failure) |
| `INV` (`14`) / `FLUSH` (`15`) | `CleanInvalidReq` + `Request::CLEAN \| INVALIDATE \| DST_POC` (cache-line aligned) | Coherent clean+invalidate in Classic caches and Ruby protocols with `supports_flushes` (emits gem5 `RubyPort` `warn_once` + response on Ruby protocols without flush support such as CHI) |

- Every in-flight packet carries a `PyMTLSenderState` preserving `opaque`,
  `memType`, `reqLen`, and `sendTick` across variable-latency Ruby/DRAM
  round-trips.

### 2. Memory Minion Interfaces (`MemMinionIfcRTL` / `MemMinionIfcCL`) → gem5 `ResponsePort`

- Incoming gem5 timing `ReadReq` / `WriteReq` packets are queued with full
  backpressure (`recvTimingReq` returns `false` and sends `sendRetryReq()` when
  space frees up) and returned via `sendTimingResp` with `recvRespRetry`
  handling.
- Exposes `addr_ranges = VectorParam.AddrRange(...)` on the generated SimObject.

### 3. Stream, Scalar, and Control Interfaces

- **`RecvIfcRTL` / `CalleeIfcCL`** (e.g., `mngr2proc`): exposed as
  `<name>_values = VectorParam.UInt64([])` stimulus FIFO.
- **`SendIfcRTL` / `CallerIfcCL`** (e.g., `proc2mngr`): captured every cycle,
  optionally checked against `<name>_expected = VectorParam.UInt64([])`, and
  queryable from gem5 Python scripts via `simobj.getStreamOutputs("<name>")`.
- **Scalar `InPort`** (e.g., `core_id`, `reset_pc`): exposed as `Param.UInt64`.
- **Scalar `OutPort`**: `commit_inst` increments gem5 `statistics::Scalar
  committedInsts` (and `ipc` formula); `halted` triggers clean completion.

---

## Pass Configuration Reference (`Gem5SimObjectPass`)

Set metadata keys on the target component before calling
`dut.apply(Gem5SimObjectPass())`:

| Metadata Key | Type | Default | Description |
|---|---|---|---|
| `Gem5SimObjectPass.enable` | `bool` | `False` | Enable gem5 SimObject generation on this component. |
| `Gem5SimObjectPass.simobject_name` | `str` | `"PyMTL<Class>"` | Generated gem5 Python/C++ class name. |
| `Gem5SimObjectPass.output_dir` | `str` | `"gem5_<snake>"` | Output directory passed to gem5 `EXTRAS=`. |
| `Gem5SimObjectPass.backend` | `str` | `"auto"` | `"auto"`, `"sim_cpp"`, `"verilator"`, `"python_ipc"`, or `"python_embed"`. |
| `Gem5SimObjectPass.cxx_namespace` | `str` | `"gem5"` | Target C++ namespace (`"gem5"` for gem5 >= 21). |
| `Gem5SimObjectPass.debug_flag` | `str` | `<simobject_name>` | gem5 `DebugFlag` registered in `SConscript`. |
| `Gem5SimObjectPass.inst_ports` | `list[str]` | `[]` | Master port names tagged with `Request::INST_FETCH` (auto-detects `*imem*`/`*icache*`/`*inst*`). |
| `Gem5SimObjectPass.commit_signal` | `str` | `""` | Scalar `OutPort` counted as retired instructions (auto-detects `commit_inst`). |
| `Gem5SimObjectPass.halt_signal` | `str` | `""` | Scalar `OutPort` signaling clean halt (auto-detects `halted`). |
| `Gem5SimObjectPass.reset_active_high` | `bool` | `True` | Reset polarity of the PyMTL3 model. |
| `Gem5SimObjectPass.default_reset_cycles` | `int` | `2` | Default `reset_cycles` SimObject parameter. |
| `Gem5SimObjectPass.model_factory` | `str` | Auto-inferred | `"module.path:Callable"` for Python backends. |
| `Gem5SimObjectPass.model_kwargs` | `dict` | `{}` | JSON-serializable kwargs for `model_factory`. |
| `Gem5SimObjectPass.python_executable` | `str` | `sys.executable` | Python binary spawned by `python_ipc`. |
| `Gem5SimObjectPass.pymtl_pass_group` | `str` | `"default"` | `"default"`, `"sim_cpp"`, or `"sim_rust"` inside Python workers. |
| `Gem5SimObjectPass.enable_vcd` | `bool` | `False` | Enable Verilator VCD tracing support. |
| `Gem5SimObjectPass.extra_include_dirs` | `list[str]` | `[]` | Additional C++ header include directories appended to `SConscript` `CPPPATH`. |
| `Gem5SimObjectPass.verilator_flags` | `list[str]` | `[]` | Additional command-line flags forwarded to `verilator` when `backend="verilator"`. |
| `Gem5SimObjectPass.run_verilator` | `bool` | `True` | Invoke Verilator automatically when `backend="verilator"`. |

Output metadata populated on the component:
- `Gem5SimObjectPass.generated` (`bool`)
- `Gem5SimObjectPass.generated_dir` (`str`)
- `Gem5SimObjectPass.generated_name` (`str`)
- `Gem5SimObjectPass.backend_used` (`str`)
- `Gem5SimObjectPass.interface_spec` (`ComponentInterfaceSpec`)
- `Gem5SimObjectPass.generated_files` (`dict[str, str]`)

---

## Quick Start

```python
from pymtl3.passes.backends.gem5 import Gem5SimObjectPass
from examples.ex05_gem5_cosim.rv64gc import RV64GCCoreRTL

dut = RV64GCCoreRTL()
dut.elaborate()
dut.set_metadata(Gem5SimObjectPass.enable, True)
dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLRV64GCCore")
dut.set_metadata(Gem5SimObjectPass.output_dir, "build_gem5_cosim/pymtl_rv64gc_core")
dut.set_metadata(Gem5SimObjectPass.backend, "sim_cpp")  # requires PYMTL_CPP_BITS=1
dut.apply(Gem5SimObjectPass())
```

Then compile into gem5 (using the lightweight `NULL` ISA + Ruby CHI build,
which skips compiling gem5's own ISA/O3CPU models):

```bash
cd /path/to/gem5
scons defconfig build/NULL_CHI build_opts/NULL EXTRAS=/abs/path/to/build_gem5_cosim/pymtl_rv64gc_core
scons setconfig build/NULL_CHI RUBY_PROTOCOL_MI_example=n RUBY_PROTOCOL_CHI=y PROTOCOL=\"CHI\"
scons build/NULL_CHI/gem5.opt -j$(nproc) EXTRAS=/abs/path/to/build_gem5_cosim/pymtl_rv64gc_core
```

See [examples/ex05_gem5_cosim/README.md](../../../../examples/ex05_gem5_cosim/README.md)
for the complete 4-core RV64GC + gem5 Ruby CHI walkthrough and CL example.

---

## Running Tests

The test suite includes unit tests, live Python worker tests, and strict
`-Wall -Wextra -Werror` C++17 compilation & execution tests against lightweight
mock gem5 headers (so tests run in seconds with no gem5 install required):

```bash
pytest pymtl3/passes/backends/gem5/test/ -v -p pytest_plugin.pytest_pymtl3
pytest examples/ex05_gem5_cosim/rv64gc/test/ -v -p pytest_plugin.pytest_pymtl3
```
