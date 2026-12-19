"""
========================================================================
benchmarks/models.py
========================================================================
Diverse PyMTL3 hardware models for benchmarking Python vs C++ engines:
  1. pipeline_64      - Pure RTL 64-stage 32-bit ALU pipeline + LFSR + CRC
  2. systolic_4x4     - Pure RTL 4x4 32-bit MAC systolic array
  3. checksum_rtl     - Pure RTL 128-bit ChecksumRTL (from examples/ex02_cksum)
  4. scc_arbiter_ring - Pure RTL 16-node dynamic combinational SCC ring
  5. proc_rtl_vvadd   - Hybrid RTL+CL 5-stage RISC-V ProcRTL + MagicMemoryCL
  6. proc_cl_vvadd    - Pure CL RISC-V ProcCL + MagicMemoryCL
  7. large_netlist    - Large-scale 1,000-stage register+ALU chain

Author : Moyang Wang
  Date : Dec 15, 2026
"""
from pymtl3 import *
from pymtl3.stdlib.basic_rtl import RegRst

from examples.ex02_cksum.ChecksumRTL import ChecksumRTL
from examples.ex03_proc.NullXcel import NullXcelRTL
from examples.ex03_proc.ProcCL import ProcCL
from examples.ex03_proc.ProcRTL import ProcRTL
from examples.ex03_proc.test.harness import TestHarness
from examples.ex03_proc.ubmark.proc_ubmark_vvadd_unopt import ubmark_vvadd_unopt


# -------------------------------------------------------------------------
# 1. Pure RTL: 64-stage 32-bit ALU Pipeline with LFSR stimulus + CRC sink
# -------------------------------------------------------------------------

class PipeStageRTL(Component):
  def construct(s, stage_id=0):
    s.in_ = InPort(Bits32)
    s.out = OutPort(Bits32)
    s.comb = Wire(Bits32)
    s.reg_ = RegRst(Bits32, reset_value=0)
    s.reg_.in_ //= s.comb
    s.out //= s.reg_.out

    k = Bits32((stage_id * 0x9e3779b1 + 0x13579bdf) & 0xffffffff)

    @update
    def up_stage():
      x = s.in_ ^ k
      y = (x + ((x << 5) | (x >> 27))) ^ (x >> 11)
      s.comb @= y


class Pipeline64Top(Component):
  def construct(s, nstages=64):
    s.sig_out = OutPort(Bits32)
    s.lfsr = Wire(Bits32)
    s.crc = Wire(Bits32)
    s.stages = [PipeStageRTL(i) for i in range(nstages)]

    s.stages[0].in_ //= s.lfsr
    for i in range(nstages - 1):
      s.stages[i + 1].in_ //= s.stages[i].out
    s.sig_out //= s.crc

    @update_ff
    def up_lfsr_crc():
      if s.reset:
        s.lfsr <<= Bits32(0xace11234)
        s.crc <<= Bits32(0)
      else:
        bit = (s.lfsr[0:1] ^ s.lfsr[1:2] ^ s.lfsr[21:22] ^ s.lfsr[31:32])
        s.lfsr <<= (s.lfsr >> 1) | (zext(bit, 32) << 31)
        s.crc <<= ((s.crc << 1) | (s.crc >> 31)) ^ s.stages[-1].out


# -------------------------------------------------------------------------
# 2. Pure RTL: 4x4 Systolic Multiply-Accumulate Array
# -------------------------------------------------------------------------

class MacPE(Component):
  def construct(s):
    s.a_in  = InPort(Bits32)
    s.b_in  = InPort(Bits32)
    s.a_out = OutPort(Bits32)
    s.b_out = OutPort(Bits32)
    s.acc   = OutPort(Bits32)
    s.prod  = Wire(Bits32)

    @update
    def up_mul():
      s.prod @= s.a_in * s.b_in

    @update_ff
    def up_pe():
      if s.reset:
        s.a_out <<= 0
        s.b_out <<= 0
        s.acc   <<= 0
      else:
        s.a_out <<= s.a_in
        s.b_out <<= s.b_in
        s.acc   <<= s.acc + s.prod


