"""
========================================================================
RV64GCDefs.py
========================================================================
ISA constants, opcodes, ALU/FPU operation encodings, and CSR addresses
for the PyMTL3 RTL RV64GC (RV64IMAFDC + Zicsr + Zifencei) core.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

# ------------------------------------------------------------------------
# Base RV64GC 7-bit Major Opcodes (inst[6:0])
# ------------------------------------------------------------------------
OP_LOAD      = 0x03
OP_LOAD_FP   = 0x07
OP_MISC_MEM  = 0x0F
OP_OP_IMM    = 0x13
OP_AUIPC     = 0x17
OP_OP_IMM_32 = 0x1B
OP_STORE     = 0x23
OP_STORE_FP  = 0x27
OP_AMO       = 0x2F
OP_OP        = 0x33
OP_LUI       = 0x37
OP_OP_32     = 0x3B
OP_FMADD     = 0x43
OP_FMSUB     = 0x47
OP_FNMSUB    = 0x4B
OP_FNMADD    = 0x4F
OP_OP_FP     = 0x53
OP_BRANCH    = 0x63
OP_JALR      = 0x67
OP_JAL       = 0x6F
OP_SYSTEM    = 0x73

# ------------------------------------------------------------------------
# Internal ALU / M-extension Operation Codes (5-bit)
# ------------------------------------------------------------------------
ALU_ADD    = 0
ALU_SUB    = 1
ALU_SLL    = 2
ALU_SLT    = 3
ALU_SLTU   = 4
ALU_XOR    = 5
ALU_SRL    = 6
ALU_SRA    = 7
ALU_OR     = 8
ALU_AND    = 9
ALU_ADDW   = 10
ALU_SUBW   = 11
ALU_SLLW   = 12
ALU_SRLW   = 13
ALU_SRAW   = 14
ALU_MUL    = 16
ALU_MULH   = 17
ALU_MULHSU = 18
ALU_MULHU  = 19
ALU_DIV    = 20
ALU_DIVU   = 21
ALU_REM    = 22
ALU_REMU   = 23
ALU_MULW   = 24
ALU_DIVW   = 25
ALU_DIVUW  = 26
ALU_REMW   = 27
ALU_REMUW  = 28
ALU_PASS_B = 29

# ------------------------------------------------------------------------
# Internal FPU Operation Codes (5-bit)
# ------------------------------------------------------------------------
FPU_ADD      = 0
FPU_SUB      = 1
FPU_MUL      = 2
FPU_DIV      = 3
FPU_SQRT     = 4
FPU_FMADD    = 5
FPU_FMSUB    = 6
FPU_FNMSUB   = 7
FPU_FNMADD   = 8
FPU_SGNJ     = 9
FPU_SGNJN    = 10
FPU_SGNJX    = 11
FPU_MIN      = 12
FPU_MAX      = 13
FPU_FEQ      = 14
FPU_FLT      = 15
FPU_FLE      = 16
FPU_FCLASS   = 17
FPU_CVT_W_F  = 18   # float/double -> int32 (sign-ext to 64)
FPU_CVT_WU_F = 19   # float/double -> uint32 (sign-ext to 64)
FPU_CVT_L_F  = 20   # float/double -> int64
FPU_CVT_LU_F = 21   # float/double -> uint64
FPU_CVT_F_W  = 22   # int32 -> float/double
FPU_CVT_F_WU = 23   # uint32 -> float/double
FPU_CVT_F_L  = 24   # int64 -> float/double
FPU_CVT_F_LU = 25   # uint64 -> float/double
FPU_CVT_S_D  = 26   # double -> float (NaN-boxed)
FPU_CVT_D_S  = 27   # float -> double
FPU_MV_X_F   = 28   # FMV.X.W / FMV.X.D
FPU_MV_F_X   = 29   # FMV.W.X / FMV.D.X

# ------------------------------------------------------------------------
# Standard RISC-V CSR Addresses + PyMTL3 Host-Comm CSRs
# ------------------------------------------------------------------------
CSR_FFLAGS    = 0x001
CSR_FRM       = 0x002
CSR_FCSR      = 0x003
CSR_MSTATUS   = 0x300
CSR_MISA      = 0x301
CSR_MSCRATCH  = 0x340
CSR_MEPC      = 0x341
CSR_MCAUSE    = 0x342
CSR_MTVAL     = 0x343
CSR_PROC2MNGR = 0x7C0
CSR_MCYCLE    = 0xB00
CSR_MINSTRET  = 0xB02
CSR_CYCLE     = 0xC00
CSR_INSTRET   = 0xC02
CSR_MHARTID   = 0xF14
CSR_MNGR2PROC = 0xFC0

# MISA: RV64 (MXL=2 at bits [63:62]) + I, M, A, F, D, C extensions
MISA_RV64GC = (
    (2 << 62)
    | (1 << 0)   # A
    | (1 << 2)   # C
    | (1 << 3)   # D
    | (1 << 5)   # F
    | (1 << 8)   # I
    | (1 << 12)  # M
)

# Canonical quiet NaNs (IEEE-754 RISC-V)
CANONICAL_QNAN_F32 = 0xFFFFFFFF7FC00000
CANONICAL_QNAN_F64 = 0x7FF8000000000000
NAN_BOX_PREFIX     = 0xFFFFFFFF00000000
