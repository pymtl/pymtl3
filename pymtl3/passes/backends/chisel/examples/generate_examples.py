#!/usr/bin/env python3
"""
========================================================================
generate_examples.py
========================================================================
Regenerate all readable Chisel 7 (.scala) example files from the
corresponding PyMTL3 RTL (.py) sources in this directory, and optionally
verify them end-to-end with `scala-cli` + CIRCT `firtool`.

Usage:
  PYTHONPATH=. python pymtl3/passes/backends/chisel/examples/generate_examples.py
  PYTHONPATH=. python pymtl3/passes/backends/chisel/examples/generate_examples.py --verify
"""
import argparse
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "../../../../.."))
if REPO_ROOT not in sys.path:
  sys.path.insert(0, REPO_ROOT)

from pymtl3.passes.backends.chisel import ChiselTranslationPass
from pymtl3.passes.backends.chisel.ChiselToolchain import (
    emit_systemverilog_from_chisel,
    has_chisel_toolchain,
)


def _load_cls(filename, cls_name):
  path = os.path.join(HERE, filename)
  mod_name = f"_chisel_ex_{filename[:-3]}"
  spec = importlib.util.spec_from_file_location(mod_name, path)
  mod = importlib.util.module_from_spec(spec)
  sys.modules[mod_name] = mod
  spec.loader.exec_module(mod)
  return getattr(mod, cls_name)


EXAMPLES = [
    ("01_alu_comb.py",      "Alu4OpRTL",     "01_alu_comb.scala",      False),
    ("02_mac_seq.py",       "MacUnitRTL",    "02_mac_seq.scala",       False),
    ("03_bitstruct_ifc.py", "PacketPipeRTL", "03_bitstruct_ifc.scala", True),
    ("04_systolic_array.py","Systolic2x2RTL","04_systolic_array.scala",False),
]


def main():
  p = argparse.ArgumentParser()
  p.add_argument("--verify", action="store_true",
                 help="Compile each generated .scala to SystemVerilog via scala-cli + firtool")
  args = p.parse_args()

  sv_root = tempfile.mkdtemp(prefix="chisel_examples_sv_") if args.verify else None

  for py_file, cls_name, scala_file, packed_wrapper in EXAMPLES:
    cls = _load_cls(py_file, cls_name)
    dut = cls()
    dut.elaborate()

    out_path = os.path.join(HERE, scala_file)
    dut.set_metadata(ChiselTranslationPass.enable, True)
    dut.set_metadata(ChiselTranslationPass.explicit_module_name, cls_name)
    dut.set_metadata(ChiselTranslationPass.explicit_file_name, out_path)
    dut.set_metadata(ChiselTranslationPass.emit_scala_cli_header, True)
    dut.set_metadata(ChiselTranslationPass.emit_main, True)
    dut.set_metadata(ChiselTranslationPass.emit_packed_wrapper, packed_wrapper)
    dut.apply(ChiselTranslationPass())

    size = os.path.getsize(out_path)
    print(f"Generated {scala_file:<26} ({size:>5} bytes) from {py_file} ({cls_name})")

    if args.verify:
      if not has_chisel_toolchain():
        raise RuntimeError("scala-cli + Java 17+ required for --verify")
      sv_path = emit_systemverilog_from_chisel(
          out_path, os.path.join(sv_root, cls_name), cls_name
      )
      print(f"  -> Verified SV via Chisel 7 + CIRCT firtool: {os.path.basename(sv_path)} ({os.path.getsize(sv_path)} bytes)")


if __name__ == "__main__":
  main()