class Systolic4x4Top(Component):
  def construct(s, dim=4):
    s.sig_out = OutPort(Bits32)
    s.pes = [[MacPE() for _ in range(dim)] for _ in range(dim)]
    s.row_gen = [Wire(Bits32) for _ in range(dim)]
    s.col_gen = [Wire(Bits32) for _ in range(dim)]

    for r in range(dim):
      s.pes[r][0].a_in //= s.row_gen[r]
      for c in range(dim - 1):
        s.pes[r][c + 1].a_in //= s.pes[r][c].a_out

    for c in range(dim):
      s.pes[0][c].b_in //= s.col_gen[c]
      for r in range(dim - 1):
        s.pes[r + 1][c].b_in //= s.pes[r][c].b_out

    @update_ff
    def up_stim():
      if s.reset:
        for i in range(dim):
          s.row_gen[i] <<= Bits32(i + 1)
          s.col_gen[i] <<= Bits32((i + 1) * 7)
      else:
        for i in range(dim):
          s.row_gen[i] <<= s.row_gen[i] + Bits32(3 + i)
          s.col_gen[i] <<= s.col_gen[i] ^ (s.col_gen[i] << 3) ^ Bits32(0x1f + i)

    @update
    def up_digest():
      acc = Bits32(0)
      for r in range(dim):
        for c in range(dim):
          acc = acc ^ s.pes[r][c].acc
      s.sig_out @= acc


# -------------------------------------------------------------------------
# 3. Pure RTL: Wide 128-bit ChecksumRTL Driver Wrapper
# -------------------------------------------------------------------------

class ChecksumRTLBenchTop(Component):
  def construct(s):
    s.sig_out = OutPort(Bits32)
    s.dut = ChecksumRTL()
    s.dut.send.rdy //= 1

    s.cnt = Wire(Bits32)
    s.digest = Wire(Bits32)
    s.sig_out //= s.digest

    # Feed 128-bit packets via 4x32-bit slices into dut.recv.msg
    s.w0 = Wire(Bits32)
    s.w1 = Wire(Bits32)
    s.w2 = Wire(Bits32)
    s.w3 = Wire(Bits32)
    s.dut.recv.msg[0:32]   //= s.w0
    s.dut.recv.msg[32:64]  //= s.w1
    s.dut.recv.msg[64:96]  //= s.w2
    s.dut.recv.msg[96:128] //= s.w3

    @update
    def up_drive():
      s.dut.recv.en @= s.dut.recv.rdy
      s.w0 @= s.cnt
      s.w1 @= (s.cnt ^ Bits32(0x5a5a5a5a)) + Bits32(17)
      s.w2 @= (s.cnt << 3) ^ Bits32(0x12345678)
      s.w3 @= (s.cnt >> 1) + Bits32(0x9abcdef0)

    @update_ff
    def up_state():
      if s.reset:
        s.cnt <<= 0
        s.digest <<= 0
      else:
        if s.dut.recv.en:
          s.cnt <<= s.cnt + 1
        if s.dut.send.en:
          s.digest <<= (s.digest ^ s.dut.send.msg) + Bits32(1)


# -------------------------------------------------------------------------
# 4. Pure RTL: 16-node Dynamic Combinational SCC Ring
# -------------------------------------------------------------------------

class SccNode(Component):
  """Node in a combinational ring where tokens propagate around the ring
  until a rotating stop bit terminates propagation (true multi-iter SCC)."""
  def construct(s):
    s.stop  = InPort(Bits1)
    s.token_in = InPort(Bits8)
    s.token_out = OutPort(Bits8)

    @update
    def up_ring():
      if s.stop:
        s.token_out @= Bits8(1)
      else:
        s.token_out @= s.token_in + Bits8(1)


class SccArbiterRingTop(Component):
  def construct(s, N=16):
    s.sig_out = OutPort(Bits32)
    s.nodes = [SccNode() for _ in range(N)]
    s.stop_idx = Wire(Bits4)
    s.acc = Wire(Bits32)
    s.sig_out //= s.acc

    # Ring topology creates a single N-node combinational SCC!
    for i in range(N):
      s.nodes[(i + 1) % N].token_in //= s.nodes[i].token_out

    @update
    def up_stops():
      for i in range(N):
        s.nodes[i].stop @= (s.stop_idx == i)

    mid = N // 2

    @update_ff
    def up_step():
      if s.reset:
        s.stop_idx <<= 0
        s.acc <<= 0
      else:
        s.stop_idx <<= s.stop_idx + Bits4(1)
        s.acc <<= s.acc + zext(s.nodes[0].token_out, 32) + zext(s.nodes[mid].token_out, 32)


