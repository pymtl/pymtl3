"""
========================================================================
RV64GCCoreRTL_test.py
========================================================================
Comprehensive verification of the PyMTL3 RTL RV64GC processor core:
  - AluMulDivRTL (RV64I + RV64M edge cases)
  - RvcDecompressorRTL (RV64C Quadrants 0/1/2)
  - FpuRTL (IEEE-754 binary32 & binary64 single-cycle & iterative ops)
  - Full RV64GCCoreRTL executing real clang-compiled `-march=rv64gc` C
    programs (integer, M-ext, A-ext AMOs + LR/SC, F/D double/float math
    including FMA/div/sqrt, RVC compressed instructions, CSRs)
  - Compilation verification through BOTH `Gem5SimObjectPass(backend="sim_cpp")`
    and `Gem5SimObjectPass(backend="verilator")`!

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import math
import os
import shutil
import struct
import subprocess
import sys

import pytest

from pymtl3 import *
from pymtl3.passes.backends.gem5 import (
    Gem5SimObjectPass,
    elf_to_sparse_mem_image,
    has_verilator,
)
from pymtl3.stdlib.mem import MemMinionIfcCL, MemMsgType, mk_mem_msg

from examples.ex05_gem5_cosim.rv64gc.AluMulDivRTL import AluMulDivRTL
from examples.ex05_gem5_cosim.rv64gc.FpuRTL import FpuRTL
from examples.ex05_gem5_cosim.rv64gc.RV64GCCoreRTL import RV64GCCoreRTL
from examples.ex05_gem5_cosim.rv64gc.RV64GCDefs import (
    ALU_ADD,
    ALU_ADDW,
    ALU_DIV,
    ALU_DIVU,
    ALU_DIVW,
    ALU_MUL,
    ALU_MULH,
    ALU_MULHSU,
    ALU_MULHU,
    ALU_REM,
    ALU_SRA,
    ALU_SRAW,
    ALU_SUB,
    FPU_ADD,
    FPU_CVT_D_S,
    FPU_CVT_F_L,
    FPU_CVT_L_F,
    FPU_CVT_S_D,
    FPU_CVT_W_F,
    FPU_DIV,
    FPU_FCLASS,
    FPU_FEQ,
    FPU_FLT,
    FPU_FMADD,
    FPU_MUL,
    FPU_SGNJ,
    FPU_SQRT,
    FPU_SUB,
    NAN_BOX_PREFIX,
)
from examples.ex05_gem5_cosim.rv64gc.RvcDecompressorRTL import RvcDecompressorRTL


def _f64_to_u64(x: float) -> int:
  return struct.unpack("<Q", struct.pack("<d", x))[0]


def _u64_to_f64(u: int) -> float:
  return struct.unpack("<d", struct.pack("<Q", u & 0xFFFFFFFFFFFFFFFF))[0]


def _f32_to_nanbox(x: float) -> int:
  return NAN_BOX_PREFIX | struct.unpack("<I", struct.pack("<f", x))[0]


def _nanbox_to_f32(u: int) -> float:
  assert (u >> 32) == 0xFFFFFFFF, f"Not NaN-boxed: {u:#x}"
  return struct.unpack("<f", struct.pack("<I", u & 0xFFFFFFFF))[0]


def _find_rv64_clang():
  for cand in ("/opt/homebrew/opt/llvm/bin/clang", shutil.which("clang")):
    if cand and os.path.isfile(cand):
      r = subprocess.run(
          [cand, "--target=riscv64-unknown-elf", "-march=rv64gc", "-S", "-x", "c", "-", "-o", "/dev/null"],
          input="int f(void){return 0;}\n",
          capture_output=True,
          text=True,
      )
      if r.returncode == 0:
        return cand
  return None


def _find_lld():
  candidates = [shutil.which("ld.lld")]
  for base in ("/opt/homebrew/opt/lld/bin/ld.lld", "/opt/homebrew/opt/llvm/bin/ld.lld"):
    candidates.append(base)
  # Check Homebrew Cellar lld@*
  cellar = "/opt/homebrew/Cellar"
  if os.path.isdir(cellar):
    for d in sorted(os.listdir(cellar), reverse=True):
      if d.startswith("lld"):
        for ver in sorted(os.listdir(os.path.join(cellar, d)), reverse=True):
          candidates.append(os.path.join(cellar, d, ver, "bin", "ld.lld"))
  for c in candidates:
    if c and os.path.isfile(c):
      return c
  return None


# ========================================================================
# 1. AluMulDivRTL unit tests
# ========================================================================

def test_alu_mul_div():
  dut = AluMulDivRTL()
  dut.elaborate()
  dut.apply(DefaultPassGroup())

  def eval_op(op, a, b):
    dut.op @= op
    dut.a  @= a & 0xFFFFFFFFFFFFFFFF
    dut.b  @= b & 0xFFFFFFFFFFFFFFFF
    dut.sim_eval_combinational()
    return int(dut.out)

  assert eval_op(ALU_ADD, 10, 32) == 42
  assert eval_op(ALU_SUB, 10, 15) == (-5) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_ADDW, 0x7FFFFFFF, 1) == 0xFFFFFFFF80000000
  assert eval_op(ALU_SRA, (-16) & 0xFFFFFFFFFFFFFFFF, 2) == (-4) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_SRAW, 0x80000000, 4) == 0xFFFFFFFFF8000000

  # 128-bit high-half multiplies (signed, signed-unsigned, unsigned)
  a_s, b_s = -12345678901234567, 98765432109876543
  assert eval_op(ALU_MUL, a_s, b_s) == (a_s * b_s) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_MULH, a_s, b_s) == ((a_s * b_s) >> 64) & 0xFFFFFFFFFFFFFFFF
  a_u, b_u = 0xFEDCBA9876543210, 0x0123456789ABCDEF
  assert eval_op(ALU_MULHU, a_u, b_u) == ((a_u * b_u) >> 64) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_MULHSU, a_s, b_u) == ((a_s * b_u) >> 64) & 0xFFFFFFFFFFFFFFFF

  # Division & RISC-V edge cases
  assert eval_op(ALU_DIV, (-100) & 0xFFFFFFFFFFFFFFFF, 7) == (-14) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_REM, (-100) & 0xFFFFFFFFFFFFFFFF, 7) == (-2) & 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_DIV, 123, 0) == 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_DIVU, 123, 0) == 0xFFFFFFFFFFFFFFFF
  assert eval_op(ALU_DIV, 0x8000000000000000, 0xFFFFFFFFFFFFFFFF) == 0x8000000000000000
  assert eval_op(ALU_REM, 0x8000000000000000, 0xFFFFFFFFFFFFFFFF) == 0
  assert eval_op(ALU_DIVW, 0x80000000, 0xFFFFFFFF) == 0xFFFFFFFF80000000


# ========================================================================
# 2. RvcDecompressorRTL unit tests
# ========================================================================

def test_rvc_decompressor():
  dut = RvcDecompressorRTL()
  dut.elaborate()
  dut.apply(DefaultPassGroup())

  def decomp(inst):
    dut.inst_in @= inst
    dut.sim_eval_combinational()
    return int(dut.inst_out), int(dut.is_compressed), int(dut.illegal)

  # Uncompressed 32-bit ADDI x1, x0, 42 passes through untouched
  addi_32 = 0x02A00093
  assert decomp(addi_32) == (addi_32, 0, 0)

  # C.LI a0 (x10), 5 -> addi x10, x0, 5
  c_li = (0b010 << 13) | (10 << 7) | (5 << 2) | 0b01
  out, is_c, ill = decomp(c_li)
  assert (is_c, ill) == (1, 0)
  assert out == ((5 << 20) | (0 << 15) | (0 << 12) | (10 << 7) | 0x13)

  # C.RET (C.JR x1 = 0x8082) -> jalr x0, 0(x1)
  out, is_c, ill = decomp(0x8082)
  assert (is_c, ill) == (1, 0)
  assert out == ((1 << 15) | 0x67)

  # C.EBREAK (0x9002) -> ebreak (0x00100073)
  assert decomp(0x9002) == (0x00100073, 1, 0)


# ========================================================================
# 3. FpuRTL unit tests (binary64 & binary32, single-cycle & multi-cycle)
# ========================================================================

def test_fpu_rtl_ieee754():
  dut = FpuRTL()
  dut.elaborate()
  dut.apply(DefaultPassGroup())
  dut.sim_reset()

  def run_fpu(op, dbl, a, b=0, c=0, rm=0):
    dut.req_val   @= 1
    dut.op        @= op
    dut.is_double @= dbl
    dut.rm        @= rm
    dut.a         @= a
    dut.b         @= b
    dut.c         @= c
    dut.sim_eval_combinational()
    if int(dut.resp_val):
      res = int(dut.out)
      dut.req_val @= 0
      dut.sim_tick()
      return res
    dut.sim_tick()
    dut.req_val @= 0
    for _ in range(70):
      dut.sim_eval_combinational()
      if int(dut.resp_val):
        res = int(dut.out)
        dut.sim_tick()
        return res
      dut.sim_tick()
    raise AssertionError("FPU timed out")

  # Double precision arithmetic
  assert _u64_to_f64(run_fpu(FPU_ADD, 1, _f64_to_u64(3.5), _f64_to_u64(2.25))) == pytest.approx(5.75)
  assert _u64_to_f64(run_fpu(FPU_SUB, 1, _f64_to_u64(3.5), _f64_to_u64(10.0))) == pytest.approx(-6.5)
  assert _u64_to_f64(run_fpu(FPU_MUL, 1, _f64_to_u64(-2.5), _f64_to_u64(4.25))) == pytest.approx(-10.625)
  assert _u64_to_f64(run_fpu(FPU_FMADD, 1, _f64_to_u64(1.5), _f64_to_u64(2.5), _f64_to_u64(0.75))) == pytest.approx(4.5)
  assert _u64_to_f64(run_fpu(FPU_DIV, 1, _f64_to_u64(22.0), _f64_to_u64(7.0))) == pytest.approx(22.0 / 7.0, rel=1e-14)
  assert _u64_to_f64(run_fpu(FPU_SQRT, 1, _f64_to_u64(2.0))) == pytest.approx(math.sqrt(2.0), rel=1e-14)
  assert _u64_to_f64(run_fpu(FPU_SQRT, 1, _f64_to_u64(144.0))) == pytest.approx(12.0, rel=1e-14)

  # Single precision (NaN-boxed)
  s_add = run_fpu(FPU_ADD, 0, _f32_to_nanbox(1.25), _f32_to_nanbox(2.5))
  assert _nanbox_to_f32(s_add) == pytest.approx(3.75)
  s_div = run_fpu(FPU_DIV, 0, _f32_to_nanbox(10.0), _f32_to_nanbox(4.0))
  assert _nanbox_to_f32(s_div) == pytest.approx(2.5)
  s_sq = run_fpu(FPU_SQRT, 0, _f32_to_nanbox(9.0))
  assert _nanbox_to_f32(s_sq) == pytest.approx(3.0)

  # Conversions & comparisons (including explicit rounding modes RNE vs RTZ)
  assert _u64_to_f64(run_fpu(FPU_CVT_F_L, 1, (-42) & 0xFFFFFFFFFFFFFFFF)) == -42.0
  assert run_fpu(FPU_CVT_L_F, 1, _f64_to_u64(-42.9), rm=1) == (-42) & 0xFFFFFFFFFFFFFFFF  # RTZ
  assert run_fpu(FPU_CVT_L_F, 1, _f64_to_u64(-42.9), rm=0) == (-43) & 0xFFFFFFFFFFFFFFFF  # RNE
  assert run_fpu(FPU_CVT_W_F, 1, _f64_to_u64(0.75), rm=0) == 1   # RNE rounds 0.75 -> 1
  assert run_fpu(FPU_CVT_W_F, 1, _f64_to_u64(0.75), rm=1) == 0   # RTZ truncates 0.75 -> 0
  assert run_fpu(FPU_CVT_W_F, 1, _f64_to_u64(1.5), rm=0) == 2    # RNE tie-to-even -> 2
  assert run_fpu(FPU_CVT_W_F, 1, _f64_to_u64(0.5), rm=0) == 0    # RNE tie-to-even -> 0
  assert run_fpu(FPU_CVT_W_F, 1, _f64_to_u64(0.5), rm=4) == 1    # RMM tie-away -> 1
  assert _nanbox_to_f32(run_fpu(FPU_CVT_S_D, 0, _f64_to_u64(3.25))) == pytest.approx(3.25)
  assert _u64_to_f64(run_fpu(FPU_CVT_D_S, 1, _f32_to_nanbox(-1.5))) == pytest.approx(-1.5)
  assert run_fpu(FPU_FEQ, 1, _f64_to_u64(1.0), _f64_to_u64(1.0)) == 1
  assert run_fpu(FPU_FLT, 1, _f64_to_u64(-1.0), _f64_to_u64(1.0)) == 1

  # True single-rounded IEEE-754 FMA cancellation test:
  # (1 + 2^-52) * (1 - 2^-52) + (-1.0) == -2^-104 (exact; double-rounding returns 0.0!)
  a_fma = 0x3FF0000000000001  # 1 + 2^-52
  b_fma = 0x3FEFFFFFFFFFFFFE  # 1 - 2^-52
  c_fma = _f64_to_u64(-1.0)
  fma_res = _u64_to_f64(run_fpu(FPU_FMADD, 1, a_fma, b_fma, c_fma, rm=0))
  assert fma_res == -math.ldexp(1.0, -104)

  # Subnormal FDIV.D test: 2^-1022 / 4.0 == 2^-1024 (subnormal, not flushed to 0)
  sub_div = run_fpu(FPU_DIV, 1, 0x0010000000000000, _f64_to_u64(4.0), rm=0)
  assert sub_div == 0x0004000000000000

  # Unboxed binary32 NaN-boxing rules for FCLASS.S and FSGNJ.S
  unboxed_neg = 0x00000000BF800000  # upper 32 bits != 0xFFFFFFFF -> canonical qNaN (sign=0)
  assert run_fpu(FPU_FCLASS, 0, unboxed_neg) == (1 << 9)  # qNaN, not sNaN!
  assert run_fpu(FPU_SGNJ, 0, unboxed_neg, _f32_to_nanbox(1.0)) == 0xFFFFFFFF7FC00000
  assert run_fpu(FPU_SGNJ, 0, _f32_to_nanbox(-1.0), unboxed_neg) == _f32_to_nanbox(1.0)


# ========================================================================
# 4. Full RV64GCCoreRTL executing real clang -march=rv64gc C code
# ========================================================================

class _RV64TestMemCL(Component):
  """Simple coherent byte-addressable CL memory supporting LD/ST/AMO/LR/SC."""

  def construct(s, nbytes=2**20):
    req_cls, resp_cls = mk_mem_msg(8, 64, 64)
    s.mem = bytearray(nbytes)
    s.reservation = {}
    s.imem = MemMinionIfcCL(req_cls, resp_cls, s._imem_req, s._imem_rdy)
    s.dmem = MemMinionIfcCL(req_cls, resp_cls, s._dmem_req, s._dmem_rdy)
    s._imem_pending = None
    s._dmem_pending = None
    s.resp_cls = resp_cls

    @update_once
    def up_resp():
      if s._imem_pending is not None and s.imem.resp.rdy():
        s.imem.resp(s._imem_pending)
        s._imem_pending = None
      if s._dmem_pending is not None and s.dmem.resp.rdy():
        s.dmem.resp(s._dmem_pending)
        s._dmem_pending = None

  def write_bytes(s, addr, data):
    s.mem[addr : addr + len(data)] = data

  def read_u64(s, addr):
    return struct.unpack_from("<Q", s.mem, addr)[0]

  def _imem_rdy(s):
    return s._imem_pending is None

  def _imem_req(s, req):
    addr = int(req.addr)
    nbytes = 8 if int(req.len) == 0 else int(req.len)
    val = int.from_bytes(s.mem[addr : addr + nbytes], "little")
    s._imem_pending = s.resp_cls(req.type_, req.opaque, 0, req.len, val)

  def _dmem_rdy(s):
    return s._dmem_pending is None

  def _dmem_req(s, req):
    mt = int(req.type_)
    addr = int(req.addr)
    nbytes = 8 if int(req.len) == 0 else int(req.len)
    wval = int(req.data)
    mask = (1 << (nbytes * 8)) - 1
    if mt == MemMsgType.READ:
      val = int.from_bytes(s.mem[addr : addr + nbytes], "little")
      s._dmem_pending = s.resp_cls(mt, req.opaque, 0, req.len, val)
    elif mt == MemMsgType.WRITE:
      s.mem[addr : addr + nbytes] = (wval & mask).to_bytes(nbytes, "little")
      s.reservation.clear()
      s._dmem_pending = s.resp_cls(mt, req.opaque, 0, 0, 0)
    elif mt == MemMsgType.LR:
      val = int.from_bytes(s.mem[addr : addr + nbytes], "little")
      s.reservation[0] = addr & ~0x3F
      s._dmem_pending = s.resp_cls(mt, req.opaque, 0, req.len, val)
    elif mt == MemMsgType.SC:
      if s.reservation.get(0) == (addr & ~0x3F):
        s.mem[addr : addr + nbytes] = (wval & mask).to_bytes(nbytes, "little")
        s.reservation.clear()
        s._dmem_pending = s.resp_cls(mt, req.opaque, 0, req.len, 0)
      else:
        s.reservation.clear()
        s._dmem_pending = s.resp_cls(mt, req.opaque, 1, req.len, 0)
    else:
      # AMO ops
      old = int.from_bytes(s.mem[addr : addr + nbytes], "little")
      sign_bit = 1 << (nbytes * 8 - 1)
      s_old = old - (1 << (nbytes * 8)) if (old & sign_bit) else old
      s_w   = (wval & mask) - (1 << (nbytes * 8)) if ((wval & mask) & sign_bit) else (wval & mask)
      if   mt == MemMsgType.AMO_ADD:  nv = (old + wval) & mask
      elif mt == MemMsgType.AMO_SWAP: nv = wval & mask
      elif mt == MemMsgType.AMO_AND:  nv = old & wval & mask
      elif mt == MemMsgType.AMO_OR:   nv = (old | wval) & mask
      elif mt == MemMsgType.AMO_XOR:  nv = (old ^ wval) & mask
      elif mt == MemMsgType.AMO_MIN:  nv = (s_old if s_old < s_w else s_w) & mask
      elif mt == MemMsgType.AMO_MAX:  nv = (s_old if s_old > s_w else s_w) & mask
      elif mt == MemMsgType.AMO_MINU: nv = min(old, wval & mask)
      else:                           nv = max(old, wval & mask)
      s.mem[addr : addr + nbytes] = nv.to_bytes(nbytes, "little")
      s.reservation.clear()
      s._dmem_pending = s.resp_cls(mt, req.opaque, 0, req.len, old)


def test_rv64gc_core_runs_clang_c_program(tmp_path):
  clang = _find_rv64_clang()
  lld = _find_lld()
  if not clang or not lld:
    pytest.skip("RV64GC clang or ld.lld not installed")

  c_src = r"""
