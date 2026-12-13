"""
========================================================================
01_alu_comb.py
========================================================================
Example 1: Combinational 32-bit ALU demonstrating PyMTL3 @update,
if/elif/else muxing, wrapping multiplication, dynamic shifts, slicing,
concatenation, and reduction operators translated to Chisel 7.
"""
from pymtl3 import *


class Alu4OpRTL(Component):
  def construct(s):
    s.a = InPort(Bits32)
    s.b = InPort(Bits32)
    s.op = InPort(Bits3)
    s.out = OutPort(Bits32)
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
        s.out @= s.a ^ s.b
      elif s.op == 4:
        s.out @= s.a << zext(s.b[0:5], 32)
      else:
        s.out @= s.a >> zext(s.b[0:5], 32)

      s.flags @= concat(reduce_and(s.out), reduce_or(s.out), reduce_xor(s.out))