# -------------------------------------------------------------------------
# 7. Large-Scale Netlist: 1,000-stage Register+Adder Chain
# -------------------------------------------------------------------------

class ChainElem(Component):
  def construct(s):
    s.in_ = InPort(Bits32)
    s.out = OutPort(Bits32)
    s.tmp = Wire(Bits32)

    @update
    def up_comb():
      s.tmp @= s.in_ + Bits32(1)

    @update_ff
    def up_reg():
      if s.reset:
        s.out <<= 0
      else:
        s.out <<= s.tmp


class LargeNetlistTop(Component):
  def construct(s, N=1000):
    s.sig_out = OutPort(Bits32)
    s.elems = [ChainElem() for _ in range(N)]
    s.seed = Wire(Bits32)

    s.elems[0].in_ //= s.seed
    for i in range(N - 1):
      s.elems[i + 1].in_ //= s.elems[i].out
    s.sig_out //= s.elems[-1].out

    @update_ff
    def up_seed():
      if s.reset:
        s.seed <<= 1
      else:
        s.seed <<= s.seed + 3


# -------------------------------------------------------------------------
# 8. Large-Scale Irregular Topology: 8-Stage x 32-PE Butterfly Network (256 PEs)
# -------------------------------------------------------------------------

class ButterflySwitchPE(Component):
  """2x2 data-dependent compare-and-mix switching PE (non-affine shuffle network)."""
  def construct(s):
    s.in0  = InPort(Bits32)
    s.in1  = InPort(Bits32)
    s.out0 = OutPort(Bits32)
    s.out1 = OutPort(Bits32)
    s.m0   = Wire(Bits32)
    s.m1   = Wire(Bits32)

    @update
    def up_switch():
      if (s.in0 ^ s.in1) & Bits32(1):
        s.m0 @= s.in1 + (s.in0 >> 3)
        s.m1 @= s.in0 ^ (s.in1 << 1)
      else:
        s.m0 @= s.in0 + (s.in1 >> 3)
        s.m1 @= s.in1 ^ (s.in0 << 1)

    @update_ff
    def up_reg():
      if s.reset:
        s.out0 <<= 0
        s.out1 <<= 0
      else:
        s.out0 <<= s.m0
        s.out1 <<= s.m1


class ButterflyNetTop(Component):
  """8-stage Omega/butterfly switching network (64 lanes = 32 PEs/stage = 256 PEs).

  Exercises irregular non-affine inter-stage bit-shuffle wiring and conditional
  data-dependent switching muxes across 514 blocks and 576 32-bit registers.
  """
  def construct(s, nstages=8, nlanes=64):
    assert nlanes % 2 == 0
    npe = nlanes // 2
    s.sig_out = OutPort(Bits32)
    s.src = [Wire(Bits32) for _ in range(nlanes)]
    s.pes = [[ButterflySwitchPE() for _ in range(npe)] for _ in range(nstages)]

    # Stage 0 inputs from stimulus generators
    for p in range(npe):
      s.pes[0][p].in0 //= s.src[2 * p]
      s.pes[0][p].in1 //= s.src[2 * p + 1]

    # Irregular perfect-shuffle + stage-dependent stride permutation between stages
    for st in range(nstages - 1):
      stride = 1 << (st % 5)
      for lane in range(nlanes):
        # Perfect shuffle with stage-varying XOR permutation (non-affine!)
        dst_lane = (((lane << 1) | (lane >> 5)) & (nlanes - 1)) ^ stride
        src_pe, src_port = lane // 2, lane % 2
        dst_pe, dst_port = dst_lane // 2, dst_lane % 2
        src_sig = s.pes[st][src_pe].out0 if src_port == 0 else s.pes[st][src_pe].out1
        if dst_port == 0:
          s.pes[st + 1][dst_pe].in0 //= src_sig
        else:
          s.pes[st + 1][dst_pe].in1 //= src_sig

    @update_ff
    def up_stim():
      if s.reset:
        for i in range(nlanes):
          s.src[i] <<= Bits32((i * 0x9e3779b1 + 0x13579bdf) & 0xffffffff)
      else:
        for i in range(nlanes):
          s.src[i] <<= (s.src[i] + Bits32(i * 3 + 7)) ^ (s.src[i] >> 5)

    @update
    def up_digest():
      acc = Bits32(0)
      for p in range(npe):
        acc = acc ^ s.pes[nstages - 1][p].out0 ^ s.pes[nstages - 1][p].out1
      s.sig_out @= acc