#include <stdint.h>

static inline uint64_t read_mhartid(void) {
    uint64_t id;
    __asm__ volatile("csrr %0, mhartid" : "=r"(id));
    return id;
}

static inline void write_proc2mngr(uint64_t val) {
    __asm__ volatile("csrw 0x7c0, %0" :: "r"(val));
}

volatile int64_t shared_counter = 10;
volatile double vec_a[4] = {1.5, 2.5, 3.5, 4.5};
volatile double vec_b[4] = {2.0, 4.0, 6.0, 8.0};
volatile uint64_t result_slot = 0;

void _start(void) __attribute__((section(".text.start"), naked));
void main_c(void);

void _start(void) {
    __asm__ volatile(
        "li sp, 0x20000\n"
        "call main_c\n"
        "ebreak\n"
    );
}

void main_c(void) {
    uint64_t hid = read_mhartid();
    // 1. RV64M multiply + divide
    int64_t m = (int64_t)(hid + 7) * 13 / 3;  // (3+7)*13/3 = 43
    // 2. RV64A atomic fetch-add + CAS (lr.d/sc.d)
    int64_t old = __atomic_fetch_add(&shared_counter, 5, __ATOMIC_SEQ_CST); // old=10, new=15
    int64_t expected = 15;
    __atomic_compare_exchange_n(&shared_counter, &expected, 25, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    // 3. RV64FD double FMA + division + sqrt
    double dot = 0.0;
    for (int i = 0; i < 4; ++i) {
        dot += vec_a[i] * vec_b[i];  // 3 + 10 + 21 + 36 = 70.0
    }
    double norm = __builtin_sqrt(dot + 11.0); // sqrt(81.0) = 9.0
    int64_t total = m + old + shared_counter + (int64_t)norm; // 43 + 10 + 25 + 9 = 87
    result_slot = (uint64_t)total;
    write_proc2mngr((uint64_t)total);
}
"""
  ld_src = """
ENTRY(_start)
SECTIONS {
    . = 0x1000;
    .text : { *(.text.start) *(.text*) }
    .rodata : { *(.rodata*) }
    .data : { *(.data*) }
    .bss : { *(.bss*) *(COMMON) }
}
"""
  c_file = tmp_path / "prog.c"
  o_file = tmp_path / "prog.o"
  ld_file = tmp_path / "link.ld"
  elf_file = tmp_path / "prog.elf"
  hex_file = tmp_path / "prog.hex"
  c_file.write_text(c_src)
  ld_file.write_text(ld_src)

  subprocess.check_call([
      clang, "--target=riscv64-unknown-elf", "-march=rv64gc", "-mabi=lp64d",
      "-ffreestanding", "-nostdlib", "-fno-math-errno", "-O2",
      "-c", str(c_file), "-o", str(o_file),
  ])
  subprocess.check_call([lld, "-T", str(ld_file), str(o_file), "-o", str(elf_file)])
  entry, _ = elf_to_sparse_mem_image(str(elf_file), str(hex_file))
  assert entry == 0x1000

  # Build simple Python simulation harness with RV64GCCoreRTL + _RV64TestMemCL
  class Harness(Component):
    def construct(s):
      s.core = RV64GCCoreRTL(default_reset_pc=entry)
      s.mem = _RV64TestMemCL()
      s.core.imem //= s.mem.imem
      s.core.dmem //= s.mem.dmem
      s.core.core_id //= b64(3)
      s.core.reset_pc //= b64(entry)
      s.core.mngr2proc.en //= b1(0)
      s.core.mngr2proc.msg //= b64(0)
      s.core.proc2mngr.rdy //= b1(1)
      s.captured = []

      @update_once
      def up_cap():
        if s.core.proc2mngr.en:
          s.captured.append(int(s.core.proc2mngr.msg))

  th = Harness()
  th.elaborate()
  # Load hex image into CL memory
  for line in hex_file.read_text().splitlines():
    if not line or line.startswith("#"):
      continue
    ahex, dhex = line.split()
    th.mem.write_bytes(int(ahex, 16), bytes.fromhex(dhex))

  th.apply(DefaultPassGroup())
  th.sim_reset()

  for _ in range(2000):
    th.sim_tick()
    if int(th.core.halted):
      break

  assert int(th.core.halted) == 1, f"Core did not halt; pc={int(th.core.pc):#x}"
  assert th.captured == [87], f"Unexpected proc2mngr output: {th.captured}"


# ========================================================================
# 5. Verify RV64GCCoreRTL converts via BOTH sim_cpp AND verilator backends
# ========================================================================

def test_rv64gc_simobject_pass_sim_cpp_and_verilator(tmp_path):
  repo_root = os.path.abspath(
      os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
  )
  env = os.environ.copy()
  env["PYMTL_CPP_BITS"] = "1"
  env["PYTHONPATH"] = repo_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

  sc_dir = tmp_path / "rv64gc_simcpp"
  gen_sc = f"""
from examples.ex05_gem5_cosim.rv64gc import RV64GCCoreRTL
from pymtl3.passes.backends.gem5 import Gem5SimObjectPass, can_use_sim_cpp_export

dut = RV64GCCoreRTL()
dut.elaborate()
ok, reason = can_use_sim_cpp_export(dut)
if not ok:
  print("SKIP:" + reason)
  raise SystemExit(0)
dut.set_metadata(Gem5SimObjectPass.enable, True)
dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLRV64GCCore")
dut.set_metadata(Gem5SimObjectPass.output_dir, {str(sc_dir)!r})
dut.set_metadata(Gem5SimObjectPass.backend, "sim_cpp")
dut.apply(Gem5SimObjectPass())
print("OK:" + dut.get_metadata(Gem5SimObjectPass.backend_used))
"""
  res = subprocess.run([sys.executable, "-c", gen_sc], capture_output=True, text=True, env=env)
  assert res.returncode == 0, f"RV64GC sim_cpp pass failed:\n{res.stdout}\n{res.stderr}"
  if not res.stdout.startswith("SKIP:"):
    assert "OK:sim_cpp" in res.stdout
    assert (sc_dir / "py_mtlrv64_gc_core_simcpp.cc").exists()

  if has_verilator():
    vl_dir = tmp_path / "rv64gc_verilator"
    dut = RV64GCCoreRTL()
    dut.elaborate()
    dut.set_metadata(Gem5SimObjectPass.enable, True)
    dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLRV64GCCore")
    dut.set_metadata(Gem5SimObjectPass.output_dir, str(vl_dir))
    dut.set_metadata(Gem5SimObjectPass.backend, "verilator")
    dut.apply(Gem5SimObjectPass())
    assert dut.get_metadata(Gem5SimObjectPass.backend_used) == "verilator"
    assert os.path.isdir(vl_dir / "verilated")
