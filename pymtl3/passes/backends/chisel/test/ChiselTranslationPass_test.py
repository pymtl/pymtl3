"""
========================================================================
ChiselTranslationPass_test.py
========================================================================
Unit and end-to-end equivalence tests for the PyMTL3 -> Chisel
translation pass (`pymtl3.passes.backends.chisel`).

Every end-to-end test translates a PyMTL3 RTL design into Chisel (Scala),
compiles it through the standard Chisel toolchain (`scala-cli` + Chisel 7
+ CIRCT `firtool` -> SystemVerilog), imports the generated SystemVerilog
via Verilator, and verifies cycle-by-cycle bit-exact equivalence against
PyMTL3's reference simulator.
"""
import contextlib
import io
import os
import shutil

import pytest

from pymtl3 import *
from pymtl3.passes.backends.chisel import (
    ChiselToolchain,
    ChiselTranslationPass,
    has_chisel_toolchain,
    translate_chisel_and_import_verilator,
)
from pymtl3.stdlib.basic_rtl import RegEnRst, RegRst
from pymtl3.stdlib.ifcs import RecvIfcRTL, SendIfcRTL
from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator

HAS_CHISEL = has_chisel_toolchain() and (shutil.which("verilator") is not None)
requires_chisel = pytest.mark.skipif(
    not HAS_CHISEL,
    reason="Requires scala-cli, Java 17+, and Verilator on PATH",
)


def _verify_pure_rtl_equivalence(make_dut, drive_fn, check_fn, tmp_path, cycles=64):
  """Run both PyMTL3 DefaultPassGroup and Chisel->firtool->Verilator side-by-side
  and assert cycle-by-cycle bit-exact output equality."""
  ref = make_dut()
  ref.apply(DefaultPassGroup())
  ref.sim_reset()

  dut = make_dut()
  dut.elaborate()
  imp, sv_path, scala_path = translate_chisel_and_import_verilator(
      dut, work_dir=str(tmp_path), fast=False
  )
  assert os.path.isfile(scala_path)
  assert os.path.isfile(sv_path)
  imp.apply(DefaultPassGroup())
  imp.sim_reset()

  try:
    for cyc in range(cycles):
      drive_fn(ref, cyc)
      drive_fn(imp, cyc)
      ref.sim_eval_combinational()
      imp.sim_eval_combinational()
      assert check_fn(ref) == check_fn(imp), (
          f"Mismatch at cycle {cyc} (comb): ref={check_fn(ref)} vs chisel={check_fn(imp)}"
      )
      ref.sim_tick()
      imp.sim_tick()
      assert check_fn(ref) == check_fn(imp), (
          f"Mismatch at cycle {cyc} (post-tick): ref={check_fn(ref)} vs chisel={check_fn(imp)}"
      )
  finally:
    finalize_verilator(imp)


# -------------------------------------------------------------------------
# 1. Code generation & configuration option tests (no external tools needed)
# -------------------------------------------------------------------------

class SimpleAdder(Component):
  def construct(s):
    s.a = InPort(Bits16)
    s.b = InPort(Bits16)
    s.sum = OutPort(Bits16)

    @update
    def up_add():
      s.sum @= s.a + s.b


def test_codegen_config_options(tmp_path):
  dut = SimpleAdder()
  dut.elaborate()
  out_file = str(tmp_path / "custom_adder.scala")
  dut.set_metadata(ChiselTranslationPass.enable, True)
  dut.set_metadata(ChiselTranslationPass.explicit_module_name, "MyAdderMod")
  dut.set_metadata(ChiselTranslationPass.explicit_file_name, out_file)
  dut.set_metadata(ChiselTranslationPass.package_name, "my.rtl.pkg")
  dut.set_metadata(ChiselTranslationPass.emit_scala_cli_header, False)
  dut.set_metadata(ChiselTranslationPass.emit_main, False)
  dut.apply(ChiselTranslationPass())

  assert dut.get_metadata(ChiselTranslationPass.translated) is True
  assert dut.get_metadata(ChiselTranslationPass.translated_top_module) == "MyAdderMod"
  assert dut.get_metadata(ChiselTranslationPass.translated_filename) == out_file

  src = dut.get_metadata(ChiselTranslationPass.translated_src)
  assert "package my.rtl.pkg" in src
  assert "class MyAdderMod extends RawModule" in src
  assert "//> using" not in src
  assert "extends App" not in src
  assert os.path.isfile(out_file)


# -------------------------------------------------------------------------
# 2. Combinational ALU: arithmetic, shifts, bit ops, zext/sext/trunc/concat/reduce
# -------------------------------------------------------------------------

