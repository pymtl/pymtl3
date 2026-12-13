# PyMTL3 → Chisel 7 Translation Examples

This directory contains four progressive, self-contained **PyMTL3 RTL** (`.py`) designs alongside the exact **Chisel 7 (Scala)** (`.scala`) files emitted by `ChiselTranslationPass`. Every `.scala` file includes `scala-cli` directives and a `ChiselStage` `Main` entrypoint so it can be elaborated directly to SystemVerilog via CIRCT `firtool`.

## Example Index

| # | PyMTL3 RTL Source | Generated Chisel 7 Scala | Key Constructs Demonstrated |
|---|---|---|---|
| 1 | [01_alu_comb.py](01_alu_comb.py) | [01_alu_comb.scala](01_alu_comb.scala) | `@update`, `if`/`elif`/`else` → `when`/`.elsewhen`/`.otherwise`, wrapping `*`, bounded dynamic shifts, `zext`, `concat`, `reduce_and`/`or`/`xor` |
| 2 | [02_mac_seq.py](02_mac_seq.py) | [02_mac_seq.scala](02_mac_seq.scala) | `@update` + `@update_ff`, explicit synchronous reset, `WireDefault` vs `withClock(clk) { Reg(...) }` backing registers |
| 3 | [03_bitstruct_ifc.py](03_bitstruct_ifc.py) | [03_bitstruct_ifc.scala](03_bitstruct_ifc.scala) | `@bitstruct` → `Bundle`, `RecvIfcRTL`/`SendIfcRTL` flattening, `RegRst`/`RegEnRst` hierarchy, `emit_packed_wrapper=True` |
| 4 | [04_systolic_array.py](04_systolic_array.py) | [04_systolic_array.scala](04_systolic_array.scala) | 2D subcomponent array (`Seq.fill(2)(Seq.fill(2)(Module(...)))`), nested `for`-loop `TmpVar` XOR accumulator, structural mesh wiring |

## Running the Generated Chisel Files Directly

Compile and emit SystemVerilog for any example with the standard Chisel toolchain (`scala-cli` + CIRCT `firtool`):

```bash
scala-cli run pymtl3/passes/backends/chisel/examples/02_mac_seq.scala -- ./sv_out
# Produces ./sv_out/MacUnitRTL.sv
```

## Regenerating & Verifying All Examples

```bash
# Regenerate all .scala files from the .py sources
PYTHONPATH=. python pymtl3/passes/backends/chisel/examples/generate_examples.py

# Regenerate AND verify SystemVerilog elaboration via scala-cli + CIRCT firtool
PYTHONPATH=. python pymtl3/passes/backends/chisel/examples/generate_examples.py --verify
```
