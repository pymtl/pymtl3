"""
========================================================================
RvcDecompressorRTL.py
========================================================================
Pure combinational PyMTL3 RTL decompressor for the RV64C (Zca + Zcd)
16-bit compressed instruction extension.

Expands any valid 16-bit RV64C parcel (where inst16[1:0] != 2'b11) into
its equivalent 32-bit RV64GC instruction word. When inst16[1:0] == 2'b11,
passes the full 32-bit input instruction through unmodified and sets
`is_compressed = 0`.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from pymtl3 import *


class RvcDecompressorRTL(Component):
  """Combinational RV64C (16-bit) -> RV64GC (32-bit) instruction expander."""

  def construct(s):
    s.inst_in       = InPort(Bits32)
    s.inst_out      = OutPort(Bits32)
    s.is_compressed = OutPort(Bits1)
    s.illegal       = OutPort(Bits1)

    @update
    def up_decompress():
      c = trunc(s.inst_in, 16)
      quad = c[0:2]
      funct3 = c[13:16]

      # Default: 32-bit uncompressed instruction pass-through
      s.inst_out      @= s.inst_in
      s.is_compressed @= b1(0)
      s.illegal       @= b1(0)

      if quad != b2(3):
        s.is_compressed @= b1(1)
        # Prime 3-bit registers map to x8..x15 / f8..f15
        rd_p  = concat(b2(1), c[2:5])    # bits [4:2] + 8
        rs1_p = concat(b2(1), c[7:10])   # bits [9:7] + 8
        rs2_p = rd_p
        rd_full  = c[7:12]
        rs2_full = c[2:7]

        # ================================================================
        # Quadrant 0 (quad == 2'b00)
        # ================================================================
        if quad == b2(0):
          if funct3 == b3(0):
            # C.ADDI4SPN: addi rd', x2, nzuimm[9:2]
            nzuimm = concat(
                b2(0), c[7:11], c[11:13], c[5:6], c[6:7], b2(0)
            )
            if nzuimm == b12(0):
              s.illegal @= b1(1)
              s.inst_out @= b32(0)
            else:
              s.inst_out @= concat(nzuimm, b5(2), b3(0), rd_p, b7(0x13))

          elif funct3 == b3(1):
            # C.FLD: fld rd', uimm[7:3](rs1')
            uimm = concat(b4(0), c[5:7], c[10:13], b3(0))
            s.inst_out @= concat(uimm, rs1_p, b3(3), rd_p, b7(0x07))

          elif funct3 == b3(2):
            # C.LW: lw rd', uimm[6:2](rs1')
            uimm = concat(b5(0), c[5:6], c[10:13], c[6:7], b2(0))
            s.inst_out @= concat(uimm, rs1_p, b3(2), rd_p, b7(0x03))

          elif funct3 == b3(3):
            # C.LD (RV64): ld rd', uimm[7:3](rs1')
            uimm = concat(b4(0), c[5:7], c[10:13], b3(0))
            s.inst_out @= concat(uimm, rs1_p, b3(3), rd_p, b7(0x03))

          elif funct3 == b3(5):
            # C.FSD: fsd rs2', uimm[7:3](rs1')
            uimm = concat(b4(0), c[5:7], c[10:13], b3(0))
            s.inst_out @= concat(uimm[5:12], rs2_p, rs1_p, b3(3), uimm[0:5], b7(0x27))

          elif funct3 == b3(6):
            # C.SW: sw rs2', uimm[6:2](rs1')
            uimm = concat(b5(0), c[5:6], c[10:13], c[6:7], b2(0))
            s.inst_out @= concat(uimm[5:12], rs2_p, rs1_p, b3(2), uimm[0:5], b7(0x23))

          elif funct3 == b3(7):
            # C.SD (RV64): sd rs2', uimm[7:3](rs1')
            uimm = concat(b4(0), c[5:7], c[10:13], b3(0))
            s.inst_out @= concat(uimm[5:12], rs2_p, rs1_p, b3(3), uimm[0:5], b7(0x23))

          else:
            s.illegal @= b1(1)
            s.inst_out @= b32(0)

        # ================================================================
        # Quadrant 1 (quad == 2'b01)
        # ================================================================
        elif quad == b2(1):
          imm6_sext = sext(concat(c[12:13], c[2:7]), 12)

          if funct3 == b3(0):
            # C.NOP / C.ADDI: addi rd, rd, nzimm[5:0]
            s.inst_out @= concat(imm6_sext, rd_full, b3(0), rd_full, b7(0x13))

          elif funct3 == b3(1):
            # C.ADDIW (RV64): addiw rd, rd, imm[5:0] (rd == 0 is reserved)
            if rd_full == b5(0):
              s.illegal @= b1(1)
              s.inst_out @= b32(0)
            else:
              s.inst_out @= concat(imm6_sext, rd_full, b3(0), rd_full, b7(0x1B))

          elif funct3 == b3(2):
            # C.LI: addi rd, x0, imm[5:0]
            s.inst_out @= concat(imm6_sext, b5(0), b3(0), rd_full, b7(0x13))

          elif funct3 == b3(3):
            nzimm_ok = (c[12:13] != b1(0)) | (c[2:7] != b5(0))
            if ~nzimm_ok:
              # Reserved encoding for C.ADDI16SP / C.LUI with nzimm == 0
              s.illegal @= b1(1)
              s.inst_out @= b32(0)
            elif rd_full == b5(2):
              # C.ADDI16SP: addi x2, x2, nzimm[9:4]
              imm10 = sext(
                  concat(c[12:13], c[3:5], c[5:6], c[2:3], c[6:7], b4(0)), 12
              )
              s.inst_out @= concat(imm10, b5(2), b3(0), b5(2), b7(0x13))
            else:
              # C.LUI: lui rd, nzimm[17:12]
              imm20 = sext(concat(c[12:13], c[2:7]), 20)
              s.inst_out @= concat(imm20, rd_full, b7(0x37))

          elif funct3 == b3(4):
            sub_op = c[10:12]
            shamt6 = concat(c[12:13], c[2:7])
            if sub_op == b2(0):
              # C.SRLI: srli rd', rd', shamt[5:0]
              s.inst_out @= concat(b6(0), shamt6, rs1_p, b3(5), rs1_p, b7(0x13))
            elif sub_op == b2(1):
              # C.SRAI: srai rd', rd', shamt[5:0]
              s.inst_out @= concat(b6(0x10), shamt6, rs1_p, b3(5), rs1_p, b7(0x13))
            elif sub_op == b2(2):
              # C.ANDI: andi rd', rd', imm[5:0]
              s.inst_out @= concat(imm6_sext, rs1_p, b3(7), rs1_p, b7(0x13))
            else:
              # Register-register arithmetic (sub_op == 2'b11)
              op2 = c[5:7]
              if c[12:13] == b1(0):
                if op2 == b2(0):
                  # C.SUB
                  s.inst_out @= concat(b7(0x20), rs2_p, rs1_p, b3(0), rs1_p, b7(0x33))
                elif op2 == b2(1):
                  # C.XOR
                  s.inst_out @= concat(b7(0x00), rs2_p, rs1_p, b3(4), rs1_p, b7(0x33))
                elif op2 == b2(2):
                  # C.OR
                  s.inst_out @= concat(b7(0x00), rs2_p, rs1_p, b3(6), rs1_p, b7(0x33))
                else:
                  # C.AND
                  s.inst_out @= concat(b7(0x00), rs2_p, rs1_p, b3(7), rs1_p, b7(0x33))
              else:
                if op2 == b2(0):
                  # C.SUBW (RV64)
                  s.inst_out @= concat(b7(0x20), rs2_p, rs1_p, b3(0), rs1_p, b7(0x3B))
                elif op2 == b2(1):
                  # C.ADDW (RV64)
                  s.inst_out @= concat(b7(0x00), rs2_p, rs1_p, b3(0), rs1_p, b7(0x3B))
                else:
                  s.illegal @= b1(1)
                  s.inst_out @= b32(0)

          elif funct3 == b3(5):
            # C.J: jal x0, offset[11:1]
            # c[12]=11, c[11]=4, c[10:9]=9:8, c[8]=10, c[7]=6, c[6]=7, c[5:3]=3:1, c[2]=5
            jimm = sext(
                concat(
                    c[12:13], c[8:9], c[9:11], c[6:7], c[7:8],
                    c[2:3], c[11:12], c[3:6], b1(0)
                ),
                21,
            )
            s.inst_out @= concat(
                jimm[20:21], jimm[1:11], jimm[11:12], jimm[12:20], b5(0), b7(0x6F)
            )

          elif funct3 == b3(6):
            # C.BEQZ: beq rs1', x0, offset[8:1]
            bimm = sext(
                concat(c[12:13], c[5:7], c[2:3], c[10:12], c[3:5], b1(0)),
                13,
            )
            s.inst_out @= concat(
                bimm[12:13], bimm[5:11], b5(0), rs1_p, b3(0),
                bimm[1:5], bimm[11:12], b7(0x63)
            )

          else:
            # C.BNEZ: bne rs1', x0, offset[8:1]
            bimm = sext(
                concat(c[12:13], c[5:7], c[2:3], c[10:12], c[3:5], b1(0)),
                13,
            )
            s.inst_out @= concat(
                bimm[12:13], bimm[5:11], b5(0), rs1_p, b3(1),
                bimm[1:5], bimm[11:12], b7(0x63)
            )

        # ================================================================
        # Quadrant 2 (quad == 2'b10)
        # ================================================================
        else:
          if funct3 == b3(0):
            # C.SLLI: slli rd, rd, shamt[5:0]
            shamt6 = concat(c[12:13], c[2:7])
            s.inst_out @= concat(b6(0), shamt6, rd_full, b3(1), rd_full, b7(0x13))

          elif funct3 == b3(1):
            # C.FLDSP: fld rd, uimm[8:3](x2)
            uimm = concat(b3(0), c[2:5], c[12:13], c[5:7], b3(0))
            s.inst_out @= concat(uimm, b5(2), b3(3), rd_full, b7(0x07))

          elif funct3 == b3(2):
            # C.LWSP: lw rd, uimm[7:2](x2)
            uimm = concat(b4(0), c[2:4], c[12:13], c[4:7], b2(0))
            s.inst_out @= concat(uimm, b5(2), b3(2), rd_full, b7(0x03))

          elif funct3 == b3(3):
            # C.LDSP (RV64): ld rd, uimm[8:3](x2) (rd == 0 is reserved)
            if rd_full == b5(0):
              s.illegal @= b1(1)
              s.inst_out @= b32(0)
            else:
              uimm = concat(b3(0), c[2:5], c[12:13], c[5:7], b3(0))
              s.inst_out @= concat(uimm, b5(2), b3(3), rd_full, b7(0x03))

          elif funct3 == b3(4):
            if c[12:13] == b1(0):
              if rs2_full == b5(0):
                # C.JR: jalr x0, 0(rs1)
                if rd_full == b5(0):
                  s.illegal @= b1(1)
                  s.inst_out @= b32(0)
                else:
                  s.inst_out @= concat(b12(0), rd_full, b3(0), b5(0), b7(0x67))
              else:
                # C.MV: add rd, x0, rs2
                s.inst_out @= concat(b7(0), rs2_full, b5(0), b3(0), rd_full, b7(0x33))
            else:
              if rs2_full == b5(0):
                if rd_full == b5(0):
                  # C.EBREAK: ebreak
                  s.inst_out @= b32(0x00100073)
                else:
                  # C.JALR: jalr x1, 0(rs1)
                  s.inst_out @= concat(b12(0), rd_full, b3(0), b5(1), b7(0x67))
              else:
                # C.ADD: add rd, rd, rs2
                s.inst_out @= concat(b7(0), rs2_full, rd_full, b3(0), rd_full, b7(0x33))

          elif funct3 == b3(5):
            # C.FSDSP: fsd rs2, uimm[8:3](x2)
            uimm = concat(b3(0), c[7:10], c[10:13], b3(0))
            s.inst_out @= concat(uimm[5:12], rs2_full, b5(2), b3(3), uimm[0:5], b7(0x27))

          elif funct3 == b3(6):
            # C.SWSP: sw rs2, uimm[7:2](x2)
            uimm = concat(b4(0), c[7:9], c[9:13], b2(0))
            s.inst_out @= concat(uimm[5:12], rs2_full, b5(2), b3(2), uimm[0:5], b7(0x23))

          else:
            # C.SDSP (RV64): sd rs2, uimm[8:3](x2)
            uimm = concat(b3(0), c[7:10], c[10:13], b3(0))
            s.inst_out @= concat(uimm[5:12], rs2_full, b5(2), b3(3), uimm[0:5], b7(0x23))
