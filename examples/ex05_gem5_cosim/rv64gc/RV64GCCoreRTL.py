"""
========================================================================
RV64GCCoreRTL.py
========================================================================
Clean, readable, synthesizable PyMTL3 RTL RISC-V RV64GC processor core
(RV64IMAFDC + Zicsr + Zifencei) designed for single-core and multicore
cycle-level co-simulation with gem5 (including gem5 Ruby CHI coherence).

Top-level Interfaces (auto-discovered by `Gem5SimObjectPass`):
  - imem       : MemMasterIfcRTL(mk_mem_msg(8, 64, 64)) -> gem5 RequestPort (INST_FETCH)
  - dmem       : MemMasterIfcRTL(mk_mem_msg(8, 64, 64)) -> gem5 RequestPort (LD/ST/AMO/LR/SC)
  - mngr2proc  : RecvIfcRTL(Bits64)                     -> gem5 stimulus stream (CSR 0xFC0)
  - proc2mngr  : SendIfcRTL(Bits64)                     -> gem5 output stream   (CSR 0x7C0)
  - core_id    : InPort(Bits64)                         -> mhartid CSR (0xF14)
  - reset_pc   : InPort(Bits64)                         -> entry PC (default 0x1000 if 0)
  - commit_inst: OutPort(Bits1)                         -> retired instruction strobe
  - halted     : OutPort(Bits1)                         -> asserted on EBREAK / ECALL

Compiles cleanly with PyMTL3 `DefaultPassGroup`, standalone `sim_cpp`
(`Gem5SimObjectPass` backend="sim_cpp"), AND `VerilogTranslationPass` +
Verilator (`Gem5SimObjectPass` backend="verilator").

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from pymtl3 import *
from pymtl3.stdlib.ifcs import RecvIfcRTL, SendIfcRTL
from pymtl3.stdlib.mem import MemMasterIfcRTL, MemMsgType, mk_mem_msg

from .AluMulDivRTL import AluMulDivRTL
from .FpuRTL import FpuRTL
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
    CSR_CYCLE,
    CSR_FCSR,
    CSR_FFLAGS,
    CSR_FRM,
    CSR_INSTRET,
    CSR_MCYCLE,
    CSR_MHARTID,
    CSR_MINSTRET,
    CSR_MISA,
    CSR_MNGR2PROC,
    CSR_MSCRATCH,
    CSR_MSTATUS,
    CSR_PROC2MNGR,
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
    MISA_RV64GC,
    NAN_BOX_PREFIX,
    OP_AMO,
    OP_AUIPC,
    OP_BRANCH,
    OP_FMADD,
    OP_FMSUB,
    OP_FNMADD,
    OP_FNMSUB,
    OP_JAL,
    OP_JALR,
    OP_LOAD,
    OP_LOAD_FP,
    OP_LUI,
    OP_MISC_MEM,
    OP_OP,
    OP_OP_32,
    OP_OP_FP,
    OP_OP_IMM,
    OP_OP_IMM_32,
    OP_STORE,
    OP_STORE_FP,
    OP_SYSTEM,
)
from .RvcDecompressorRTL import RvcDecompressorRTL

# Core FSM States (4-bit)
ST_FETCH_CHECK   = 0
ST_FETCH_REQ     = 1
ST_FETCH_WAIT    = 2
ST_FETCH_HI_REQ  = 3
ST_FETCH_HI_WAIT = 4
ST_EXEC          = 5
ST_MEM_REQ       = 6
ST_MEM_WAIT      = 7
ST_FPU_WAIT      = 8
ST_MNGR_IN       = 9
ST_MNGR_OUT      = 10
ST_HALTED        = 11


class RV64GCCoreRTL(Component):
  """PyMTL3 RTL RV64GC (RV64IMAFDC + Zicsr + Zifencei) processor core."""

  def construct(s, default_reset_pc=0x1000):
    s.default_reset_pc = default_reset_pc

    req_cls, resp_cls = mk_mem_msg(8, 64, 64)

    # ------------------------------------------------------------------
    # Top-level Interfaces
    # ------------------------------------------------------------------
    s.imem        = MemMasterIfcRTL(req_cls, resp_cls)
    s.dmem        = MemMasterIfcRTL(req_cls, resp_cls)
    s.mngr2proc   = RecvIfcRTL(Bits64)
    s.proc2mngr   = SendIfcRTL(Bits64)
    s.core_id     = InPort(Bits64)
    s.reset_pc    = InPort(Bits64)
    s.commit_inst = OutPort(Bits1)
    s.halted      = OutPort(Bits1)

    # ------------------------------------------------------------------
    # Submodules: RVC Decompressor, 64-bit RV64IM ALU, IEEE-754 FPU
    # ------------------------------------------------------------------
    s.rvc = RvcDecompressorRTL()
    s.alu = AluMulDivRTL()
    s.fpu = FpuRTL()

    # ------------------------------------------------------------------
    # Architectural State
    # ------------------------------------------------------------------
    s.state      = Wire(Bits4)
    s.pc         = Wire(Bits64)
    s.xreg       = [Wire(Bits64) for _ in range(32)]
    s.freg       = [Wire(Bits64) for _ in range(32)]
    s.csr_fcsr   = Wire(Bits32)
    s.csr_mstat  = Wire(Bits64)
    s.csr_mscr   = Wire(Bits64)
    s.csr_cycle  = Wire(Bits64)
    s.csr_instret = Wire(Bits64)

    # 1-entry 8-byte instruction fetch buffer (reduces imem pressure on RVC/seq code)
    s.ibuf_valid = Wire(Bits1)
    s.ibuf_addr  = Wire(Bits64)
    s.ibuf_data  = Wire(Bits64)
    s.fetch_lo16 = Wire(Bits16)
    s.raw_inst_r = Wire(Bits32)

    # Latched memory / FPU / mngr transaction state
    s.mem_type_r   = Wire(Bits4)
    s.mem_addr_r   = Wire(Bits64)
    s.mem_len_r    = Wire(Bits3)
    s.mem_wdata_r  = Wire(Bits64)
    s.mem_rd_r     = Wire(Bits5)
    s.mem_is_fp_r  = Wire(Bits1)
    s.mem_is_uns_r = Wire(Bits1)
    s.mem_is_sc_r  = Wire(Bits1)
    s.mem_is_w32_r = Wire(Bits1)  # sign-extend 32-bit result (LW/LR.W/AMO*.W)
    s.mem_nextpc_r = Wire(Bits64)

    s.fpu_rd_r     = Wire(Bits5)
    s.fpu_to_int_r = Wire(Bits1)
    s.fpu_nextpc_r = Wire(Bits64)

    s.mngr_rd_r     = Wire(Bits5)
    s.mngr_wdata_r  = Wire(Bits64)
    s.mngr_nextpc_r = Wire(Bits64)

    s.commit_r = Wire(Bits1)

    # Connect decompressor input
    s.rvc.inst_in //= s.raw_inst_r

    # ------------------------------------------------------------------
    # Combinational Decode, Operand Selection, ALU/FPU Drive, Port Drive
    # ------------------------------------------------------------------
    s.dec_inst     = Wire(Bits32)
    s.dec_inst_len = Wire(Bits64)
    s.dec_rs1_val  = Wire(Bits64)
    s.dec_rs2_val  = Wire(Bits64)
    s.dec_frs1_val = Wire(Bits64)
    s.dec_frs2_val = Wire(Bits64)
    s.dec_frs3_val = Wire(Bits64)
    s.dec_br_taken = Wire(Bits1)
    s.dec_csr_rval = Wire(Bits64)
    s.dec_fpu_to_x = Wire(Bits1)
    s.dec_is_fp_op = Wire(Bits1)

    @update
    def up_decode_and_drive():
      inst = s.rvc.inst_out
      s.dec_inst     @= inst
      s.dec_inst_len @= b64(2) if s.rvc.is_compressed else b64(4)

      opcode = inst[0:7]
      rd     = inst[7:12]
      funct3 = inst[12:15]
      rs1    = inst[15:20]
      rs2    = inst[20:25]
      funct7 = inst[25:32]
      rs3    = inst[27:32]
      csr_ad = inst[20:32]

      # Register file reads (x0 hardwired to 0)
      v_rs1 = b64(0) if rs1 == b5(0) else s.xreg[rs1]
      v_rs2 = b64(0) if rs2 == b5(0) else s.xreg[rs2]
      v_f1  = s.freg[rs1]
      v_f2  = s.freg[rs2]
      v_f3  = s.freg[rs3]
      s.dec_rs1_val  @= v_rs1
      s.dec_rs2_val  @= v_rs2
      s.dec_frs1_val @= v_f1
      s.dec_frs2_val @= v_f2
      s.dec_frs3_val @= v_f3

      # Immediate generation
      imm_i = sext(inst[20:32], 64)
      imm_s = sext(concat(inst[25:32], inst[7:12]), 64)
      imm_u = sext(concat(inst[12:32], b12(0)), 64)

      # Branch comparator
      a_neg = v_rs1[63:64]
      b_neg = v_rs2[63:64]
      if a_neg != b_neg:
        s_lt = b1(1) if a_neg == b1(1) else b1(0)
      else:
        s_lt = b1(1) if v_rs1 < v_rs2 else b1(0)
      u_lt = b1(1) if v_rs1 < v_rs2 else b1(0)

      br = b1(0)
      if   funct3 == b3(0): br = b1(1) if v_rs1 == v_rs2 else b1(0)
      elif funct3 == b3(1): br = b1(1) if v_rs1 != v_rs2 else b1(0)
      elif funct3 == b3(4): br = s_lt
      elif funct3 == b3(5): br = ~s_lt
      elif funct3 == b3(6): br = u_lt
      elif funct3 == b3(7): br = ~u_lt
      s.dec_br_taken @= br

      # CSR read value
      csr_val = b64(0)
      if   csr_ad == b12(CSR_FFLAGS):   csr_val = concat(b59(0), s.csr_fcsr[0:5])
      elif csr_ad == b12(CSR_FRM):      csr_val = concat(b61(0), s.csr_fcsr[5:8])
      elif csr_ad == b12(CSR_FCSR):     csr_val = concat(b56(0), s.csr_fcsr[0:8])
      elif csr_ad == b12(CSR_MSTATUS):  csr_val = s.csr_mstat
      elif csr_ad == b12(CSR_MISA):     csr_val = b64(MISA_RV64GC)
      elif csr_ad == b12(CSR_MSCRATCH): csr_val = s.csr_mscr
      elif (csr_ad == b12(CSR_MCYCLE)) | (csr_ad == b12(CSR_CYCLE)):
        csr_val = s.csr_cycle
      elif (csr_ad == b12(CSR_MINSTRET)) | (csr_ad == b12(CSR_INSTRET)):
        csr_val = s.csr_instret
      elif csr_ad == b12(CSR_MHARTID):
        csr_val = s.core_id
      s.dec_csr_rval @= csr_val

      # ALU operation and operand mux
      alu_op = b5(ALU_ADD)
      alu_a  = v_rs1
      alu_b  = v_rs2

      if opcode == b7(OP_LUI):
        alu_op = b5(ALU_PASS_B)
        alu_b  = imm_u
      elif opcode == b7(OP_AUIPC):
        alu_op = b5(ALU_ADD)
        alu_a  = s.pc
        alu_b  = imm_u
      elif opcode == b7(OP_OP_IMM):
        alu_b = imm_i
        if   funct3 == b3(0): alu_op = b5(ALU_ADD)
        elif funct3 == b3(1): alu_op = b5(ALU_SLL)
        elif funct3 == b3(2): alu_op = b5(ALU_SLT)
        elif funct3 == b3(3): alu_op = b5(ALU_SLTU)
        elif funct3 == b3(4): alu_op = b5(ALU_XOR)
        elif funct3 == b3(5): alu_op = b5(ALU_SRA) if inst[30:31] == b1(1) else b5(ALU_SRL)
        elif funct3 == b3(6): alu_op = b5(ALU_OR)
        else:                 alu_op = b5(ALU_AND)
      elif opcode == b7(OP_OP_IMM_32):
        alu_b = imm_i
        if   funct3 == b3(0): alu_op = b5(ALU_ADDW)
        elif funct3 == b3(1): alu_op = b5(ALU_SLLW)
        else:                 alu_op = b5(ALU_SRAW) if inst[30:31] == b1(1) else b5(ALU_SRLW)
      elif opcode == b7(OP_OP):
        if funct7 == b7(0x01):  # RV64M
          if   funct3 == b3(0): alu_op = b5(ALU_MUL)
          elif funct3 == b3(1): alu_op = b5(ALU_MULH)
          elif funct3 == b3(2): alu_op = b5(ALU_MULHSU)
          elif funct3 == b3(3): alu_op = b5(ALU_MULHU)
          elif funct3 == b3(4): alu_op = b5(ALU_DIV)
          elif funct3 == b3(5): alu_op = b5(ALU_DIVU)
          elif funct3 == b3(6): alu_op = b5(ALU_REM)
          else:                 alu_op = b5(ALU_REMU)
        else:
          if   funct3 == b3(0): alu_op = b5(ALU_SUB) if inst[30:31] == b1(1) else b5(ALU_ADD)
          elif funct3 == b3(1): alu_op = b5(ALU_SLL)
          elif funct3 == b3(2): alu_op = b5(ALU_SLT)
          elif funct3 == b3(3): alu_op = b5(ALU_SLTU)
          elif funct3 == b3(4): alu_op = b5(ALU_XOR)
          elif funct3 == b3(5): alu_op = b5(ALU_SRA) if inst[30:31] == b1(1) else b5(ALU_SRL)
          elif funct3 == b3(6): alu_op = b5(ALU_OR)
          else:                 alu_op = b5(ALU_AND)
      elif opcode == b7(OP_OP_32):
        if funct7 == b7(0x01):  # RV64M word ops
          if   funct3 == b3(0): alu_op = b5(ALU_MULW)
          elif funct3 == b3(4): alu_op = b5(ALU_DIVW)
          elif funct3 == b3(5): alu_op = b5(ALU_DIVUW)
          elif funct3 == b3(6): alu_op = b5(ALU_REMW)
          else:                 alu_op = b5(ALU_REMUW)
        else:
          if   funct3 == b3(0): alu_op = b5(ALU_SUBW) if inst[30:31] == b1(1) else b5(ALU_ADDW)
          elif funct3 == b3(1): alu_op = b5(ALU_SLLW)
          else:                 alu_op = b5(ALU_SRAW) if inst[30:31] == b1(1) else b5(ALU_SRLW)
      elif (opcode == b7(OP_LOAD)) | (opcode == b7(OP_LOAD_FP)):
        alu_op = b5(ALU_ADD)
        alu_b  = imm_i
      elif (opcode == b7(OP_STORE)) | (opcode == b7(OP_STORE_FP)):
        alu_op = b5(ALU_ADD)
        alu_b  = imm_s

      s.alu.op @= alu_op
      s.alu.a  @= alu_a
      s.alu.b  @= alu_b

      # FPU decode and drive
      fpu_op    = b5(FPU_ADD)
      fpu_dbl   = b1(1) if inst[25:27] == b2(1) else b1(0)
      fpu_a     = v_f1
      fpu_b     = v_f2
      fpu_c     = v_f3
      fpu_to_x  = b1(0)
      is_fp_op  = b1(0)

      if opcode == b7(OP_FMADD):
        is_fp_op = b1(1); fpu_op = b5(FPU_FMADD)
      elif opcode == b7(OP_FMSUB):
        is_fp_op = b1(1); fpu_op = b5(FPU_FMSUB)
      elif opcode == b7(OP_FNMSUB):
        is_fp_op = b1(1); fpu_op = b5(FPU_FNMSUB)
      elif opcode == b7(OP_FNMADD):
        is_fp_op = b1(1); fpu_op = b5(FPU_FNMADD)
      elif opcode == b7(OP_OP_FP):
        is_fp_op = b1(1)
        f5 = inst[27:32]
        if   f5 == b5(0x00): fpu_op = b5(FPU_ADD)
        elif f5 == b5(0x01): fpu_op = b5(FPU_SUB)
        elif f5 == b5(0x02): fpu_op = b5(FPU_MUL)
        elif f5 == b5(0x03): fpu_op = b5(FPU_DIV)
        elif f5 == b5(0x0B): fpu_op = b5(FPU_SQRT)
        elif f5 == b5(0x04):
          if   funct3 == b3(0): fpu_op = b5(FPU_SGNJ)
          elif funct3 == b3(1): fpu_op = b5(FPU_SGNJN)
          else:                 fpu_op = b5(FPU_SGNJX)
        elif f5 == b5(0x05):
          fpu_op = b5(FPU_MIN) if funct3 == b3(0) else b5(FPU_MAX)
        elif f5 == b5(0x08):
          # FCVT.S.D (fmt=00, rs2=01) vs FCVT.D.S (fmt=01, rs2=00)
          fpu_op = b5(FPU_CVT_D_S) if fpu_dbl == b1(1) else b5(FPU_CVT_S_D)
        elif f5 == b5(0x14):
          fpu_to_x = b1(1)
          if   funct3 == b3(2): fpu_op = b5(FPU_FEQ)
          elif funct3 == b3(1): fpu_op = b5(FPU_FLT)
          else:                 fpu_op = b5(FPU_FLE)
        elif f5 == b5(0x18):
          fpu_to_x = b1(1)
          if   rs2 == b5(0): fpu_op = b5(FPU_CVT_W_F)
          elif rs2 == b5(1): fpu_op = b5(FPU_CVT_WU_F)
          elif rs2 == b5(2): fpu_op = b5(FPU_CVT_L_F)
          else:              fpu_op = b5(FPU_CVT_LU_F)
        elif f5 == b5(0x1A):
          fpu_a = v_rs1
          if   rs2 == b5(0): fpu_op = b5(FPU_CVT_F_W)
          elif rs2 == b5(1): fpu_op = b5(FPU_CVT_F_WU)
          elif rs2 == b5(2): fpu_op = b5(FPU_CVT_F_L)
          else:              fpu_op = b5(FPU_CVT_F_LU)
        elif f5 == b5(0x1C):
          fpu_to_x = b1(1)
          fpu_op = b5(FPU_MV_X_F) if funct3 == b3(0) else b5(FPU_FCLASS)
        elif f5 == b5(0x1E):
          fpu_a = v_rs1
          fpu_op = b5(FPU_MV_F_X)

      s.dec_fpu_to_x @= fpu_to_x
      s.dec_is_fp_op @= is_fp_op

      s.fpu.req_val   @= b1(1) if (s.state == b4(ST_EXEC)) & (is_fp_op == b1(1)) else b1(0)
      s.fpu.op        @= fpu_op
      s.fpu.is_double @= fpu_dbl
      s.fpu.rm        @= s.csr_fcsr[5:8] if funct3 == b3(7) else funct3
      s.fpu.a         @= fpu_a
      s.fpu.b         @= fpu_b
      s.fpu.c         @= fpu_c

    # ------------------------------------------------------------------
    # Combinational Memory / Stream Interface Driving
    # ------------------------------------------------------------------
    @update
    def up_ifcs():
      # Instruction memory port
      s.imem.req.en         @= b1(0)
      s.imem.req.msg.type_  @= b4(MemMsgType.READ)
      s.imem.req.msg.opaque @= b8(0)
      s.imem.req.msg.addr   @= s.pc & b64(0xFFFFFFFFFFFFFFF8)
      s.imem.req.msg.len    @= b3(0)   # 0 => full 8-byte doubleword fetch
      s.imem.req.msg.data   @= b64(0)
      s.imem.resp.rdy       @= b1(1) if (s.state == b4(ST_FETCH_WAIT)) | (s.state == b4(ST_FETCH_HI_WAIT)) else b1(0)

      if (~s.reset) & (s.state == b4(ST_FETCH_REQ)) & s.imem.req.rdy:
        s.imem.req.en       @= b1(1)
        s.imem.req.msg.addr @= s.pc & b64(0xFFFFFFFFFFFFFFF8)
      elif (~s.reset) & (s.state == b4(ST_FETCH_HI_REQ)) & s.imem.req.rdy:
        s.imem.req.en       @= b1(1)
        s.imem.req.msg.addr @= (s.pc & b64(0xFFFFFFFFFFFFFFF8)) + b64(8)

      # Data memory port
      s.dmem.req.en         @= b1(0)
      s.dmem.req.msg.type_  @= s.mem_type_r
      s.dmem.req.msg.opaque @= b8(1)
      s.dmem.req.msg.addr   @= s.mem_addr_r
      s.dmem.req.msg.len    @= s.mem_len_r
      s.dmem.req.msg.data   @= s.mem_wdata_r
      s.dmem.resp.rdy       @= b1(1) if s.state == b4(ST_MEM_WAIT) else b1(0)

      if (~s.reset) & (s.state == b4(ST_MEM_REQ)) & s.dmem.req.rdy:
        s.dmem.req.en @= b1(1)

      # Host manager streams
      s.mngr2proc.rdy @= b1(1) if (~s.reset) & (s.state == b4(ST_MNGR_IN)) else b1(0)
      s.proc2mngr.en  @= b1(1) if (~s.reset) & (s.state == b4(ST_MNGR_OUT)) & s.proc2mngr.rdy else b1(0)
      s.proc2mngr.msg @= s.mngr_wdata_r

      # Status outputs
      s.commit_inst @= s.commit_r
      s.halted      @= b1(1) if s.state == b4(ST_HALTED) else b1(0)

    # ------------------------------------------------------------------
    # Main Core FSM + Architectural State Update
    # ------------------------------------------------------------------
    @update_ff
    def up_core_ff():
      if s.reset:
        s.state       <<= b4(ST_FETCH_CHECK)
        s.pc          <<= s.reset_pc if s.reset_pc != b64(0) else b64(s.default_reset_pc)
        for i in range(32):
          s.xreg[i] <<= b64(0)
          s.freg[i] <<= b64(0)
        s.csr_fcsr    <<= b32(0)
        s.csr_mstat   <<= b64(0x0000000000006000)  # FS = Dirty
        s.csr_mscr    <<= b64(0)
        s.csr_cycle   <<= b64(0)
        s.csr_instret <<= b64(0)
        s.ibuf_valid  <<= b1(0)
        s.ibuf_addr   <<= b64(0)
        s.ibuf_data   <<= b64(0)
        s.fetch_lo16  <<= b16(0)
        s.raw_inst_r  <<= b32(0)
        s.mem_type_r  <<= b4(0)
        s.mem_addr_r  <<= b64(0)
        s.mem_len_r   <<= b3(0)
        s.mem_wdata_r <<= b64(0)
        s.mem_rd_r    <<= b5(0)
        s.mem_is_fp_r <<= b1(0)
        s.mem_is_uns_r <<= b1(0)
        s.mem_is_sc_r <<= b1(0)
        s.mem_is_w32_r <<= b1(0)
        s.mem_nextpc_r <<= b64(0)
        s.fpu_rd_r    <<= b5(0)
        s.fpu_to_int_r <<= b1(0)
        s.fpu_nextpc_r <<= b64(0)
        s.mngr_rd_r   <<= b5(0)
        s.mngr_wdata_r <<= b64(0)
        s.mngr_nextpc_r <<= b64(0)
        s.commit_r    <<= b1(0)
      else:
        s.csr_cycle <<= s.csr_cycle + b64(1)
        s.commit_r  <<= b1(0)

        # ------------------------------------------------------------
        # ST_FETCH_CHECK: check 8-byte fetch buffer before issuing imem
        # ------------------------------------------------------------
        if s.state == b4(ST_FETCH_CHECK):
          pc_al = s.pc & b64(0xFFFFFFFFFFFFFFF8)
          off   = s.pc[0:3]
          if s.ibuf_valid & (s.ibuf_addr == pc_al):
            sh_bits = zext(off, 64) << b64(3)
            shifted = s.ibuf_data >> sh_bits
            lo16 = trunc(shifted, 16)
            if (off == b3(6)) & (lo16[0:2] == b2(3)):
              # 32-bit instruction straddles 8-byte boundary -> fetch next dword
              s.fetch_lo16 <<= lo16
              s.state      <<= b4(ST_FETCH_HI_REQ)
            else:
              s.raw_inst_r <<= trunc(shifted, 32)
              s.state      <<= b4(ST_EXEC)
          else:
            s.state <<= b4(ST_FETCH_REQ)

        # ------------------------------------------------------------
        # ST_FETCH_REQ / ST_FETCH_WAIT: fetch aligned 8-byte instruction word
        # ------------------------------------------------------------
        elif s.state == b4(ST_FETCH_REQ):
          if s.imem.req.rdy:
            s.state <<= b4(ST_FETCH_WAIT)

        elif s.state == b4(ST_FETCH_WAIT):
          if s.imem.resp.en:
            pc_al = s.pc & b64(0xFFFFFFFFFFFFFFF8)
            off   = s.pc[0:3]
            word  = s.imem.resp.msg.data
            s.ibuf_valid <<= b1(1)
            s.ibuf_addr  <<= pc_al
            s.ibuf_data  <<= word
            sh_bits = zext(off, 64) << b64(3)
            shifted = word >> sh_bits
            lo16 = trunc(shifted, 16)
            if (off == b3(6)) & (lo16[0:2] == b2(3)):
              s.fetch_lo16 <<= lo16
              s.state      <<= b4(ST_FETCH_HI_REQ)
            else:
              s.raw_inst_r <<= trunc(shifted, 32)
              s.state      <<= b4(ST_EXEC)

        # ------------------------------------------------------------
        # ST_FETCH_HI_REQ / ST_FETCH_HI_WAIT: upper 16 bits of straddling inst
        # ------------------------------------------------------------
        elif s.state == b4(ST_FETCH_HI_REQ):
          if s.imem.req.rdy:
            s.state <<= b4(ST_FETCH_HI_WAIT)

        elif s.state == b4(ST_FETCH_HI_WAIT):
          if s.imem.resp.en:
            hi_al = (s.pc & b64(0xFFFFFFFFFFFFFFF8)) + b64(8)
            word  = s.imem.resp.msg.data
            s.ibuf_valid <<= b1(1)
            s.ibuf_addr  <<= hi_al
            s.ibuf_data  <<= word
            s.raw_inst_r <<= concat(trunc(word, 16), s.fetch_lo16)
            s.state      <<= b4(ST_EXEC)

        # ------------------------------------------------------------
        # ST_EXEC: execute decoded 32-bit instruction (decompressed RVC or RV64)
        # ------------------------------------------------------------
        elif s.state == b4(ST_EXEC):
          inst   = s.dec_inst
          opcode = inst[0:7]
          rd     = inst[7:12]
          funct3 = inst[12:15]
          rs1    = inst[15:20]
          rs2    = inst[20:25]
          csr_ad = inst[20:32]
          next_pc = s.pc + s.dec_inst_len

          imm_i = sext(inst[20:32], 64)
          imm_b = sext(concat(inst[31:32], inst[7:8], inst[25:31], inst[8:12], b1(0)), 64)
          imm_j = sext(concat(inst[31:32], inst[12:20], inst[20:21], inst[21:31], b1(0)), 64)

          # --- Integer ALU / LUI / AUIPC / RV64M ---
          if (opcode == b7(OP_LUI)) | (opcode == b7(OP_AUIPC)) | \
             (opcode == b7(OP_OP_IMM)) | (opcode == b7(OP_OP_IMM_32)) | \
             (opcode == b7(OP_OP)) | (opcode == b7(OP_OP_32)):
            if rd != b5(0):
              s.xreg[rd] <<= s.alu.out
            s.pc          <<= next_pc
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

          # --- Branches ---
          elif opcode == b7(OP_BRANCH):
            s.pc          <<= (s.pc + imm_b) if s.dec_br_taken else next_pc
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

          # --- JAL / JALR ---
          elif opcode == b7(OP_JAL):
            if rd != b5(0):
              s.xreg[rd] <<= next_pc
            s.pc          <<= s.pc + imm_j
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

          elif opcode == b7(OP_JALR):
            if rd != b5(0):
              s.xreg[rd] <<= next_pc
            s.pc          <<= (s.dec_rs1_val + imm_i) & b64(0xFFFFFFFFFFFFFFFE)
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

          # --- Integer & FP Loads ---
          elif (opcode == b7(OP_LOAD)) | (opcode == b7(OP_LOAD_FP)):
            s.mem_type_r   <<= b4(MemMsgType.READ)
            s.mem_addr_r   <<= s.alu.out
            s.mem_wdata_r  <<= b64(0)
            s.mem_rd_r     <<= rd
            s.mem_is_fp_r  <<= b1(1) if opcode == b7(OP_LOAD_FP) else b1(0)
            s.mem_is_uns_r <<= funct3[2:3]
            s.mem_is_sc_r  <<= b1(0)
            s.mem_is_w32_r <<= b1(1) if funct3[0:2] == b2(2) else b1(0)
            s.mem_nextpc_r <<= next_pc
            if   funct3[0:2] == b2(0): s.mem_len_r <<= b3(1)
            elif funct3[0:2] == b2(1): s.mem_len_r <<= b3(2)
            elif funct3[0:2] == b2(2): s.mem_len_r <<= b3(4)
            else:                      s.mem_len_r <<= b3(0)  # 8 bytes
            s.state <<= b4(ST_MEM_REQ)

          # --- Integer & FP Stores ---
          elif (opcode == b7(OP_STORE)) | (opcode == b7(OP_STORE_FP)):
            s.mem_type_r   <<= b4(MemMsgType.WRITE)
            s.mem_addr_r   <<= s.alu.out
            s.mem_wdata_r  <<= s.dec_frs2_val if opcode == b7(OP_STORE_FP) else s.dec_rs2_val
            s.mem_rd_r     <<= b5(0)
            s.mem_is_fp_r  <<= b1(0)
            s.mem_is_uns_r <<= b1(0)
            s.mem_is_sc_r  <<= b1(0)
            s.mem_is_w32_r <<= b1(0)
            s.mem_nextpc_r <<= next_pc
            if   funct3[0:2] == b2(0): s.mem_len_r <<= b3(1)
            elif funct3[0:2] == b2(1): s.mem_len_r <<= b3(2)
            elif funct3[0:2] == b2(2): s.mem_len_r <<= b3(4)
            else:                      s.mem_len_r <<= b3(0)  # 8 bytes
            s.state <<= b4(ST_MEM_REQ)

          # --- RV64A Atomics (LR.W/D, SC.W/D, AMO*.W/D) ---
          elif opcode == b7(OP_AMO):
            amo5 = inst[27:32]
            is_w32 = b1(1) if funct3 == b3(2) else b1(0)
            s.mem_addr_r   <<= s.dec_rs1_val
            s.mem_len_r    <<= b3(4) if is_w32 == b1(1) else b3(0)
            s.mem_wdata_r  <<= s.dec_rs2_val
            s.mem_rd_r     <<= rd
            s.mem_is_fp_r  <<= b1(0)
            s.mem_is_uns_r <<= b1(0)
            s.mem_is_sc_r  <<= b1(1) if amo5 == b5(0x03) else b1(0)
            s.mem_is_w32_r <<= is_w32
            s.mem_nextpc_r <<= next_pc
            if   amo5 == b5(0x02): s.mem_type_r <<= b4(MemMsgType.LR)
            elif amo5 == b5(0x03): s.mem_type_r <<= b4(MemMsgType.SC)
            elif amo5 == b5(0x01): s.mem_type_r <<= b4(MemMsgType.AMO_SWAP)
            elif amo5 == b5(0x00): s.mem_type_r <<= b4(MemMsgType.AMO_ADD)
            elif amo5 == b5(0x04): s.mem_type_r <<= b4(MemMsgType.AMO_XOR)
            elif amo5 == b5(0x0C): s.mem_type_r <<= b4(MemMsgType.AMO_AND)
            elif amo5 == b5(0x08): s.mem_type_r <<= b4(MemMsgType.AMO_OR)
            elif amo5 == b5(0x10): s.mem_type_r <<= b4(MemMsgType.AMO_MIN)
            elif amo5 == b5(0x14): s.mem_type_r <<= b4(MemMsgType.AMO_MAX)
            elif amo5 == b5(0x18): s.mem_type_r <<= b4(MemMsgType.AMO_MINU)
            else:                  s.mem_type_r <<= b4(MemMsgType.AMO_MAXU)
            s.state <<= b4(ST_MEM_REQ)

          # --- RV64FD Floating-Point Ops ---
          elif s.dec_is_fp_op == b1(1):
            if s.fpu.resp_val:
              if s.dec_fpu_to_x == b1(1):
                if rd != b5(0):
                  s.xreg[rd] <<= s.fpu.out
              else:
                s.freg[rd] <<= s.fpu.out
              s.pc          <<= next_pc
              s.commit_r    <<= b1(1)
              s.csr_instret <<= s.csr_instret + b64(1)
              s.state       <<= b4(ST_FETCH_CHECK)
            else:
              # Multi-cycle FDIV / FSQRT started
              s.fpu_rd_r     <<= rd
              s.fpu_to_int_r <<= s.dec_fpu_to_x
              s.fpu_nextpc_r <<= next_pc
              s.state        <<= b4(ST_FPU_WAIT)

          # --- FENCE / FENCE.I ---
          elif opcode == b7(OP_MISC_MEM):
            if funct3 == b3(1):  # FENCE.I
              s.ibuf_valid <<= b1(0)
            s.pc          <<= next_pc
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

          # --- SYSTEM: ECALL / EBREAK / CSR* ---
          elif opcode == b7(OP_SYSTEM):
            if funct3 == b3(0):
              # ECALL (imm=0) / EBREAK (imm=1) cleanly halt core; other
              # privileged system ops (e.g. WFI/MRET) advance as NOPs in M-mode.
              if (inst[20:32] == b12(0)) | (inst[20:32] == b12(1)):
                s.commit_r    <<= b1(1)
                s.csr_instret <<= s.csr_instret + b64(1)
                s.state       <<= b4(ST_HALTED)
              else:
                s.pc          <<= next_pc
                s.commit_r    <<= b1(1)
                s.csr_instret <<= s.csr_instret + b64(1)
                s.state       <<= b4(ST_FETCH_CHECK)
            else:
              # Zicsr instructions
              is_imm = funct3[2:3]
              src_v  = zext(rs1, 64) if is_imm == b1(1) else s.dec_rs1_val
              old_v  = s.dec_csr_rval
              do_wr  = (funct3[0:2] == b2(1)) | (rs1 != b5(0))
              if   funct3[0:2] == b2(1): new_v = src_v
              elif funct3[0:2] == b2(2): new_v = old_v | src_v
              else:                      new_v = old_v & (~src_v)

              if csr_ad == b12(CSR_MNGR2PROC):
                s.mngr_rd_r     <<= rd
                s.mngr_nextpc_r <<= next_pc
                s.state         <<= b4(ST_MNGR_IN)
              elif csr_ad == b12(CSR_PROC2MNGR):
                if rd != b5(0):
                  s.xreg[rd] <<= b64(0)
                s.mngr_wdata_r  <<= new_v
                s.mngr_nextpc_r <<= next_pc
                s.state         <<= b4(ST_MNGR_OUT)
              else:
                if rd != b5(0):
                  s.xreg[rd] <<= old_v
                if do_wr:
                  if   csr_ad == b12(CSR_FFLAGS):
                    s.csr_fcsr <<= (s.csr_fcsr & b32(0xFFFFFFE0)) | concat(b27(0), new_v[0:5])
                  elif csr_ad == b12(CSR_FRM):
                    s.csr_fcsr <<= (s.csr_fcsr & b32(0xFFFFFF1F)) | (concat(b29(0), new_v[0:3]) << b32(5))
                  elif csr_ad == b12(CSR_FCSR):
                    s.csr_fcsr <<= concat(b24(0), new_v[0:8])
                  elif csr_ad == b12(CSR_MSTATUS):
                    s.csr_mstat <<= new_v
                  elif csr_ad == b12(CSR_MSCRATCH):
                    s.csr_mscr <<= new_v
                s.pc          <<= next_pc
                s.commit_r    <<= b1(1)
                s.csr_instret <<= s.csr_instret + b64(1)
                s.state       <<= b4(ST_FETCH_CHECK)
          else:
            # Unknown / illegal instruction -> halt safely
            s.state <<= b4(ST_HALTED)

        # ------------------------------------------------------------
        # ST_MEM_REQ / ST_MEM_WAIT: Data Load, Store, LR, SC, AMO
        # ------------------------------------------------------------
        elif s.state == b4(ST_MEM_REQ):
          if s.dmem.req.rdy:
            s.state <<= b4(ST_MEM_WAIT)

        elif s.state == b4(ST_MEM_WAIT):
          if s.dmem.resp.en:
            raw_d = s.dmem.resp.msg.data
            if s.mem_is_sc_r == b1(1):
              # SC writes 0 on success (resp.test == 0), 1 on failure
              if s.mem_rd_r != b5(0):
                s.xreg[s.mem_rd_r] <<= zext(s.dmem.resp.msg.test, 64)
            elif s.mem_type_r != b4(MemMsgType.WRITE):
              if s.mem_is_fp_r == b1(1):
                if s.mem_len_r == b3(4):
                  # FLW: NaN-box 32-bit float in 64-bit FP register
                  s.freg[s.mem_rd_r] <<= b64(NAN_BOX_PREFIX) | zext(trunc(raw_d, 32), 64)
                else:
                  s.freg[s.mem_rd_r] <<= raw_d
              elif s.mem_rd_r != b5(0):
                if s.mem_len_r == b3(1):
                  s.xreg[s.mem_rd_r] <<= concat(b56(0), raw_d[0:8]) if s.mem_is_uns_r else sext(raw_d[0:8], 64)
                elif s.mem_len_r == b3(2):
                  s.xreg[s.mem_rd_r] <<= concat(b48(0), raw_d[0:16]) if s.mem_is_uns_r else sext(raw_d[0:16], 64)
                elif (s.mem_len_r == b3(4)) | (s.mem_is_w32_r == b1(1)):
                  s.xreg[s.mem_rd_r] <<= concat(b32(0), raw_d[0:32]) if s.mem_is_uns_r else sext(raw_d[0:32], 64)
                else:
                  s.xreg[s.mem_rd_r] <<= raw_d

            s.pc          <<= s.mem_nextpc_r
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

        # ------------------------------------------------------------
        # ST_FPU_WAIT: Multi-cycle FDIV / FSQRT completion
        # ------------------------------------------------------------
        elif s.state == b4(ST_FPU_WAIT):
          if s.fpu.resp_val:
            if s.fpu_to_int_r == b1(1):
              if s.fpu_rd_r != b5(0):
                s.xreg[s.fpu_rd_r] <<= s.fpu.out
            else:
              s.freg[s.fpu_rd_r] <<= s.fpu.out
            s.pc          <<= s.fpu_nextpc_r
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

        # ------------------------------------------------------------
        # ST_MNGR_IN / ST_MNGR_OUT: CSR host manager handshakes
        # ------------------------------------------------------------
        elif s.state == b4(ST_MNGR_IN):
          if s.mngr2proc.en:
            if s.mngr_rd_r != b5(0):
              s.xreg[s.mngr_rd_r] <<= s.mngr2proc.msg
            s.pc          <<= s.mngr_nextpc_r
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

        elif s.state == b4(ST_MNGR_OUT):
          if s.proc2mngr.rdy:
            s.pc          <<= s.mngr_nextpc_r
            s.commit_r    <<= b1(1)
            s.csr_instret <<= s.csr_instret + b64(1)
            s.state       <<= b4(ST_FETCH_CHECK)

        # ------------------------------------------------------------
        # ST_HALTED: stay halted until reset
        # ------------------------------------------------------------
        else:
          s.state <<= b4(ST_HALTED)

  def line_trace(s):
    return f"st={int(s.state):2d} pc={int(s.pc):08x} inst={int(s.dec_inst):08x} c={int(s.commit_inst)} h={int(s.halted)}"
