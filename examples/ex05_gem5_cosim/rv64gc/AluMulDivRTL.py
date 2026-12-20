"""
========================================================================
AluMulDivRTL.py
========================================================================
Pure combinational PyMTL3 RTL 64-bit RV64IM ALU, 128-bit high-half
multiplier (decomposed into 32x32 partial products so all intermediates
stay <= 64 bits for full sim_cpp and Verilog compatibility), and
RISC-V exact integer divider/remainder unit.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from pymtl3 import *

from .RV64GCDefs import (
    ALU_ADD,
    ALU_ADDW,
    ALU_AND,
    ALU_DIV,
    ALU_DIVU,
    ALU_DIVUW,
    ALU_DIVW,
    ALU_MUL,
    ALU_MULH,
    ALU_MULHSU,
    ALU_MULHU,
    ALU_MULW,
    ALU_OR,
    ALU_PASS_B,
    ALU_REM,
    ALU_REMU,
    ALU_REMUW,
    ALU_REMW,
    ALU_SLL,
    ALU_SLLW,
    ALU_SLT,
    ALU_SLTU,
    ALU_SRA,
    ALU_SRAW,
    ALU_SRL,
    ALU_SRLW,
    ALU_SUB,
    ALU_SUBW,
    ALU_XOR,
)


class AluMulDivRTL(Component):
  """Combinational 64-bit RV64IM ALU + Multiplier + Divider."""

  def construct(s):
    s.op  = InPort(Bits5)
    s.a   = InPort(Bits64)
    s.b   = InPort(Bits64)
    s.out = OutPort(Bits64)

    @update
    def up_alu():
      a = s.a
      b = s.b
      op = s.op
      res = b64(0)

      a_neg = a[63:64]
      b_neg = b[63:64]
      sh6 = zext(b[0:6], 64)
      sh5 = zext(b[0:5], 64)

      if op == b5(ALU_ADD):
        res = a + b
      elif op == b5(ALU_SUB):
        res = a - b
      elif op == b5(ALU_SLL):
        res = a << sh6
      elif op == b5(ALU_SLT):
        if a_neg != b_neg:
          res = b64(1) if a_neg == b1(1) else b64(0)
        else:
          res = b64(1) if a < b else b64(0)
      elif op == b5(ALU_SLTU):
        res = b64(1) if a < b else b64(0)
      elif op == b5(ALU_XOR):
        res = a ^ b
      elif op == b5(ALU_SRL):
        res = a >> sh6
      elif op == b5(ALU_SRA):
        if (a_neg == b1(1)) & (sh6 != b64(0)):
          res = (a >> sh6) | (~(b64(0xFFFFFFFFFFFFFFFF) >> sh6))
        else:
          res = a >> sh6
      elif op == b5(ALU_OR):
        res = a | b
      elif op == b5(ALU_AND):
        res = a & b

      # 32-bit word ops (*W) sign-extended to 64 bits
      elif op == b5(ALU_ADDW):
        w = trunc(a, 32) + trunc(b, 32)
        res = sext(w, 64)
      elif op == b5(ALU_SUBW):
        w = trunc(a, 32) - trunc(b, 32)
        res = sext(w, 64)
      elif op == b5(ALU_SLLW):
        w = trunc(a, 32) << trunc(sh5, 32)
        res = sext(w, 64)
      elif op == b5(ALU_SRLW):
        w = trunc(a, 32) >> trunc(sh5, 32)
        res = sext(w, 64)
      elif op == b5(ALU_SRAW):
        aw = trunc(a, 32)
        if (aw[31:32] == b1(1)) & (sh5 != b64(0)):
          w = (aw >> trunc(sh5, 32)) | (~(b32(0xFFFFFFFF) >> trunc(sh5, 32)))
        else:
          w = aw >> trunc(sh5, 32)
        res = sext(w, 64)

      # M extension: Multiply
      elif op == b5(ALU_MUL):
        res = a * b
      elif op == b5(ALU_MULW):
        w = trunc(a, 32) * trunc(b, 32)
        res = sext(w, 64)
      elif (op == b5(ALU_MULH)) | (op == b5(ALU_MULHSU)) | (op == b5(ALU_MULHU)):
        # Compute exact upper 64 bits of 64x64 product using 32x32 partial products.
        a_signed = (op == b5(ALU_MULH)) | (op == b5(ALU_MULHSU))
        b_signed = (op == b5(ALU_MULH))
        neg_a = a_signed & (a_neg == b1(1))
        neg_b = b_signed & (b_neg == b1(1))
        ua = (~a + b64(1)) if neg_a else a
        ub = (~b + b64(1)) if neg_b else b

        alo = ua & b64(0xFFFFFFFF)
        ahi = ua >> b64(32)
        blo = ub & b64(0xFFFFFFFF)
        bhi = ub >> b64(32)

        p0 = alo * blo
        p1 = alo * bhi
        p2 = ahi * blo
        p3 = ahi * bhi

        mid = (p0 >> b64(32)) + (p1 & b64(0xFFFFFFFF)) + (p2 & b64(0xFFFFFFFF))
        lo64 = (p0 & b64(0xFFFFFFFF)) | ((mid & b64(0xFFFFFFFF)) << b64(32))
        hi64 = p3 + (p1 >> b64(32)) + (p2 >> b64(32)) + (mid >> b64(32))

        if neg_a ^ neg_b:
          # Two's complement negate 128-bit (hi64, lo64)
          if lo64 == b64(0):
            res = ~hi64 + b64(1)
          else:
            res = ~hi64
        else:
          res = hi64

      # M extension: 64-bit & 32-bit Division / Remainder (exact RISC-V edge semantics)
      # Uses synthesizable restoring binary division so it works identically in
      # PyMTL3 DefaultPassGroup, sim_cpp, and VerilogTranslationPass/Verilator.
      elif (op == b5(ALU_DIVU)) | (op == b5(ALU_REMU)) | \
           (op == b5(ALU_DIV))  | (op == b5(ALU_REM))  | \
           (op == b5(ALU_DIVUW)) | (op == b5(ALU_REMUW)) | \
           (op == b5(ALU_DIVW))  | (op == b5(ALU_REMW)):
        is_w   = (op == b5(ALU_DIVUW)) | (op == b5(ALU_REMUW)) | (op == b5(ALU_DIVW)) | (op == b5(ALU_REMW))
        is_sgn = (op == b5(ALU_DIV))   | (op == b5(ALU_REM))   | (op == b5(ALU_DIVW)) | (op == b5(ALU_REMW))
        is_rem = (op == b5(ALU_REMU))  | (op == b5(ALU_REM))   | (op == b5(ALU_REMUW)) | (op == b5(ALU_REMW))

        if is_w:
          aw = trunc(a, 32)
          bw = trunc(b, 32)
          an = is_sgn & (aw[31:32] == b1(1))
          bn = is_sgn & (bw[31:32] == b1(1))
          div_zero = bw == b32(0)
          div_ovf  = is_sgn & (aw == b32(0x80000000)) & (bw == b32(0xFFFFFFFF))
          ua = zext((~aw + b32(1)) if an else aw, 64)
          ub = zext((~bw + b32(1)) if bn else bw, 64)
        else:
          an = is_sgn & (a_neg == b1(1))
          bn = is_sgn & (b_neg == b1(1))
          div_zero = b == b64(0)
          div_ovf  = is_sgn & (a == b64(0x8000000000000000)) & (b == b64(0xFFFFFFFFFFFFFFFF))
          ua = (~a + b64(1)) if an else a
          ub = (~b + b64(1)) if bn else b

        if div_zero:
          if is_rem:
            res = sext(a[0:32], 64) if is_w else a
          else:
            res = b64(0xFFFFFFFFFFFFFFFF)
        elif div_ovf:
          if is_rem:
            res = b64(0)
          else:
            res = b64(0xFFFFFFFF80000000) if is_w else b64(0x8000000000000000)
        else:
          # Restoring binary division (64 iterations for 64-bit, exact for 32-bit too)
          rem_u = b64(0)
          quo_u = b64(0)
          num_u = ua
          for _ in range(64):
            rem_u = (rem_u << b64(1)) | (num_u >> b64(63))
            num_u = num_u << b64(1)
            if rem_u >= ub:
              rem_u = rem_u - ub
              quo_u = (quo_u << b64(1)) | b64(1)
            else:
              quo_u = quo_u << b64(1)

          if is_rem:
            raw_r = (~rem_u + b64(1)) if an else rem_u
            res = sext(raw_r[0:32], 64) if is_w else raw_r
          else:
            raw_q = (~quo_u + b64(1)) if (an ^ bn) else quo_u
            res = sext(raw_q[0:32], 64) if is_w else raw_q
      elif op == b5(ALU_PASS_B):
        res = b

      s.out @= res
