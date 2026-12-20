"""
========================================================================
FpuRTL.py
========================================================================
Pure PyMTL3 RTL IEEE-754 single-precision (F) and double-precision (D)
floating-point unit for RV64GC.

All internal signals are <= 64 bits so this module compiles cleanly with
PyMTL3 DefaultPassGroup, PyMTL3 `sim_cpp` (standalone C++17), AND
PyMTL3 `VerilogTranslationPass` + Verilator with zero behavioral FFI.

Supported operations:
  - Single-cycle: FADD, FSUB, FMUL, FMADD, FMSUB, FNMSUB, FNMADD,
                  FSGNJ/N/X, FMIN, FMAX, FEQ, FLT, FLE, FCLASS,
                  FMV.X.W/D, FMV.W/D.X, FCVT.{W,WU,L,LU}.{S,D},
                  FCVT.{S,D}.{W,WU,L,LU}, FCVT.S.D, FCVT.D.S
  - Multi-cycle (iterative restoring bit-by-bit): FDIV.{S,D}, FSQRT.{S,D}

Single-precision values follow RISC-V NaN-boxing in 64-bit FP registers.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from pymtl3 import *

from .RV64GCDefs import (
    CANONICAL_QNAN_F32,
    CANONICAL_QNAN_F64,
    FPU_ADD,
    FPU_CVT_D_S,
    FPU_CVT_F_L,
    FPU_CVT_F_LU,
    FPU_CVT_F_W,
    FPU_CVT_F_WU,
    FPU_CVT_L_F,
    FPU_CVT_LU_F,
    FPU_CVT_S_D,
    FPU_CVT_W_F,
    FPU_CVT_WU_F,
    FPU_DIV,
    FPU_FCLASS,
    FPU_FEQ,
    FPU_FLE,
    FPU_FLT,
    FPU_FMADD,
    FPU_FMSUB,
    FPU_FNMADD,
    FPU_FNMSUB,
    FPU_MAX,
    FPU_MIN,
    FPU_MUL,
    FPU_MV_F_X,
    FPU_MV_X_F,
    FPU_SGNJ,
    FPU_SGNJN,
    FPU_SGNJX,
    FPU_SQRT,
    FPU_SUB,
    NAN_BOX_PREFIX,
)


class FpuRTL(Component):
  """Pure-RTL RV64FD IEEE-754 Floating-Point Unit (RNE/RTZ/RDN/RUP/RMM)."""

  def construct(s):
    s.req_val   = InPort(Bits1)
    s.op        = InPort(Bits5)
    s.is_double = InPort(Bits1)   # 0 = binary32 (F), 1 = binary64 (D)
    s.rm        = InPort(Bits3)   # 0=RNE, 1=RTZ, 2=RDN, 3=RUP, 4=RMM
    s.a         = InPort(Bits64)  # rs1 (FP or int for CVT/MV)
    s.b         = InPort(Bits64)  # rs2
    s.c         = InPort(Bits64)  # rs3 (for FMA)

    s.resp_val  = OutPort(Bits1)
    s.out       = OutPort(Bits64)

    # ------------------------------------------------------------------
    # Multi-cycle iterative state for FDIV / FSQRT
    # ------------------------------------------------------------------
    s.busy       = Wire(Bits1)
    s.is_sqrt_r  = Wire(Bits1)
    s.is_dbl_r   = Wire(Bits1)
    s.res_rm_r   = Wire(Bits3)
    s.iter_cnt   = Wire(Bits7)
    s.res_sign_r = Wire(Bits1)
    s.res_exp_r  = Wire(Bits16)   # signed unbiased exponent in two's complement
    s.div_rem    = Wire(Bits64)
    s.div_den    = Wire(Bits64)
    s.div_quo    = Wire(Bits64)
    s.sqrt_rem   = Wire(Bits64)
    s.sqrt_root  = Wire(Bits64)
    s.sqrt_rad   = Wire(Bits64)
    s.iter_done  = Wire(Bits1)

    # Combinational results and shared packer inputs
    s.comb_direct_res = Wire(Bits64)
    s.comb_use_pack   = Wire(Bits1)
    s.comb_pack_dbl   = Wire(Bits1)
    s.comb_pack_sign  = Wire(Bits1)
    s.comb_pack_exp   = Wire(Bits16)
    s.comb_pack_sig   = Wire(Bits64)
    s.packed_res      = Wire(Bits64)

    s.start_div  = Wire(Bits1)
    s.start_sqrt = Wire(Bits1)
    s.init_sign  = Wire(Bits1)
    s.init_exp   = Wire(Bits16)
    s.init_num   = Wire(Bits64)
    s.init_den   = Wire(Bits64)

    # ------------------------------------------------------------------
    # Combinational single-cycle ops + iterative op launch
    # ------------------------------------------------------------------
    @update
    def up_fpu_comb():
      op = s.op
      dbl = s.is_double
      rm = s.rm
      a = s.a
      b = s.b
      c = s.c

      s.comb_direct_res @= b64(0)
      s.comb_use_pack   @= b1(0)
      s.comb_pack_dbl   @= dbl
      s.comb_pack_sign  @= b1(0)
      s.comb_pack_exp   @= b16(0)
      s.comb_pack_sig   @= b64(0)
      s.start_div  @= b1(0)
      s.start_sqrt @= b1(0)
      s.init_sign  @= b1(0)
      s.init_exp   @= b16(0)
      s.init_num   @= b64(0)
      s.init_den   @= b64(0)

      # Unpack a (RISC-V NaN-boxing: unboxed binary32 -> canonical qNaN, sign=0)
      a_box_ok = (dbl == b1(1)) | (a[32:64] == b32(0xFFFFFFFF))
      a_sign = a[63:64] if dbl == b1(1) else (a[31:32] if a_box_ok else b1(0))
      a_raw_exp = concat(b5(0), a[52:63]) if dbl == b1(1) else concat(b8(0), a[23:31])
      a_raw_frac = concat(b12(0), a[0:52]) if dbl == b1(1) else (concat(b41(0), a[0:23]) << b64(29))
      a_max_exp = b16(2047) if dbl == b1(1) else b16(255)
      a_bias = b16(1023) if dbl == b1(1) else b16(127)

      a_is_nan  = (~a_box_ok) | ((a_raw_exp == a_max_exp) & (a_raw_frac != b64(0)))
      a_is_inf  = a_box_ok & (a_raw_exp == a_max_exp) & (a_raw_frac == b64(0))
      a_is_zero = a_box_ok & (a_raw_exp == b16(0)) & (a_raw_frac == b64(0))
      a_is_sub  = a_box_ok & (a_raw_exp == b16(0)) & (a_raw_frac != b64(0))

      # Unpack b
      b_box_ok = (dbl == b1(1)) | (b[32:64] == b32(0xFFFFFFFF))
      b_sign = b[63:64] if dbl == b1(1) else (b[31:32] if b_box_ok else b1(0))
      b_raw_exp = concat(b5(0), b[52:63]) if dbl == b1(1) else concat(b8(0), b[23:31])
      b_raw_frac = concat(b12(0), b[0:52]) if dbl == b1(1) else (concat(b41(0), b[0:23]) << b64(29))

      b_is_nan  = (~b_box_ok) | ((b_raw_exp == a_max_exp) & (b_raw_frac != b64(0)))
      b_is_inf  = b_box_ok & (b_raw_exp == a_max_exp) & (b_raw_frac == b64(0))
      b_is_zero = b_box_ok & (b_raw_exp == b16(0)) & (b_raw_frac == b64(0))
      b_is_sub  = b_box_ok & (b_raw_exp == b16(0)) & (b_raw_frac != b64(0))

      # Unpack c (for FMA)
      c_box_ok = (dbl == b1(1)) | (c[32:64] == b32(0xFFFFFFFF))
      c_sign = c[63:64] if dbl == b1(1) else (c[31:32] if c_box_ok else b1(0))
      c_raw_exp = concat(b5(0), c[52:63]) if dbl == b1(1) else concat(b8(0), c[23:31])
      c_raw_frac = concat(b12(0), c[0:52]) if dbl == b1(1) else (concat(b41(0), c[0:23]) << b64(29))

      c_is_nan  = (~c_box_ok) | ((c_raw_exp == a_max_exp) & (c_raw_frac != b64(0)))
      c_is_inf  = c_box_ok & (c_raw_exp == a_max_exp) & (c_raw_frac == b64(0))
      c_is_zero = c_box_ok & (c_raw_exp == b16(0)) & (c_raw_frac == b64(0))
      c_is_sub  = c_box_ok & (c_raw_exp == b16(0)) & (c_raw_frac != b64(0))

      qnan = b64(CANONICAL_QNAN_F64) if dbl == b1(1) else b64(CANONICAL_QNAN_F32)

      # Normalize significands (53-bit: implicit 1 at bit 52) & signed unbiased exponents
      a_sig = a_raw_frac if a_is_sub else (a_raw_frac | b64(1 << 52))
      a_exp = (b16(1) - a_bias) if a_is_sub else (a_raw_exp - a_bias)
      if a_is_sub:
        for _ in range(52):
          if (a_sig & b64(1 << 52)) == b64(0):
            a_sig = a_sig << b64(1)
            a_exp = a_exp - b16(1)

      b_sig = b_raw_frac if b_is_sub else (b_raw_frac | b64(1 << 52))
      b_exp = (b16(1) - a_bias) if b_is_sub else (b_raw_exp - a_bias)
      if b_is_sub:
        for _ in range(52):
          if (b_sig & b64(1 << 52)) == b64(0):
            b_sig = b_sig << b64(1)
            b_exp = b_exp - b16(1)

      c_sig = c_raw_frac if c_is_sub else (c_raw_frac | b64(1 << 52))
      c_exp = (b16(1) - a_bias) if c_is_sub else (c_raw_exp - a_bias)
      if c_is_sub:
        for _ in range(52):
          if (c_sig & b64(1 << 52)) == b64(0):
            c_sig = c_sig << b64(1)
            c_exp = c_exp - b16(1)

      # Helper flags for packing a normalized result (sign, exp_s16, sig56 with
      # bit 55 = implicit 1 and bits [2:0] = G, R, S).
      do_pack = b1(0)
      pack_dbl = dbl
      p_sign = b1(0)
      p_exp  = b16(0)
      p_sig  = b64(0)

      # ================================================================
      # 1. Bitwise move / sign-injection / compare / min-max / classify
      # ================================================================
      if op == b5(FPU_MV_X_F):
        if dbl == b1(1):
          s.comb_direct_res @= a
        else:
          s.comb_direct_res @= sext(a[0:32], 64)

      elif op == b5(FPU_MV_F_X):
        if dbl == b1(1):
          s.comb_direct_res @= a
        else:
          s.comb_direct_res @= b64(NAN_BOX_PREFIX) | zext(trunc(a, 32), 64)

      elif (op == b5(FPU_SGNJ)) | (op == b5(FPU_SGNJN)) | (op == b5(FPU_SGNJX)):
        if op == b5(FPU_SGNJ):
          ns = b_sign
        elif op == b5(FPU_SGNJN):
          ns = ~b_sign
        else:
          ns = a_sign ^ b_sign
        if dbl == b1(1):
          s.comb_direct_res @= (a & b64(0x7FFFFFFFFFFFFFFF)) | (zext(ns, 64) << b64(63))
        else:
          av = a if a_box_ok else b64(CANONICAL_QNAN_F32)
          s.comb_direct_res @= b64(NAN_BOX_PREFIX) | (av & b64(0x7FFFFFFF)) | (zext(ns, 64) << b64(31))

      elif (op == b5(FPU_FEQ)) | (op == b5(FPU_FLT)) | (op == b5(FPU_FLE)) | (op == b5(FPU_MIN)) | (op == b5(FPU_MAX)):
        # Magnitude comparison on raw bits (exact for IEEE-754 non-NaN)
        amag = (a & b64(0x7FFFFFFFFFFFFFFF)) if dbl == b1(1) else (a & b64(0x7FFFFFFF))
        bmag = (b & b64(0x7FFFFFFFFFFFFFFF)) if dbl == b1(1) else (b & b64(0x7FFFFFFF))
        both_zero = a_is_zero & b_is_zero
        if both_zero:
          a_eq_b = b1(1)
          a_lt_b = b1(0)
        elif a_sign != b_sign:
          a_eq_b = b1(0)
          a_lt_b = b1(1) if a_sign == b1(1) else b1(0)
        else:
          a_eq_b = b1(1) if amag == bmag else b1(0)
          if a_sign == b1(0):
            a_lt_b = b1(1) if amag < bmag else b1(0)
          else:
            a_lt_b = b1(1) if amag > bmag else b1(0)

        if op == b5(FPU_FEQ):
          s.comb_direct_res @= b64(0) if (a_is_nan | b_is_nan) else zext(a_eq_b, 64)
        elif op == b5(FPU_FLT):
          s.comb_direct_res @= b64(0) if (a_is_nan | b_is_nan) else zext(a_lt_b, 64)
        elif op == b5(FPU_FLE):
          s.comb_direct_res @= b64(0) if (a_is_nan | b_is_nan) else zext(a_lt_b | a_eq_b, 64)
        elif op == b5(FPU_MIN):
          if a_is_nan & b_is_nan:
            s.comb_direct_res @= qnan
          elif a_is_nan:
            s.comb_direct_res @= b
          elif b_is_nan:
            s.comb_direct_res @= a
          elif both_zero:
            s.comb_direct_res @= a if a_sign == b1(1) else b
          else:
            s.comb_direct_res @= a if a_lt_b == b1(1) else b
        else:  # FPU_MAX
          if a_is_nan & b_is_nan:
            s.comb_direct_res @= qnan
          elif a_is_nan:
            s.comb_direct_res @= b
          elif b_is_nan:
            s.comb_direct_res @= a
          elif both_zero:
            s.comb_direct_res @= a if a_sign == b1(0) else b
          else:
            s.comb_direct_res @= b if a_lt_b == b1(1) else a

      elif op == b5(FPU_FCLASS):
        if a_is_nan:
          is_qnan = (~a_box_ok) | ((a_raw_frac & b64(1 << 51)) != b64(0))
          s.comb_direct_res @= b64(1 << 9) if is_qnan else b64(1 << 8)
        elif a_is_inf:
          s.comb_direct_res @= b64(1 << 0) if a_sign == b1(1) else b64(1 << 7)
        elif a_is_zero:
          s.comb_direct_res @= b64(1 << 3) if a_sign == b1(1) else b64(1 << 4)
        elif a_is_sub:
          s.comb_direct_res @= b64(1 << 2) if a_sign == b1(1) else b64(1 << 5)
        else:
          s.comb_direct_res @= b64(1 << 1) if a_sign == b1(1) else b64(1 << 6)

      # ================================================================
      # 2. Conversions: FCVT.S.D, FCVT.D.S, INT <-> FP
      # ================================================================
      elif op == b5(FPU_CVT_S_D):
        # Input a is double (always unpack as double)
        d_sign = a[63:64]
        d_rexp = concat(b5(0), a[52:63])
        d_rfrac = concat(b12(0), a[0:52])
        d_nan  = (d_rexp == b16(2047)) & (d_rfrac != b64(0))
        d_inf  = (d_rexp == b16(2047)) & (d_rfrac == b64(0))
        d_zero = (d_rexp == b16(0)) & (d_rfrac == b64(0))
        if d_nan:
          s.comb_direct_res @= b64(CANONICAL_QNAN_F32)
        elif d_inf:
          s.comb_direct_res @= b64(NAN_BOX_PREFIX) | (zext(d_sign, 64) << b64(31)) | b64(0x7F800000)
        elif d_zero:
          s.comb_direct_res @= b64(NAN_BOX_PREFIX) | (zext(d_sign, 64) << b64(31))
        else:
          do_pack = b1(1)
          pack_dbl = b1(0)
          p_sign = d_sign
          p_exp = (d_rexp - b16(1023)) if d_rexp != b16(0) else b16(0xFC02)
          p_sig = (d_rfrac | b64(1 << 52)) << b64(3)

      elif op == b5(FPU_CVT_D_S):
        # Input a is NaN-boxed float
        f_ok = a[32:64] == b32(0xFFFFFFFF)
        f_sign = a[31:32]
        f_rexp = concat(b8(0), a[23:31])
        f_rfrac = concat(b41(0), a[0:23])
        f_nan  = (~f_ok) | ((f_rexp == b16(255)) & (f_rfrac != b64(0)))
        f_inf  = f_ok & (f_rexp == b16(255)) & (f_rfrac == b64(0))
        f_zero = f_ok & (f_rexp == b16(0)) & (f_rfrac == b64(0))
        f_sub  = f_ok & (f_rexp == b16(0)) & (f_rfrac != b64(0))
        if f_nan:
          s.comb_direct_res @= b64(CANONICAL_QNAN_F64)
        elif f_inf:
          s.comb_direct_res @= (zext(f_sign, 64) << b64(63)) | b64(0x7FF0000000000000)
        elif f_zero:
          s.comb_direct_res @= zext(f_sign, 64) << b64(63)
        else:
          fs = f_rfrac << b64(29)
          fe = b16(0xFF82) if f_sub else (f_rexp - b16(127))
          if f_sub:
            for _ in range(23):
              if (fs & b64(1 << 52)) == b64(0):
                fs = fs << b64(1)
                fe = fe - b16(1)
          else:
            fs = fs | b64(1 << 52)
          do_pack = b1(1)
          pack_dbl = b1(1)
          p_sign = f_sign
          p_exp = fe
          p_sig = fs << b64(3)

      elif (op == b5(FPU_CVT_F_W)) | (op == b5(FPU_CVT_F_WU)) | (op == b5(FPU_CVT_F_L)) | (op == b5(FPU_CVT_F_LU)):
        is_signed_int = (op == b5(FPU_CVT_F_W)) | (op == b5(FPU_CVT_F_L))
        is_word_int = (op == b5(FPU_CVT_F_W)) | (op == b5(FPU_CVT_F_WU))
        if is_word_int:
          iv = sext(a[0:32], 64) if is_signed_int else zext(trunc(a, 32), 64)
        else:
          iv = a
        if iv == b64(0):
          s.comb_direct_res @= b64(0) if dbl == b1(1) else b64(NAN_BOX_PREFIX)
        else:
          is_neg = is_signed_int & (iv[63:64] == b1(1))
          mag = (~iv + b64(1)) if is_neg else iv
          # Normalize MSB of 64-bit mag to bit 63
          lz = b16(0)
          for _ in range(64):
            if mag[63:64] == b1(0):
              mag = mag << b64(1)
              lz = lz + b16(1)
          # Value = mag * 2^(0 - lz) with MSB at bit 63 => unbiased exp = 63 - lz
          # Shift down by 8 so MSB sits at bit 55, OR sticky bit into bit 0
          sticky = b64(1) if (mag & b64(0xFF)) != b64(0) else b64(0)
          do_pack = b1(1)
          pack_dbl = dbl
          p_sign = b1(1) if is_neg else b1(0)
          p_exp = b16(63) - lz
          p_sig = (mag >> b64(8)) | sticky

      elif (op == b5(FPU_CVT_W_F)) | (op == b5(FPU_CVT_WU_F)) | (op == b5(FPU_CVT_L_F)) | (op == b5(FPU_CVT_LU_F)):
        is_signed_out = (op == b5(FPU_CVT_W_F)) | (op == b5(FPU_CVT_L_F))
        is_word_out = (op == b5(FPU_CVT_W_F)) | (op == b5(FPU_CVT_WU_F))
        if is_word_out:
          max_pos = b64(0x7FFFFFFF) if is_signed_out else b64(0xFFFFFFFF)
          min_neg = b64(0xFFFFFFFF80000000) if is_signed_out else b64(0)
        else:
          max_pos = b64(0x7FFFFFFFFFFFFFFF) if is_signed_out else b64(0xFFFFFFFFFFFFFFFF)
          min_neg = b64(0x8000000000000000) if is_signed_out else b64(0)

        if a_is_nan:
          s.comb_direct_res @= sext(max_pos[0:32], 64) if is_word_out else max_pos
        elif a_is_inf:
          if a_sign == b1(1):
            s.comb_direct_res @= min_neg
          else:
            s.comb_direct_res @= sext(max_pos[0:32], 64) if is_word_out else max_pos
        elif a_is_zero:
          s.comb_direct_res @= b64(0)
        else:
          # Signed exponent check: compute integer magnitude + GRS for all 5 rounding modes
          if (a_exp[15:16] == b1(0)) & (zext(a_exp, 64) >= b64(64)):
            if a_sign == b1(1):
              s.comb_direct_res @= min_neg
            else:
              s.comb_direct_res @= sext(max_pos[0:32], 64) if is_word_out else max_pos
          else:
            # Shift a_sig (53 bits, bit 52 = 2^a_exp) to align 2^0 at bit 3 (leaving GRS at [2:0])
            # Desired left shift = a_exp - 49 (or right shift = 49 - a_exp)
            if (a_exp[15:16] == b1(0)) & (zext(a_exp, 64) >= b64(52)):
              int_mag = a_sig << (zext(a_exp, 64) - b64(52))
              grs_c = b64(0)
            else:
              rsh = zext(b16(52) - a_exp, 64)
              if rsh >= b64(56):
                int_mag = b64(0)
                grs_c = b64(1)  # non-zero tiny fraction -> sticky only
              elif rsh == b64(0):
                int_mag = a_sig
                grs_c = b64(0)
              else:
                int_mag = a_sig >> rsh
                # Extract G (bit rsh-1), R (bit rsh-2), S (bits rsh-3..0)
                g_b = (a_sig >> (rsh - b64(1))) & b64(1)
                if rsh == b64(1):
                  r_b = b64(0)
                  s_b = b64(0)
                elif rsh == b64(2):
                  r_b = a_sig & b64(1)
                  s_b = b64(0)
                else:
                  r_b = (a_sig >> (rsh - b64(2))) & b64(1)
                  s_b = b64(1) if (a_sig & ((b64(1) << (rsh - b64(2))) - b64(1))) != b64(0) else b64(0)
                grs_c = (g_b << b64(2)) | (r_b << b64(1)) | s_b

            lsb_c = int_mag & b64(1)
            if rm == b3(0):      # RNE
              inc_c = b64(1) if (grs_c > b64(4)) | ((grs_c == b64(4)) & (lsb_c == b64(1))) else b64(0)
            elif rm == b3(1):    # RTZ
              inc_c = b64(0)
            elif rm == b3(2):    # RDN
              inc_c = b64(1) if (a_sign == b1(1)) & (grs_c != b64(0)) else b64(0)
            elif rm == b3(3):    # RUP
              inc_c = b64(1) if (a_sign == b1(0)) & (grs_c != b64(0)) else b64(0)
            else:                # RMM
              inc_c = b64(1) if grs_c >= b64(4) else b64(0)

            ovf_inc = (int_mag == b64(0xFFFFFFFFFFFFFFFF)) & (inc_c == b64(1))
            mag64 = int_mag + inc_c

            if a_sign == b1(1):
              if (~ovf_inc) & (mag64 == b64(0)):
                s.comb_direct_res @= b64(0)
              elif ~is_signed_out:
                s.comb_direct_res @= b64(0)
              elif ovf_inc | (is_word_out & (mag64 >= b64(0x80000000))) | ((~is_word_out) & (mag64 >= b64(0x8000000000000000))):
                s.comb_direct_res @= min_neg
              else:
                s.comb_direct_res @= (~mag64 + b64(1))
            else:
              if ovf_inc | (mag64 > max_pos):
                s.comb_direct_res @= sext(max_pos[0:32], 64) if is_word_out else max_pos
              elif is_word_out:
                s.comb_direct_res @= sext(mag64[0:32], 64)
              else:
                s.comb_direct_res @= mag64

      # ================================================================
      # 3. FADD / FSUB
      # ================================================================
      elif (op == b5(FPU_ADD)) | (op == b5(FPU_SUB)):
        eff_bs = (b_sign ^ b1(1)) if op == b5(FPU_SUB) else b_sign
        if a_is_nan | b_is_nan:
          s.comb_direct_res @= qnan
        elif a_is_inf & b_is_inf:
          if a_sign != eff_bs:
            s.comb_direct_res @= qnan
          else:
            s.comb_direct_res @= ((zext(a_sign, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(a_sign, 64) << b64(31)) | b64(0x7F800000))
        elif a_is_inf:
          s.comb_direct_res @= ((zext(a_sign, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(a_sign, 64) << b64(31)) | b64(0x7F800000))
        elif b_is_inf:
          s.comb_direct_res @= ((zext(eff_bs, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(eff_bs, 64) << b64(31)) | b64(0x7F800000))
        elif a_is_zero & b_is_zero:
          zs = a_sign & eff_bs
          s.comb_direct_res @= (zext(zs, 64) << b64(63)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(zs, 64) << b64(31)))
        elif a_is_zero:
          do_pack = b1(1); p_sign = eff_bs; p_exp = b_exp; p_sig = b_sig << b64(3)
        elif b_is_zero:
          do_pack = b1(1); p_sign = a_sign; p_exp = a_exp; p_sig = a_sig << b64(3)
        else:
          # Align larger vs smaller operand in 56-bit (bit 55 = implicit 1, [2:0] = GRS)
          sa = a_sig << b64(3)
          sb = b_sig << b64(3)
          diff_ab = a_exp - b_exp
          a_ge_b = (diff_ab[15:16] == b1(0)) & ((diff_ab != b16(0)) | (sa >= sb))
          if a_ge_b:
            lg_s = a_sign; lg_e = a_exp; lg_m = sa
            sm_s = eff_bs; sm_m = sb
            sh = zext(a_exp - b_exp, 64)
          else:
            lg_s = eff_bs; lg_e = b_exp; lg_m = sb
            sm_s = a_sign; sm_m = sa
            sh = zext(b_exp - a_exp, 64)

          if sh >= b64(60):
            sm_aligned = b64(1) if sm_m != b64(0) else b64(0)
          elif sh == b64(0):
            sm_aligned = sm_m
          else:
            lost = sm_m & ((b64(1) << sh) - b64(1))
            sm_aligned = (sm_m >> sh) | (b64(1) if lost != b64(0) else b64(0))

          if lg_s == sm_s:
            sum_m = lg_m + sm_aligned
            if (sum_m & b64(1 << 56)) != b64(0):
              st_bit = sum_m & b64(1)
              p_sig = (sum_m >> b64(1)) | st_bit
              p_exp = lg_e + b16(1)
            else:
              p_sig = sum_m
              p_exp = lg_e
            p_sign = lg_s
            do_pack = b1(1)
          else:
            diff_m = lg_m - sm_aligned
            if diff_m == b64(0):
              s.comb_direct_res @= b64(0) if dbl == b1(1) else b64(NAN_BOX_PREFIX)
            else:
              ne = lg_e
              for _ in range(56):
                if (diff_m & b64(1 << 55)) == b64(0):
                  diff_m = diff_m << b64(1)
                  ne = ne - b16(1)
              p_sign = lg_s
              p_exp = ne
              p_sig = diff_m
              do_pack = b1(1)

      # ================================================================
      # 4. FMUL and Fused Multiply-Add (FMADD / FMSUB / FNMSUB / FNMADD)
      # ================================================================
      elif (op == b5(FPU_MUL)) | (op == b5(FPU_FMADD)) | (op == b5(FPU_FMSUB)) | (op == b5(FPU_FNMSUB)) | (op == b5(FPU_FNMADD)):
        is_fma = op != b5(FPU_MUL)
        neg_prod = (op == b5(FPU_FNMSUB)) | (op == b5(FPU_FNMADD))
        neg_c    = (op == b5(FPU_FMSUB))  | (op == b5(FPU_FNMADD))
        prod_sign = a_sign ^ b_sign ^ (b1(1) if neg_prod else b1(0))
        eff_cs    = c_sign ^ (b1(1) if neg_c else b1(0))

        ab_nan = a_is_nan | b_is_nan | (a_is_inf & b_is_zero) | (a_is_zero & b_is_inf)
        ab_inf = (~ab_nan) & (a_is_inf | b_is_inf)
        ab_zero = (~ab_nan) & (a_is_zero | b_is_zero)

        if ab_nan | (is_fma & c_is_nan):
          s.comb_direct_res @= qnan
        elif ab_inf:
          if is_fma & c_is_inf & (prod_sign != eff_cs):
            s.comb_direct_res @= qnan
          else:
            s.comb_direct_res @= ((zext(prod_sign, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(prod_sign, 64) << b64(31)) | b64(0x7F800000))
        elif is_fma & c_is_inf:
          s.comb_direct_res @= ((zext(eff_cs, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(eff_cs, 64) << b64(31)) | b64(0x7F800000))
        elif ab_zero:
          if is_fma & (~c_is_zero):
            do_pack = b1(1); p_sign = eff_cs; p_exp = c_exp; p_sig = c_sig << b64(3)
          else:
            zs = (prod_sign & eff_cs) if is_fma else prod_sign
            s.comb_direct_res @= (zext(zs, 64) << b64(63)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(zs, 64) << b64(31)))
        else:
          # Exact 53x53 -> 106-bit product via 32x32 partial products
          alo = a_sig & b64(0xFFFFFFFF)
          ahi = a_sig >> b64(32)
          blo = b_sig & b64(0xFFFFFFFF)
          bhi = b_sig >> b64(32)

          pp0 = alo * blo
          pp1 = alo * bhi
          pp2 = ahi * blo
          pp3 = ahi * bhi

          mid = (pp0 >> b64(32)) + (pp1 & b64(0xFFFFFFFF)) + (pp2 & b64(0xFFFFFFFF))
          plo = (pp0 & b64(0xFFFFFFFF)) | ((mid & b64(0xFFFFFFFF)) << b64(32))
          phi = pp3 + (pp1 >> b64(32)) + (pp2 >> b64(32)) + (mid >> b64(32))

          # Product lies in [2^104, 2^106), so bit 105 = phi[41], bit 104 = phi[40].
          if (~is_fma) | c_is_zero:
            # FMUL (or FMA with c == 0): pack directly from exact 106-bit product
            if (phi & b64(1 << 41)) != b64(0):
              st_p = b64(1) if (plo & b64((1 << 50) - 1)) != b64(0) else b64(0)
              pm = (phi << b64(14)) | (plo >> b64(50)) | st_p
              pe = a_exp + b_exp + b16(1)
            else:
              st_p = b64(1) if (plo & b64((1 << 49) - 1)) != b64(0) else b64(0)
              pm = (phi << b64(15)) | (plo >> b64(49)) | st_p
              pe = a_exp + b_exp
            do_pack = b1(1); p_sign = prod_sign; p_exp = pe; p_sig = pm
          else:
            # True single-rounded IEEE-754 FMA: keep full 106-bit product (p_hi, p_lo)
            # aligned with c (c_hi, c_lo) with MSB at bit 106 (hi[42]) and lo[0]=0.
            # Having lo[0]=0 guarantees sticky=0 for shift<=1, so catastrophic
            # cancellation across all 106 product bits is exact!
            if (phi & b64(1 << 41)) != b64(0):
              p_hi = (phi << b64(1)) | (plo >> b64(63))
              p_lo = plo << b64(1)
              pe = a_exp + b_exp + b16(1)
            else:
              p_hi = (phi << b64(2)) | (plo >> b64(62))
              p_lo = plo << b64(2)
              pe = a_exp + b_exp

            c_hi = c_sig >> b64(10)
            c_lo = c_sig << b64(54)

            diff_pc = pe - c_exp
            p_ge_c = (diff_pc[15:16] == b1(0)) & (
                (diff_pc != b16(0)) | (p_hi > c_hi) | ((p_hi == c_hi) & (p_lo >= c_lo))
            )
            if p_ge_c:
              lg_s = prod_sign; lg_e = pe; lg_hi = p_hi; lg_lo = p_lo
              sm_s = eff_cs; sm_hi = c_hi; sm_lo = c_lo
              sh = zext(pe - c_exp, 64)
            else:
              lg_s = eff_cs; lg_e = c_exp; lg_hi = c_hi; lg_lo = c_lo
              sm_s = prod_sign; sm_hi = p_hi; sm_lo = p_lo
              sh = zext(c_exp - pe, 64)

            if sh >= b64(108):
              sm_al_hi = b64(0)
              sm_al_lo = b64(0)
              sm_st = b64(1) if (sm_hi != b64(0)) | (sm_lo != b64(0)) else b64(0)
            elif sh == b64(0):
              sm_al_hi = sm_hi
              sm_al_lo = sm_lo
              sm_st = b64(0)
            elif sh < b64(64):
              lost = sm_lo & ((b64(1) << sh) - b64(1))
              sm_st = b64(1) if lost != b64(0) else b64(0)
              sm_al_lo = (sm_lo >> sh) | (sm_hi << (b64(64) - sh))
              sm_al_hi = sm_hi >> sh
            else:
              sh2 = sh - b64(64)
              lost_hi = b64(0) if sh2 == b64(0) else (sm_hi & ((b64(1) << sh2) - b64(1)))
              sm_st = b64(1) if (sm_lo != b64(0)) | (lost_hi != b64(0)) else b64(0)
              sm_al_lo = sm_hi >> sh2
              sm_al_hi = b64(0)

            if lg_s == sm_s:
              res_lo = lg_lo + sm_al_lo
              cry = b64(1) if res_lo < lg_lo else b64(0)
              res_hi = lg_hi + sm_al_hi + cry
              res_st = sm_st
              ne = lg_e
              if (res_hi & b64(1 << 43)) != b64(0):
                res_st = res_st | (res_lo & b64(1))
                res_lo = (res_lo >> b64(1)) | (res_hi << b64(63))
                res_hi = res_hi >> b64(1)
                ne = ne + b16(1)
              st_f = b64(1) if ((res_lo & b64((1 << 51) - 1)) != b64(0)) | (res_st != b64(0)) else b64(0)
              p_sig = (res_hi << b64(13)) | (res_lo >> b64(51)) | st_f
              p_exp = ne
              p_sign = lg_s
              do_pack = b1(1)
            else:
              sub_lo = sm_al_lo + sm_st
              brw1 = b64(1) if (sm_st != b64(0)) & (sub_lo == b64(0)) else b64(0)
              brw2 = b64(1) if lg_lo < sub_lo else b64(0)
              res_lo = lg_lo - sub_lo
              res_hi = lg_hi - sm_al_hi - brw1 - brw2
              res_st = sm_st
              if (res_hi == b64(0)) & (res_lo == b64(0)) & (res_st == b64(0)):
                zs_c = b1(1) if rm == b3(2) else b1(0)  # IEEE-754: exact 0 is -0 only in RDN
                s.comb_direct_res @= (zext(zs_c, 64) << b64(63)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(zs_c, 64) << b64(31)))
              else:
                ne = lg_e
                if res_hi == b64(0):
                  res_hi = res_lo
                  res_lo = b64(0)
                  ne = ne - b16(64)
                for _ in range(64):
                  if (res_hi & b64(1 << 42)) == b64(0):
                    if (res_hi & b64(0xFFFFFC0000000000)) != b64(0):
                      # Shift right if res_hi landed above bit 42 after 64-bit fast shift
                      res_st = res_st | (res_lo & b64(1))
                      res_lo = (res_lo >> b64(1)) | (res_hi << b64(63))
                      res_hi = res_hi >> b64(1)
                      ne = ne + b16(1)
                    else:
                      res_hi = (res_hi << b64(1)) | (res_lo >> b64(63))
                      res_lo = res_lo << b64(1)
                      ne = ne - b16(1)
                st_f = b64(1) if ((res_lo & b64((1 << 51) - 1)) != b64(0)) | (res_st != b64(0)) else b64(0)
                p_sig = (res_hi << b64(13)) | (res_lo >> b64(51)) | st_f
                p_exp = ne
                p_sign = lg_s
                do_pack = b1(1)

      # ================================================================
      # 5. FDIV & FSQRT (special cases immediate, normal triggers FSM)
      # ================================================================
      elif op == b5(FPU_DIV):
        ds = a_sign ^ b_sign
        if a_is_nan | b_is_nan | (a_is_inf & b_is_inf) | (a_is_zero & b_is_zero):
          s.comb_direct_res @= qnan
        elif a_is_inf | b_is_zero:
          s.comb_direct_res @= ((zext(ds, 64) << b64(63)) | b64(0x7FF0000000000000)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(ds, 64) << b64(31)) | b64(0x7F800000))
        elif a_is_zero | b_is_inf:
          s.comb_direct_res @= (zext(ds, 64) << b64(63)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(ds, 64) << b64(31)))
        else:
          s.start_div @= s.req_val & (~s.busy)
          s.init_sign @= ds
          if a_sig < b_sig:
            s.init_exp @= a_exp - b_exp - b16(1)
            s.init_num @= a_sig << b64(1)
          else:
            s.init_exp @= a_exp - b_exp
            s.init_num @= a_sig
          s.init_den @= b_sig

      elif op == b5(FPU_SQRT):
        if a_is_nan:
          s.comb_direct_res @= qnan
        elif a_is_zero:
          s.comb_direct_res @= (zext(a_sign, 64) << b64(63)) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | (zext(a_sign, 64) << b64(31)))
        elif a_sign == b1(1):
          s.comb_direct_res @= qnan
        elif a_is_inf:
          s.comb_direct_res @= b64(0x7FF0000000000000) if dbl == b1(1) else (b64(NAN_BOX_PREFIX) | b64(0x7F800000))
        else:
          s.start_sqrt @= s.req_val & (~s.busy)
          s.init_sign @= b1(0)
          # Make unbiased exponent even before halving:
          # if a_exp is odd, multiply significand by 2 and decrement exp by 1.
          if a_exp[0:1] == b1(1):
            even_exp = a_exp - b16(1)
            rad = a_sig << b64(3)   # value in [2, 4), bit 55 = 2^1
          else:
            even_exp = a_exp
            rad = a_sig << b64(2)   # value in [1, 2), bit 54 = 2^0
          # Arithmetic right shift signed 16-bit even_exp by 1
          s.init_exp @= sext(even_exp[1:16], 16)
          s.init_num @= rad

      # Drive shared IEEE-754 packer wires
      s.comb_use_pack  @= do_pack
      s.comb_pack_dbl  @= pack_dbl
      s.comb_pack_sign @= p_sign
      s.comb_pack_exp  @= p_exp
      s.comb_pack_sig  @= p_sig

    # ------------------------------------------------------------------
    # Multi-cycle iterative restoring FDIV / FSQRT sequential engine
    # ------------------------------------------------------------------
    @update_ff
    def up_fpu_iter():
      if s.reset:
        s.busy       <<= b1(0)
        s.iter_done  <<= b1(0)
        s.iter_cnt   <<= b7(0)
        s.is_sqrt_r  <<= b1(0)
        s.is_dbl_r   <<= b1(1)
        s.res_rm_r   <<= b3(0)
        s.res_sign_r <<= b1(0)
        s.res_exp_r  <<= b16(0)
        s.div_rem    <<= b64(0)
        s.div_den    <<= b64(0)
        s.div_quo    <<= b64(0)
        s.sqrt_rem   <<= b64(0)
        s.sqrt_root  <<= b64(0)
        s.sqrt_rad   <<= b64(0)
      else:
        s.iter_done <<= b1(0)
        if (~s.busy) & s.start_div:
          s.busy       <<= b1(1)
          s.is_sqrt_r  <<= b1(0)
          s.is_dbl_r   <<= s.is_double
          s.res_rm_r   <<= s.rm
          s.res_sign_r <<= s.init_sign
          s.res_exp_r  <<= s.init_exp
          s.div_rem    <<= s.init_num
          s.div_den    <<= s.init_den
          s.div_quo    <<= b64(0)
          s.iter_cnt   <<= b7(56)
        elif (~s.busy) & s.start_sqrt:
          s.busy       <<= b1(1)
          s.is_sqrt_r  <<= b1(1)
          s.is_dbl_r   <<= s.is_double
          s.res_rm_r   <<= s.rm
          s.res_sign_r <<= b1(0)
          s.res_exp_r  <<= s.init_exp
          s.sqrt_rem   <<= b64(0)
          s.sqrt_root  <<= b64(0)
          s.sqrt_rad   <<= s.init_num
          s.iter_cnt   <<= b7(56)
        elif s.busy:
          if s.is_sqrt_r == b1(0):
            # Restoring binary division: 1 quotient bit per cycle (56 bits)
            if s.div_rem >= s.div_den:
              s.div_quo <<= (s.div_quo << b64(1)) | b64(1)
              s.div_rem <<= (s.div_rem - s.div_den) << b64(1)
            else:
              s.div_quo <<= s.div_quo << b64(1)
              s.div_rem <<= s.div_rem << b64(1)
          else:
            # Digit-by-digit binary square root (2 bits of radicand per cycle)
            next_rem = (s.sqrt_rem << b64(2)) | ((s.sqrt_rad >> b64(54)) & b64(3))
            trial = (s.sqrt_root << b64(2)) | b64(1)
            s.sqrt_rad <<= s.sqrt_rad << b64(2)
            if next_rem >= trial:
              s.sqrt_rem  <<= next_rem - trial
              s.sqrt_root <<= (s.sqrt_root << b64(1)) | b64(1)
            else:
              s.sqrt_rem  <<= next_rem
              s.sqrt_root <<= s.sqrt_root << b64(1)

          if s.iter_cnt == b7(1):
            s.busy      <<= b1(0)
            s.iter_done <<= b1(1)
            s.iter_cnt  <<= b7(0)
          else:
            s.iter_cnt  <<= s.iter_cnt - b7(1)

    # ------------------------------------------------------------------
    # Unified IEEE-754 Packer (shared by single-cycle & FDIV/FSQRT)
    # Supports all 5 RISC-V rounding modes + subnormals + NaN-boxing.
    # ------------------------------------------------------------------
    @update
    def up_fpu_pack():
      if s.iter_done == b1(1):
        raw_sig = s.sqrt_root if s.is_sqrt_r == b1(1) else s.div_quo
        rem_nz  = (s.sqrt_rem != b64(0)) if s.is_sqrt_r == b1(1) else (s.div_rem != b64(0))
        psig    = raw_sig | (b64(1) if rem_nz else b64(0))
        ps      = s.res_sign_r
        pe      = s.res_exp_r
        pdbl    = s.is_dbl_r
        prm     = s.res_rm_r
      else:
        psig    = s.comb_pack_sig
        ps      = s.comb_pack_sign
        pe      = s.comb_pack_exp
        pdbl    = s.comb_pack_dbl
        prm     = s.rm

      # Overflow returns max finite under RTZ, RDN (+), or RUP (-); else Inf
      ovf_max_fin = (prm == b3(1)) | ((prm == b3(2)) & (ps == b1(0))) | ((prm == b3(3)) & (ps == b1(1)))
      # Underflow tiny non-zero rounds to min subnormal (1) under RDN (-) or RUP (+)
      uf_min_sub = (psig != b64(0)) & (((prm == b3(2)) & (ps == b1(1))) | ((prm == b3(3)) & (ps == b1(0))))

      if pdbl == b1(1):
        biased = pe + b16(1023)
        inf64 = (zext(ps, 64) << b64(63)) | b64(0x7FF0000000000000)
        max64 = (zext(ps, 64) << b64(63)) | b64(0x7FEFFFFFFFFFFFFF)
        if (biased[15:16] == b1(0)) & (biased >= b16(2047)):
          s.packed_res @= max64 if ovf_max_fin else inf64
        elif (biased[15:16] == b1(1)) | (biased == b16(0)):
          sub_sh = zext(b16(1) - biased, 64)
          if sub_sh >= b64(57):
            s.packed_res @= (zext(ps, 64) << b64(63)) | (b64(1) if uf_min_sub else b64(0))
          else:
            lost = psig & ((b64(1) << sub_sh) - b64(1))
            ss = (psig >> sub_sh) | (b64(1) if lost != b64(0) else b64(0))
            grs = ss & b64(7)
            lsb = (ss >> b64(3)) & b64(1)
            if prm == b3(0):    rnd = b64(1) if (grs > b64(4)) | ((grs == b64(4)) & (lsb == b64(1))) else b64(0)
            elif prm == b3(1):  rnd = b64(0)
            elif prm == b3(2):  rnd = b64(1) if (ps == b1(1)) & (grs != b64(0)) else b64(0)
            elif prm == b3(3):  rnd = b64(1) if (ps == b1(0)) & (grs != b64(0)) else b64(0)
            else:               rnd = b64(1) if grs >= b64(4) else b64(0)
            frac = (ss >> b64(3)) + rnd
            if (frac & b64(1 << 52)) != b64(0):
              s.packed_res @= (zext(ps, 64) << b64(63)) | b64(1 << 52)
            else:
              s.packed_res @= (zext(ps, 64) << b64(63)) | (frac & b64(0x000FFFFFFFFFFFFF))
        else:
          grs = psig & b64(7)
          lsb = (psig >> b64(3)) & b64(1)
          if prm == b3(0):    rnd = b64(1) if (grs > b64(4)) | ((grs == b64(4)) & (lsb == b64(1))) else b64(0)
          elif prm == b3(1):  rnd = b64(0)
          elif prm == b3(2):  rnd = b64(1) if (ps == b1(1)) & (grs != b64(0)) else b64(0)
          elif prm == b3(3):  rnd = b64(1) if (ps == b1(0)) & (grs != b64(0)) else b64(0)
          else:               rnd = b64(1) if grs >= b64(4) else b64(0)
          m53 = (psig >> b64(3)) + rnd
          fexp = biased
          if (m53 & b64(1 << 53)) != b64(0):
            m53 = m53 >> b64(1)
            fexp = fexp + b16(1)
          if fexp >= b16(2047):
            s.packed_res @= max64 if ovf_max_fin else inf64
          else:
            s.packed_res @= (zext(ps, 64) << b64(63)) | (concat(b53(0), fexp[0:11]) << b64(52)) | (m53 & b64(0x000FFFFFFFFFFFFF))
      else:
        biased = pe + b16(127)
        inf32 = b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | b64(0x7F800000)
        max32 = b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | b64(0x7F7FFFFF)
        if (biased[15:16] == b1(0)) & (biased >= b16(255)):
          s.packed_res @= max32 if ovf_max_fin else inf32
        elif (biased[15:16] == b1(1)) | (biased == b16(0)):
          sub_sh = zext(b16(1) - biased, 64) + b64(29)
          if sub_sh >= b64(57):
            s.packed_res @= b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | (b64(1) if uf_min_sub else b64(0))
          else:
            lost = psig & ((b64(1) << sub_sh) - b64(1))
            ss = (psig >> sub_sh) | (b64(1) if lost != b64(0) else b64(0))
            grs = ss & b64(7)
            lsb = (ss >> b64(3)) & b64(1)
            if prm == b3(0):    rnd = b64(1) if (grs > b64(4)) | ((grs == b64(4)) & (lsb == b64(1))) else b64(0)
            elif prm == b3(1):  rnd = b64(0)
            elif prm == b3(2):  rnd = b64(1) if (ps == b1(1)) & (grs != b64(0)) else b64(0)
            elif prm == b3(3):  rnd = b64(1) if (ps == b1(0)) & (grs != b64(0)) else b64(0)
            else:               rnd = b64(1) if grs >= b64(4) else b64(0)
            frac = (ss >> b64(3)) + rnd
            if (frac & b64(1 << 23)) != b64(0):
              s.packed_res @= b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | b64(1 << 23)
            else:
              s.packed_res @= b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | (frac & b64(0x7FFFFF))
        else:
          st32 = b64(1) if (psig & b64(0x1FFFFFFF)) != b64(0) else b64(0)
          s27 = (psig >> b64(29)) | st32
          grs = s27 & b64(7)
          lsb = (s27 >> b64(3)) & b64(1)
          if prm == b3(0):    rnd = b64(1) if (grs > b64(4)) | ((grs == b64(4)) & (lsb == b64(1))) else b64(0)
          elif prm == b3(1):  rnd = b64(0)
          elif prm == b3(2):  rnd = b64(1) if (ps == b1(1)) & (grs != b64(0)) else b64(0)
          elif prm == b3(3):  rnd = b64(1) if (ps == b1(0)) & (grs != b64(0)) else b64(0)
          else:               rnd = b64(1) if grs >= b64(4) else b64(0)
          m24 = (s27 >> b64(3)) + rnd
          fexp = biased
          if (m24 & b64(1 << 24)) != b64(0):
            m24 = m24 >> b64(1)
            fexp = fexp + b16(1)
          if fexp >= b16(255):
            s.packed_res @= max32 if ovf_max_fin else inf32
          else:
            s.packed_res @= b64(NAN_BOX_PREFIX) | (zext(ps, 64) << b64(31)) | (concat(b56(0), fexp[0:8]) << b64(23)) | (m24 & b64(0x7FFFFF))

    @update
    def up_fpu_out():
      if s.iter_done:
        s.resp_val @= b1(1)
        s.out      @= s.packed_res
      elif s.req_val & (~s.busy) & (~s.start_div) & (~s.start_sqrt):
        s.resp_val @= b1(1)
        s.out      @= s.packed_res if s.comb_use_pack == b1(1) else s.comb_direct_res
      else:
        s.resp_val @= b1(0)
        s.out      @= b64(0)