class AluOpsRTL(Component):
  def construct(s):
    s.a = InPort(Bits16)
    s.b = InPort(Bits16)
    s.op = InPort(Bits4)
    s.out = OutPort(Bits16)
    s.flags = OutPort(Bits3)

    @update
    def up_alu():
      if s.op == 0:
        s.out @= s.a + s.b
      elif s.op == 1:
        s.out @= s.a - s.b
      elif s.op == 2:
        s.out @= s.a * s.b
      elif s.op == 3:
        s.out @= s.a & s.b
      elif s.op == 4:
        s.out @= s.a | s.b
      elif s.op == 5:
        s.out @= s.a ^ s.b
      elif s.op == 6:
        s.out @= ~s.a
      elif s.op == 7:
        s.out @= s.a << zext(s.b[0:5], 16)
      elif s.op == 8:
        s.out @= s.a >> zext(s.b[0:5], 16)
      elif s.op == 9:
        s.out @= zext(s.a[0:8], 16)
      elif s.op == 10:
        s.out @= sext(s.a[0:8], 16)
      elif s.op == 11:
        s.out @= concat(s.a[0:8], trunc(s.b, 8))
      else:
        s.out @= s.a if s.a < s.b else s.b

      s.flags @= concat(reduce_and(s.out), reduce_or(s.out), reduce_xor(s.out))


@requires_chisel
def test_chisel_alu_ops_equivalence(tmp_path):
  def drive(m, cyc):
    m.a @= (cyc * 0x1357 + 0x80ff) & 0xffff
    m.b @= (cyc * 0x2468 + 0x0013) & 0xffff
    m.op @= cyc % 13

  _verify_pure_rtl_equivalence(
      AluOpsRTL, drive, lambda m: (int(m.out), int(m.flags)), tmp_path, cycles=52
  )


# -------------------------------------------------------------------------
# 3. Sequential registers, dynamic RegFile array, & behavioral/structural slices
# -------------------------------------------------------------------------

class RegFileAndSlicesRTL(Component):
  def construct(s):
    s.wen = InPort(Bits1)
    s.waddr = InPort(Bits3)
    s.wdata = InPort(Bits32)
    s.raddr = InPort(Bits3)
    s.rdata = OutPort(Bits32)
    s.swapped = OutPort(Bits32)

    s.regs = [Wire(Bits32) for _ in range(8)]
    s.hi = Wire(Bits16)
    s.lo = Wire(Bits16)
    s.hi //= s.rdata[16:32]
    s.lo //= s.rdata[0:16]
    s.swapped[0:16] //= s.hi
    s.swapped[16:32] //= s.lo

    @update
    def up_read():
      s.rdata @= s.regs[s.raddr]

    @update_ff
    def up_write():
      if s.reset:
        for i in range(8):
          s.regs[i] <<= Bits32(i * 17 + 1)
      elif s.wen:
        s.regs[s.waddr] <<= s.wdata


@requires_chisel
def test_chisel_regfile_and_slices_equivalence(tmp_path):
  def drive(m, cyc):
    m.wen @= 1 if (cyc % 2 == 0) else 0
    m.waddr @= cyc & 7
    m.wdata @= (cyc * 0x9e3779b1 + 0x12345) & 0xffffffff
    m.raddr @= (cyc + 3) & 7

  _verify_pure_rtl_equivalence(
      RegFileAndSlicesRTL,
      drive,
      lambda m: (int(m.rdata), int(m.swapped)),
      tmp_path,
      cycles=40,
  )


# -------------------------------------------------------------------------
# 4. BitStruct (Bundle), Interfaces, & Packed Top-Level Wrapper
# -------------------------------------------------------------------------

@bitstruct
class PacketMsg:
  tag: Bits4
  addr: Bits12
  data: Bits16


class StructIfcPipeRTL(Component):
  def construct(s):
    s.recv = RecvIfcRTL(PacketMsg)
    s.send = SendIfcRTL(PacketMsg)

    s.buf_val = RegRst(Bits1, reset_value=0)
    s.buf_msg = RegEnRst(PacketMsg, reset_value=PacketMsg(0, 0, 0))

    s.recv.rdy //= lambda: ~s.buf_val.out | s.send.rdy
    s.send.en //= lambda: s.buf_val.out & s.send.rdy
    s.send.msg //= s.buf_msg.out

    @update
    def up_ctrl():
      s.buf_msg.en @= s.recv.en & s.recv.rdy
      s.buf_msg.in_ @= PacketMsg(
          s.recv.msg.tag ^ Bits4(0x5),
          s.recv.msg.addr + Bits12(1),
          s.recv.msg.data ^ Bits16(0x00ff),
      )
      if s.recv.en & s.recv.rdy:
        s.buf_val.in_ @= 1
      elif s.send.rdy:
        s.buf_val.in_ @= 0
      else:
        s.buf_val.in_ @= s.buf_val.out


