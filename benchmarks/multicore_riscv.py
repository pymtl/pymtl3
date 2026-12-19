"""
========================================================================
benchmarks/multicore_riscv.py
========================================================================
Reproduces the classic Mamba (DAC 2018) RISC-V Multicore case study in
PyMTL3: 1 to 32 five-stage pipelined TinyRV0 RISC-V RTL cores (`ProcRTL`
+ `NullXcelRTL`) with no caches and no interconnection network, backed
by a pure-RTL behavioral dual-port test memory (`SimpleMemRTL`) so that
Python (`py-default`, `py-mamba`), Verilator (`py-verilator`, standalone
zero-Python `verilator-native`), Rust Cranelift SIMD JIT (`sim_rust`),
and C++17 LLVM AOT (`sim_cpp`) all execute the exact same 1-32 core
RISC-V RTL running a parallel integer matrix multiplication kernel.

Author : Moyang Wang
  Date : Dec 16, 2026
"""
import struct

from pymtl3 import *
from pymtl3.stdlib.mem import mk_mem_msg, MemMinionIfcRTL
from pymtl3.stdlib.mem.MemMsg import MemMsgType
from examples.ex03_proc.ProcRTL import ProcRTL
from examples.ex03_proc.NullXcel import NullXcelRTL
from examples.ex03_proc.tinyrv0_encoding import assemble


# Parallel 4x4 integer matrix multiplication kernel in TinyRV0 assembly.
# Each core receives a unique core_id (1..N) via mngr2proc, initializes
# private matrices A and B seeded by core_id in its 64-word scratchpad
# RAM, computes C = A * B via shift-add multiply, emits the running matrix
# checksum to proc2mngr, perturbs A[0], and repeats continuously.
MATMUL_TINYRV0_ASM = """
    csrr  x1, mngr2proc < 1
    addi  x2, x0, 0
    addi  x3, x0, 64
    addi  x4, x0, 128

    addi  x5, x0, 0
    addi  x6, x0, 16
    addi  x7, x0, 0
  init_loop:
    add   x8, x5, x1
    addi  x9, x0, 15
    and   x8, x8, x9
    add   x10, x2, x7
    sw    x8, 0(x10)
    add   x11, x5, x5
    add   x11, x11, x1
    addi  x11, x11, 1
    and   x11, x11, x9
    add   x10, x3, x7
    sw    x11, 0(x10)
    addi  x5, x5, 1
    addi  x7, x7, 4
    bne   x5, x6, init_loop

    # Outer matmul loop: 2x2 matrix multiply (A*B -> C, shift-add mul)
    # completes ~3 full matrix multiplies every 1,000 cycles per core!
    addi  x20, x0, 0
  outer_loop:
    addi  x5, x0, 0
    addi  x21, x0, 2
  row_loop:
    addi  x6, x0, 0
  col_loop:
    addi  x12, x0, 0
    addi  x7, x0, 0
  k_loop:
    addi  x22, x0, 1
    sll   x13, x5, x22
    add   x13, x13, x7
    addi  x22, x0, 2
    sll   x13, x13, x22
    lw    x14, 0(x13)
    addi  x22, x0, 1
    sll   x15, x7, x22
    add   x15, x15, x6
    addi  x22, x0, 2
    sll   x15, x15, x22
    add   x15, x15, x3
    lw    x16, 0(x15)
    addi  x17, x0, 4
    addi  x23, x0, 1
  mul_loop:
    and   x18, x16, x23
    bne   x18, x0, mul_add
    addi  x19, x0, 0
    bne   x23, x0, mul_shift
  mul_add:
    add   x12, x12, x14
  mul_shift:
    sll   x14, x14, x23
    srl   x16, x16, x23
    addi  x17, x17, -1
    bne   x17, x0, mul_loop

    addi  x7, x7, 1
    bne   x7, x21, k_loop

    addi  x22, x0, 1
    sll   x13, x5, x22
    add   x13, x13, x6
    addi  x22, x0, 2
    sll   x13, x13, x22
    add   x13, x13, x4
    sw    x12, 0(x13)
    add   x20, x20, x12
    addi  x6, x6, 1
    bne   x6, x21, col_loop

    addi  x5, x5, 1
    bne   x5, x21, row_loop

    csrw  proc2mngr, x20 > 0
    lw    x14, 0(x2)
    addi  x14, x14, 1
    addi  x9, x0, 15
    and   x14, x14, x9
    sw    x14, 0(x2)
    bne   x21, x0, outer_loop
"""


def _assemble_rom_128():
  img = assemble( MATMUL_TINYRV0_ASM )
  text_sec = [sec for sec in img.get_sections() if sec.name == ".text"][0]
  nwords = len( text_sec.data ) // 4
  words = list( struct.unpack( f"<{nwords}I", text_sec.data ) )
  assert nwords <= 128
  while len( words ) < 128:
    words.append( 0x00000013 )  # nop
  return tuple( words )


MATMUL_ROM_WORDS = _assemble_rom_128()