# -------------------------------------------------------------------------
# Benchmark Registry
# -------------------------------------------------------------------------

def build_benchmark(name):
  """Returns (kind, factory_fn, default_cycles, supports_mamba, description)."""
  if name == "pipeline_64":
    return (
        "pure_rtl",
        lambda: Pipeline64Top(nstages=64),
        20000,
        True,
        "Pure RTL 64-stage 32-bit ALU pipeline + LFSR + CRC",
    )
  if name == "systolic_4x4":
    return (
        "pure_rtl",
        lambda: Systolic4x4Top(dim=4),
        20000,
        True,
        "Pure RTL 4x4 32-bit systolic MAC array (16 PEs)",
    )
  if name == "checksum_rtl":
    return (
        "pure_rtl",
        lambda: ChecksumRTLBenchTop(),
        20000,
        True,
        "Pure RTL 128-bit ChecksumRTL (8 StepUnits + PipeQueue)",
    )
  if name == "scc_arbiter_ring":
    return (
        "pure_rtl",
        lambda: SccArbiterRingTop(N=16),
        10000,
        True,
        "Pure RTL 16-node combinational SCC feedback ring",
    )
  if name == "proc_rtl_vvadd":
    return (
        "proc",
        lambda: (TestHarness(ProcRTL, NullXcelRTL, 0, 0, 0, 1), ubmark_vvadd_unopt),
        None,
        True,
        "Hybrid RTL+CL 5-stage RISC-V ProcRTL running vvadd",
    )
  if name == "proc_cl_vvadd":
    return (
        "proc",
        lambda: (TestHarness(ProcCL, NullXcelRTL, 0, 0, 0, 1), ubmark_vvadd_unopt),
        None,
        True,
        "Pure CL RISC-V ProcCL + MagicMemoryCL running vvadd",
    )
  if name == "large_netlist_1000":
    return (
        "pure_rtl",
        lambda: LargeNetlistTop(N=1000),
        2000,
        True,
        "Large-scale 1,000-stage register+adder chain (2,001 blocks)",
    )
  if name == "pipeline_512":
    return (
        "pure_rtl",
        lambda: Pipeline64Top(nstages=512),
        5000,
        True,
        "Large-scale 512-stage heterogeneous 32-bit ALU pipeline (1,025 blocks)",
    )
  if name == "systolic_16x16":
    return (
        "pure_rtl",
        lambda: Systolic4x4Top(dim=16),
        5000,
        True,
        "Large-scale 16x16 32-bit systolic MAC array (256 PEs, 514 blocks)",
    )
  if name == "butterfly_256":
    return (
        "pure_rtl",
        lambda: ButterflyNetTop(nstages=8, nlanes=64),
        5000,
        True,
        "Large-scale 8-stage 256-PE irregular butterfly switch network (514 blocks)",
    )
  if name == "large_netlist_4000":
    return (
        "pure_rtl",
        lambda: LargeNetlistTop(N=4000),
        1000,
        True,
        "Extra-large 4,000-stage register+adder chain (8,001 blocks)",
    )
  if name.startswith("riscv_multicore_"):
    nc = int(name.split("_")[-1])
    from benchmarks.multicore_riscv import MultiCoreRiscvTop
    cyc = 2000 if nc <= 4 else (1000 if nc <= 8 else 500)
    return (
        "pure_rtl",
        lambda nc=nc: MultiCoreRiscvTop(num_cores=nc),
        cyc,
        True,
        f"Mamba DAC'18-style {nc}-core 5-stage RTL RISC-V multicore running matmul",
    )
  raise ValueError(f"Unknown benchmark: {name}")


ALL_BENCHMARKS = [
    "pipeline_64",
    "systolic_4x4",
    "checksum_rtl",
    "scc_arbiter_ring",
    "proc_rtl_vvadd",
    "proc_cl_vvadd",
    "large_netlist_1000",
    "pipeline_512",
    "systolic_16x16",
    "butterfly_256",
    "large_netlist_4000",
    "riscv_multicore_1",
    "riscv_multicore_32",
]

LARGE_BENCHMARKS = [
    "large_netlist_1000",
    "pipeline_512",
    "systolic_16x16",
    "butterfly_256",
    "large_netlist_4000",
]