@requires_chisel
def test_chisel_bitstruct_and_interface_equivalence(tmp_path):
  def drive(m, cyc):
    m.recv.en @= 1 if (cyc % 3 != 0) else 0
    m.recv.msg @= PacketMsg(cyc & 0xf, (cyc * 13) & 0xfff, (cyc * 0x1021) & 0xffff)
    m.send.rdy @= 1 if (cyc % 4 != 1) else 0

  _verify_pure_rtl_equivalence(
      StructIfcPipeRTL,
      drive,
      lambda m: (int(m.recv.rdy), int(m.send.en), int(m.send.msg.to_bits())),
      tmp_path,
      cycles=48,
  )


# -------------------------------------------------------------------------
# 5. Heterogeneous Parameterized Subcomponent Arrays + Negative Indexing + For-Loops
# -------------------------------------------------------------------------

class StageUnit(Component):
  def construct(s, k=0):
    s.in_ = InPort(Bits32)
    s.out = OutPort(Bits32)
    c = Bits32((k * 0x10101 + 7) & 0xffffffff)

    @update_ff
    def up_reg():
      if s.reset:
        s.out <<= 0
      else:
        s.out <<= (s.in_ + c) ^ (s.in_ >> 3)


class HeteroChainRTL(Component):
  def construct(s, n=4):
    s.in_ = InPort(Bits32)
    s.last_out = OutPort(Bits32)
    s.xor_all = OutPort(Bits32)
    s.stages = [StageUnit(i) for i in range(n)]

    s.stages[0].in_ //= s.in_
    for i in range(n - 1):
      s.stages[i + 1].in_ //= s.stages[i].out
    s.last_out //= s.stages[-1].out

    @update
    def up_xor():
      acc = Bits32(0)
      for i in range(n):
        acc = acc ^ s.stages[i].out
      s.xor_all @= acc


@requires_chisel
def test_chisel_hetero_subcomp_array_equivalence(tmp_path):
  def drive(m, cyc):
    m.in_ @= (cyc * 0x12345 + 9) & 0xffffffff

  _verify_pure_rtl_equivalence(
      lambda: HeteroChainRTL(n=4),
      drive,
      lambda m: (int(m.last_out), int(m.xor_all)),
      tmp_path,
      cycles=32,
  )


# -------------------------------------------------------------------------
# 6. Full Real-World Designs: 128-bit ChecksumRTL & 5-Stage RISC-V ProcRTL
# -------------------------------------------------------------------------

@requires_chisel
def test_chisel_checksum_rtl_equivalence(tmp_path):
  from benchmarks.models import ChecksumRTLBenchTop

  _verify_pure_rtl_equivalence(
      ChecksumRTLBenchTop,
      lambda _m, _c: None,
      lambda m: int(m.sig_out),
      tmp_path,
      cycles=200,
  )


@requires_chisel
def test_chisel_proc_rtl_vvadd_equivalence(tmp_path):
  from examples.ex03_proc.NullXcel import NullXcelRTL
  from examples.ex03_proc.ProcRTL import ProcRTL
  from examples.ex03_proc.test.harness import TestHarness
  from examples.ex03_proc.ubmark.proc_ubmark_vvadd_unopt import ubmark_vvadd_unopt

  # Reference PyMTL3 simulation
  ref = TestHarness(ProcRTL, NullXcelRTL, 0, 0, 0, 1)
  ref.apply(DefaultPassGroup())
  ref.load(ubmark_vvadd_unopt.gen_mem_image())
  ref.sim_reset()
  while not ref.done() and ref.sim_cycle_count() < 20000:
    ref.sim_tick()
  ref_cycles = ref.sim_cycle_count()

  # Chisel -> CIRCT firtool -> Verilator imported inside PyMTL3 TestHarness
  ch = TestHarness(ProcRTL, NullXcelRTL, 0, 0, 0, 1)
  ch.elaborate()
  imp, _sv, _sc = translate_chisel_and_import_verilator(
      ch, target_comp=ch.proc, work_dir=str(tmp_path), fast=True
  )
  imp.apply(DefaultPassGroup())
  imp.load(ubmark_vvadd_unopt.gen_mem_image())
  imp.sim_reset()
  try:
    while not imp.done() and imp.sim_cycle_count() < 20000:
      imp.sim_tick()
    assert imp.done()
    assert imp.sim_cycle_count() == ref_cycles
    with contextlib.redirect_stdout(io.StringIO()):
      ubmark_vvadd_unopt.verify(imp.mem.mem.mem)
  finally:
    finalize_verilator(imp)
