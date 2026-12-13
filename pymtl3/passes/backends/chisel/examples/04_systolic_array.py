"""
========================================================================
04_systolic_array.py
========================================================================
Example 4: 2x2 Systolic MAC Array demonstrating 2D subcomponent arrays
(Seq.fill), nested for-loops with TmpVar XOR accumulators, structural
mesh wiring, and compile-time integer loop arithmetic.
"""
from pymtl3 import *


class SystolicPE(Component):
  def construct(s):
    s.a_in = InPort(Bits32)
    s.b_in = InPort(Bits32)
    s.a_out = OutPort(Bits32)
    s.b_out = OutPort(Bits32)
    s.acc = OutPort(Bits32)
    s.prod = Wire(Bits32)

    @update
    def up_mul():
      s.prod @= s.a_in * s.b_in

    @update_ff
    def up_pe():
      if s.reset:
        s.a_out <<= 0
        s.b_out <<= 0
        s.acc <<= 0
      else:
        s.a_out <<= s.a_in
        s.b_out <<= s.b_in
        s.acc <<= s.acc + s.prod


class Systolic2x2RTL(Component):
  def construct(s, dim=2):
    s.row_in = [InPort(Bits32) for _ in range(dim)]
    s.col_in = [InPort(Bits32) for _ in range(dim)]
    s.digest = OutPort(Bits32)

    s.pes = [[SystolicPE() for _ in range(dim)] for _ in range(dim)]

    for r in range(dim):
      s.pes[r][0].a_in //= s.row_in[r]
      for c in range(dim - 1):
        s.pes[r][c + 1].a_in //= s.pes[r][c].a_out

    for c in range(dim):
      s.pes[0][c].b_in //= s.col_in[c]
      for r in range(dim - 1):
        s.pes[r + 1][c].b_in //= s.pes[r][c].b_out

    @update
    def up_digest():
      acc = Bits32(0)
      for r in range(dim):
        for c in range(dim):
          acc = acc ^ s.pes[r][c].acc
      s.digest @= acc
