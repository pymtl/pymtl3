"""
========================================================================
ChiselTranslationConfigs.py
========================================================================
Configuration options for PyMTL3 -> Chisel translation pass.
"""
from pymtl3.passes.PassConfigs import BasePassConfigs, Checker


class ChiselTranslationConfigs(BasePassConfigs):
  Options = {
      # Enable Chisel translation on this component
      "enable": False,
      # Override generated Scala module class name
      "explicit_module_name": "",
      # Override output .scala file name
      "explicit_file_name": "",
      # Optional Scala package name (empty = default package)
      "package_name": "",
      # Target Chisel version for emitted scala-cli header / build metadata
      "chisel_version": "7.17.0",
      # Scala version for emitted scala-cli header
      "scala_version": "2.13.16",
      # Emit `//> using ...` scala-cli directives at top of standalone file
      "emit_scala_cli_header": False,
      # Emit an executable `object <Top>Main extends App` invoking ChiselStage
      "emit_main": False,
      # Emit a thin RawModule wrapper packing top-level Bundle ports to UInt
      # so generated Verilog matches PyMTL3 VerilogTranslationPass port layout
      "emit_packed_wrapper": False,
  }

  Checkers = {
      ("enable", "emit_scala_cli_header", "emit_main", "emit_packed_wrapper"):
          Checker(lambda v: isinstance(v, bool), "expects a boolean"),
      ("explicit_module_name", "explicit_file_name", "package_name",
       "chisel_version", "scala_version"):
          Checker(lambda v: isinstance(v, str), "expects a string"),
  }
