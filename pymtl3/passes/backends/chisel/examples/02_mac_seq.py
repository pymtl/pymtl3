"""
========================================================================
02_mac_seq.py
========================================================================
Example 2: Sequential Multiply-Accumulate (MAC) unit demonstrating
@update + @update_ff, explicit synchronous reset, internal comb Wire vs
registered OutPort backing registers, and 32-bit wrapping multiply.
"""
from pymtl3 import *


class MacUnitRTL(Component):
  def construct(s):
    s.en = InPort(Bits1)
    s.clear = InPort(Bits1)
    s.a = InPort(Bits32)
    s.b = InPort(Bits32)
    s.acc = OutPort(Bits32)
    s.prod = Wire(Bits32)

    @update
    def up_mul():
      s.prod @= s.a * s.b

    @update_ff
    def up_acc():
      if s.reset | s.clear:
        s.acc <<= 0
      elif s.en:
        s.acc <<= s.acc + s.prod
