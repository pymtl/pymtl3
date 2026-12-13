# PyMTL3 → Chisel Translation Pass (`pymtl3.passes.backends.chisel`)

`ChiselTranslationPass` translates PyMTL3 RTL component hierarchies into clean,
idiomatic **[Chisel](https://www.chisel-lang.org)** (Scala) source code that works
directly with the standard Chisel toolchain (**`scala-cli`**, **`sbt`**, and
**CIRCT `firtool`** → SystemVerilog → Verilator / synthesis).

---

## Architecture Overview

`ChiselTranslationPass` builds directly on PyMTL3's official RTLIR pipeline:

```text
PyMTL3 Component Hierarchy
   │
   ├── StructuralRTLIRGenL4Pass      (ports, wires, constants, interfaces, subcomponents, connections)
   ├── BehavioralRTLIRGenL5Pass      (@update and @update_ff ASTs)
   └── BehavioralRTLIRTypeCheckL5Pass (bitwidths, freevars, tmpvars, BitStructs)
   │
   ▼
ChiselTranslator (pymtl3/passes/backends/chisel/ChiselTranslator.py)
   │
   ▼
Standard Chisel 7 (.scala)
   │
   ├── scala-cli / sbt + ChiselStage + CIRCT firtool ──► SystemVerilog (.sv)
   └── Optional VerilogVerilatorImportPass co-simulation inside PyMTL3
```

### RTLIR → Chisel Semantic Mapping

| PyMTL3 Construct | Generated Chisel 7 Construct | Notes |
|---|---|---|
| `Component` | `class <UniqueName> extends RawModule` | Uses `RawModule` with explicit `clk: Clock()` and `reset: UInt(1.W)` so PyMTL3's explicit `if s.reset:` semantics and port names match 1-to-1. |
| `InPort` / `OutPort` | `val p = IO(Input/Output(...))` | Combinational outputs are initialized with `p := 0.U.asTypeOf(p)` (Chisel last-connect semantics prevent FIRRTL uninitialized-sink errors). |
| `@bitstruct` | `class <StructName> extends Bundle` | Registered in topological dependency order; fields preserve PyMTL3 MSB→LSB packing order. |
| `Interface` (`RecvIfcRTL`, `SendIfcRTL`, etc.) | Flattened ports `ifc__port` | Matches PyMTL3 `VerilogTranslationPass` naming so generated modules remain ABI-compatible with PyMTL3 harnesses. |
| `Wire` (comb only) | `val w = WireDefault(0.U.asTypeOf(...))` | Full-width combinational wires. |
| `Wire` / `OutPort` written in `@update_ff` | `val w = withClock(clk) { Reg(...) }` | Sequential `OutPort`s get a backing `_reg_<p>` register connected via `<p> := _reg_<p>`. All `@update_ff` blocks run inside `withClock(clk) { ... }`. |
| Subcomponent array (homogeneous) | `val arr = Seq.fill(N)(Module(new Sub))` | Compact idiomatic Scala; supports arbitrary multi-dimensional arrays (`Seq.fill(R)(Seq.fill(C)(...))`). |
| Subcomponent array (heterogeneous / parameterized) | Shared `trait _SubCompIface_k extends RawModule` + `Seq[_SubCompIface_k](...)` | Allows indexed loops (`stages(i).out`) across parameterized modules with distinct generated classes (e.g., `PipeStageRTL__stage_id_0..63`). |
| Partially connected subcomponent inputs | `sub.in_ := 0.U.asTypeOf(sub.in_)` | Guarantees FIRRTL full-initialization while letting later structural connections / `@update` blocks override via Chisel last-connect semantics. |
| Structural bit/part slice connections (`a[0:32] //= w0`, ...) | Coalesced `a := Cat(w3, w2, w1, w0)` | Chisel forbids LHS subword assignment; contiguous/gapped slices are automatically merged in MSB→LSB order with zero-filled gaps. |
| Behavioral bit/part slice writes in `@update` | Shadow `Vec(nb, Bool())` wire + `w := _vec_w.asUInt` | Preserves last-connect bit-level updates cleanly. |
| `TmpVar` in `@update` / `@update_ff` | Scala `var` (if never assigned inside `if`) or `WireDefault` (if assigned inside `if`) | Using Scala `var` for loop accumulators (`acc = acc ^ x`) avoids spurious FIRRTL combinational loops. |
| Compile-time `int` expressions (`Bits32((i + 1) * 7)`) | Evaluated in Scala `Int` / `Long` / `BigInt` before `.U(N.W)` | Prevents narrow-width overflow on Python loop variables (`for i in range(dim):`). |
| `a * b` | `((a) * (b))(N - 1, 0)` | Truncates Chisel's `2N`-bit product back to PyMTL3's `N`-bit wrapping multiplication semantics. |
| `a << b` / `a >> b` (dynamic) | `Mux(b >= N.U, 0.U(N.W), ...)` with `ceil(log2(N))`-bit shift amount | Prevents FIRRTL shift-width explosion while matching PyMTL3's overshift-to-zero semantics. |
| `zext` / `sext` / `trunc` / `concat` / `reduce_*` | `Cat(0.U(...), v)` / `v.asSInt.pad(N).asUInt` / `v(N-1, 0)` / `Cat(...)` / `.andR` `.orR` `.xorR` | Exact bitwidth preservation. |
| Large netlists (> 200 connections) | Chunked `private def _connect_k(): Unit` helpers | Avoids the JVM 64 KB `<init>()` bytecode limit on 1,000+ component hierarchies. |
| Top-level `BitStruct` ports (`emit_packed_wrapper=True`) | Thin `class <Top>_Packed extends RawModule` with `desiredName = "<Top>"` | Packs `Bundle` ports into `UInt(N.W)` at the module boundary so emitted SystemVerilog drops directly into PyMTL3's `VerilogVerilatorImportPass`. |

---

## Configuration Options (`ChiselTranslationPass` / `ChiselTranslationConfigs`)

Set metadata keys on the target component before calling `top.apply(ChiselTranslationPass())`:

| Metadata Key | Type | Default | Description |
|---|---|---|---|
| `ChiselTranslationPass.enable` | `bool` | `False` | Enable Chisel translation on this component. |
| `ChiselTranslationPass.explicit_file_name` | `str` | `""` | Output `.scala` file path (defaults to `<top_module>.scala`). |
| `ChiselTranslationPass.explicit_module_name` | `str` | `""` | Override the generated top-level Scala class & Verilog module name. |
| `ChiselTranslationPass.package_name` | `str` | `""` | Optional Scala `package ...` header. |
| `ChiselTranslationPass.chisel_version` | `str` | `"7.17.0"` | Chisel version used in `//> using` directives (7.17.0 bundles native ARM64 & x86_64 CIRCT `firtool`). |
| `ChiselTranslationPass.scala_version` | `str` | `"2.13.16"` | Scala version used in `//> using` directives. |
| `ChiselTranslationPass.emit_scala_cli_header` | `bool` | `False` | Emit `//> using ...` directives at the top of the file for single-command `scala-cli run`. |
| `ChiselTranslationPass.emit_main` | `bool` | `False` | Emit `object <Top>Main extends App` calling `ChiselStage.emitSystemVerilog(...)`. |
| `ChiselTranslationPass.emit_packed_wrapper` | `bool` | `False` | Emit a packed-port wrapper around top-level `Bundle` ports for PyMTL3 Verilator import compatibility. |

Output metadata populated on the translated component:
- `ChiselTranslationPass.translated` (`bool`)
- `ChiselTranslationPass.translated_filename` (`str`)
- `ChiselTranslationPass.translated_top_module` (`str`)
- `ChiselTranslationPass.translated_src` (`str`)

---

## Side-by-Side Examples (PyMTL3 RTL → Chisel 7 Scala)

Full runnable `.py` / `.scala` example pairs (all verified end-to-end with `scala-cli` + Chisel 7.17.0 + CIRCT `firtool`) live in [`examples/`](examples/README.md):

| Example | PyMTL3 Source | Generated Chisel 7 | Highlights |
|---|---|---|---|
| 1. Combinational ALU | [01_alu_comb.py](examples/01_alu_comb.py) | [01_alu_comb.scala](examples/01_alu_comb.scala) | `when`/`.elsewhen`/`.otherwise`, wrapping `*`, bounded dynamic shifts, `concat`, `reduce_*` |
| 2. Sequential MAC | [02_mac_seq.py](examples/02_mac_seq.py) | [02_mac_seq.scala](examples/02_mac_seq.scala) | `@update_ff` + `withClock(clk) { Reg(...) }`, explicit reset, backing output register |
| 3. Streaming Struct Pipe | [03_bitstruct_ifc.py](examples/03_bitstruct_ifc.py) | [03_bitstruct_ifc.scala](examples/03_bitstruct_ifc.scala) | `@bitstruct` → `Bundle`, `RecvIfcRTL`/`SendIfcRTL` flattening, `PacketPipeRTL_Packed` |
| 4. 2×2 Systolic Array | [04_systolic_array.py](examples/04_systolic_array.py) | [04_systolic_array.scala](examples/04_systolic_array.scala) | 2D `Seq.fill`, `for`-loop `TmpVar` XOR accumulator, structural mesh wiring |

### Quick Preview: `MacUnitRTL` ([02_mac_seq.py](examples/02_mac_seq.py) → [02_mac_seq.scala](examples/02_mac_seq.scala))

**Input PyMTL3 RTL:**

```python
class MacUnitRTL(Component):
  def construct(s):
    s.en = InPort(Bits1)
    s.clear = InPort(Bits1)
    s.a = InPort(Bits32)
    s.b = InPort(Bits32)
    s.acc = OutPort(Bits32)
    s.prod = Wire(Bits32)

    @update
    def up_mul():
      s.prod @= s.a * s.b

    @update_ff
    def up_acc():
      if s.reset | s.clear:
        s.acc <<= 0
      elif s.en:
        s.acc <<= s.acc + s.prod
```

**Generated Chisel 7 (Scala):**

```scala
class MacUnitRTL extends RawModule {
  val a = IO(Input(UInt(32.W)))
  val acc = IO(Output(UInt(32.W)))
  val b = IO(Input(UInt(32.W)))
  val clear = IO(Input(UInt(1.W)))
  val clk = IO(Input(Clock()))
  val en = IO(Input(UInt(1.W)))
  val reset = IO(Input(UInt(1.W)))
  val prod = WireDefault(0.U.asTypeOf(UInt(32.W)))
  val _reg_acc = withClock(clk) { Reg(UInt(32.W)) }
  acc := _reg_acc
  withClock(clk) {
    // @update_ff up_acc
    when ((((reset) | (clear)) =/= 0.U)) {
      _reg_acc := 0.U(32.W)
    } .elsewhen ((en =/= 0.U)) {
      _reg_acc := ((_reg_acc) + (prod))
    }
  }
  // @update up_mul
  prod := (((a) * (b))(31, 0))
}
```

---

## Quick Start & Standard Chisel Toolchain Usage

### 1. Translate a PyMTL3 Component to Standalone Chisel (`scala-cli`)

```python
from pymtl3 import *
from pymtl3.passes.backends.chisel import ChiselTranslationPass

dut = MyDesignRTL()
dut.elaborate()
dut.set_metadata(ChiselTranslationPass.enable, True)
dut.set_metadata(ChiselTranslationPass.emit_scala_cli_header, True)
dut.set_metadata(ChiselTranslationPass.emit_main, True)
dut.set_metadata(ChiselTranslationPass.explicit_file_name, "MyDesignRTL.scala")
dut.apply(ChiselTranslationPass())
```

Compile and elaborate directly to SystemVerilog with `scala-cli` (no `build.sbt` needed):

```bash
scala-cli run MyDesignRTL.scala -- ./sv_out
# Produces ./sv_out/MyDesignRTL_noparam.sv via CIRCT firtool
```

### 2. Use Generated Chisel Inside a Standard `sbt` Project

Set `emit_scala_cli_header = False` (the default) and an optional `package_name`:

```python
dut.set_metadata(ChiselTranslationPass.enable, True)
dut.set_metadata(ChiselTranslationPass.package_name, "myproj.rtl")
dut.set_metadata(ChiselTranslationPass.emit_main, True)
dut.set_metadata(ChiselTranslationPass.explicit_file_name, "src/main/scala/MyDesignRTL.scala")
dut.apply(ChiselTranslationPass())
```

Use a standard Chisel 7 `build.sbt`:

```scala
scalaVersion := "2.13.16"

val chiselVersion = "7.17.0"
libraryDependencies += "org.chipsalliance" %% "chisel" % chiselVersion
addCompilerPlugin("org.chipsalliance" % "chisel-plugin" % chiselVersion cross CrossVersion.full)

scalacOptions ++= Seq(
  "-language:reflectiveCalls",
  "-deprecation",
  "-feature",
  "-Xcheckinit",
  "-Ymacro-annotations",
)
```

Then run:

```bash
sbt "runMain myproj.rtl.MyDesignRTL_noparamMain ./sv_out"
```

### 3. End-to-End PyMTL3 → Chisel → CIRCT `firtool` → Verilator Co-Simulation

`ChiselToolchain` automates the full pipeline and imports the Chisel-generated
SystemVerilog back into PyMTL3 via `VerilogVerilatorImportPass` for cycle-by-cycle
equivalence verification or benchmarking:

```python
from pymtl3 import DefaultPassGroup
from pymtl3.passes.backends.chisel import translate_chisel_and_import_verilator

dut = MyDesignRTL()
dut.elaborate()
imported, sv_path, scala_path = translate_chisel_and_import_verilator(
    dut, work_dir="./chisel_build", fast=True
)
imported.apply(DefaultPassGroup())
imported.sim_reset()
imported.sim_tick()
```

---

## Prerequisites & Platform Notes

- **Java**: OpenJDK 17 or 21 (`brew install openjdk@21` on macOS).
- **Chisel build tool**: [`scala-cli`](https://scala-cli.virtuslab.org) (`brew install Virtuslab/scala-cli/scala-cli`) or `sbt`.
- **Apple Silicon (`arm64`) note**: Default `chisel_version = "7.17.0"` bundles native `arm64` CIRCT `firtool-1.162.0` (older Chisel 6.x releases shipped x86_64-only `firtool`).
- **Verilator** (only needed for `translate_chisel_and_import_verilator`): Verilator 4.x or 5.x (`brew install verilator`).

---

## Running the Test Suite

```bash
PYTHONPATH=. pytest pymtl3/passes/backends/chisel/test/ChiselTranslationPass_test.py -v
```

Tests verify cycle-by-cycle bit-exact equivalence against PyMTL3's `DefaultPassGroup` across:
1. Configuration options (`explicit_module_name`, `package_name`, `emit_main=False`, etc.)
2. Combinational ALU operations (`+`, `-`, `*`, `&`, `|`, `^`, `~`, shifts, `zext`, `sext`, `trunc`, `concat`, `reduce_*`, `if/elif/else`, ternary)
3. Sequential registers, dynamic `RegFile` indexing, and structural/behavioral slice coalescing
4. `@bitstruct` (`Bundle`), `RecvIfcRTL`/`SendIfcRTL` interfaces, and packed top-level wrappers
5. Heterogeneous parameterized subcomponent arrays with negative indexing and `for`-loop accumulators
6. 128-bit `ChecksumRTL` (`examples/ex02_cksum`)
7. Full 5-stage pipelined RISC-V `ProcRTL` running `vvadd-unopt` inside PyMTL3's `TestHarness` (1,213 exact cycles + memory verification)

---

## Known Limitations

- **Pure synthesizable RTL subset**: Like `VerilogTranslationPass`, `ChiselTranslationPass` translates PyMTL3 RTL components (L4 structural + L5 behavioral RTLIR). CL/FL components (e.g., `MagicMemoryCL`, `ProcCL`) remain in Python and can co-simulate with Chisel-translated RTL modules via `translate_chisel_and_import_verilator(..., target_comp=harness.proc)`.
- **Static combinational cycles**: FIRRTL / CIRCT `firtool` strictly enforces static acyclicity (FIRRTL Specification §2.3). Designs containing a static combinational ring (such as `SccArbiterRingTop`, which breaks its cycle dynamically at runtime) translate to valid Scala/Chisel source, but CIRCT `firtool` rejects static combinational loops during elaboration.