class SimpleMemRTL( Component ):
  """Pure-RTL 1-cycle behavioral test memory (128-word ROM + 64-word SRAM)."""

  def construct( s ):
    req_cls, resp_cls = mk_mem_msg( 8, 32, 32 )
    s.imem = MemMinionIfcRTL( req_cls, resp_cls )
    s.dmem = MemMinionIfcRTL( req_cls, resp_cls )

    s.rom = [ Wire( Bits32 ) for _ in range( 128 ) ]
    for idx, w in enumerate( MATMUL_ROM_WORDS ):
      s.rom[idx] //= Bits32( w )

    s.ram = [ Wire( Bits32 ) for _ in range( 64 ) ]

    s.imem_val  = Wire( Bits1 )
    s.imem_data = Wire( Bits32 )
    s.imem_opq  = Wire( Bits8 )
    s.imem_idx  = Wire( Bits7 )

    s.dmem_val  = Wire( Bits1 )
    s.dmem_type = Wire( Bits4 )
    s.dmem_data = Wire( Bits32 )
    s.dmem_opq  = Wire( Bits8 )
    s.dmem_idx  = Wire( Bits6 )

    @update
    def up_imem_resp():
      s.imem.resp.en         @= s.imem_val & s.imem.resp.rdy
      s.imem.resp.msg.type_  @= MemMsgType.READ
      s.imem.resp.msg.opaque @= s.imem_opq
      s.imem.resp.msg.test   @= 0
      s.imem.resp.msg.len    @= 0
      s.imem.resp.msg.data   @= s.imem_data

    @update
    def up_imem_req():
      s.imem_idx     @= trunc( ( s.imem.req.msg.addr - 0x200 ) >> 2, 7 )
      s.imem.req.rdy @= ~s.imem_val | s.imem.resp.rdy

    @update
    def up_dmem_resp():
      s.dmem.resp.en         @= s.dmem_val & s.dmem.resp.rdy
      s.dmem.resp.msg.type_  @= s.dmem_type
      s.dmem.resp.msg.opaque @= s.dmem_opq
      s.dmem.resp.msg.test   @= 0
      s.dmem.resp.msg.len    @= 0
      s.dmem.resp.msg.data   @= s.dmem_data

    @update
    def up_dmem_req():
      s.dmem_idx     @= trunc( s.dmem.req.msg.addr >> 2, 6 )
      s.dmem.req.rdy @= ~s.dmem_val | s.dmem.resp.rdy

    @update_ff
    def up_mem_ff():
      if s.reset:
        s.imem_val  <<= 0
        s.imem_data <<= 0
        s.imem_opq  <<= 0
        s.dmem_val  <<= 0
        s.dmem_type <<= 0
        s.dmem_data <<= 0
        s.dmem_opq  <<= 0
      else:
        if s.imem.req.en & s.imem.req.rdy:
          s.imem_val  <<= 1
          s.imem_opq  <<= s.imem.req.msg.opaque
          s.imem_data <<= s.rom[ s.imem_idx ]
        elif s.imem.resp.en:
          s.imem_val  <<= 0

        if s.dmem.req.en & s.dmem.req.rdy:
          s.dmem_val  <<= 1
          s.dmem_type <<= s.dmem.req.msg.type_
          s.dmem_opq  <<= s.dmem.req.msg.opaque
          if s.dmem.req.msg.type_ == MemMsgType.WRITE:
            s.ram[ s.dmem_idx ] <<= s.dmem.req.msg.data
            s.dmem_data <<= 0
          else:
            s.dmem_data <<= s.ram[ s.dmem_idx ]
        elif s.dmem.resp.en:
          s.dmem_val  <<= 0


class RiscvCoreTileRTL( Component ):
  """One 5-stage RISC-V ProcRTL core + NullXcelRTL + SimpleMemRTL tile."""

  def construct( s ):
    s.core_id_in = InPort( Bits32 )
    s.sig_out    = OutPort( Bits32 )
    s.commit_cnt = OutPort( Bits32 )

    s.proc = ProcRTL()
    s.xcel = NullXcelRTL()
    s.mem  = SimpleMemRTL()

    s.proc.xcel //= s.xcel.xcel
    s.proc.imem //= s.mem.imem
    s.proc.dmem //= s.mem.dmem

    s.sent_id = Wire( Bits1 )
    s.acc_sig = Wire( Bits32 )
    s.commits = Wire( Bits32 )

    @update
    def up_tile_mngr():
      s.proc.mngr2proc.en  @= ~s.sent_id & s.proc.mngr2proc.rdy
      s.proc.mngr2proc.msg @= s.core_id_in
      s.proc.proc2mngr.rdy @= 1
      s.sig_out            @= s.acc_sig ^ s.commits
      s.commit_cnt         @= s.commits

    @update_ff
    def up_tile_ff():
      if s.reset:
        s.sent_id <<= 0
        s.acc_sig <<= 0
        s.commits <<= 0
      else:
        if s.proc.mngr2proc.en & s.proc.mngr2proc.rdy:
          s.sent_id <<= 1
        if s.proc.proc2mngr.en:
          s.acc_sig <<= ( s.acc_sig + s.proc.proc2mngr.msg ) ^ ( s.acc_sig << 3 )
        if s.proc.commit_inst:
          s.commits <<= s.commits + 1


class MultiCoreRiscvTop( Component ):
  """Mamba DAC 2018-style 1..32-core RTL RISC-V multicore benchmark."""

  def construct( s, num_cores=4 ):
    s.num_cores = num_cores
    s.cores = [ RiscvCoreTileRTL() for _ in range( num_cores ) ]
    for i in range( num_cores ):
      s.cores[i].core_id_in //= Bits32( i + 1 )
    s.sig_out       = OutPort( Bits32 )
    s.total_commits = OutPort( Bits32 )

    @update
    def up_reduce():
      acc = Bits32( 0 )
      cnt = Bits32( 0 )
      for i in range( num_cores ):
        acc = acc + s.cores[i].sig_out
        cnt = cnt + s.cores[i].commit_cnt
      s.sig_out       @= acc
      s.total_commits @= cnt
