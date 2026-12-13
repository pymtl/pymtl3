"""
========================================================================
03_bitstruct_ifc.py
========================================================================
Example 3: Streaming pipeline stage demonstrating @bitstruct -> Chisel
Bundle, RecvIfcRTL/SendIfcRTL interface flattening, RegRst/RegEnRst
hierarchy, struct construction/field access, and packed top-level ports.
"""
from pymtl3 import *
from pymtl3.stdlib.basic_rtl import RegEnRst, RegRst
from pymtl3.stdlib.ifcs import RecvIfcRTL, SendIfcRTL


@bitstruct
class PacketMsg:
  tag: Bits4
  addr: Bits12
  data: Bits16


class PacketPipeRTL(Component):
  def construct(s):
    s.recv = RecvIfcRTL(PacketMsg)
    s.send = SendIfcRTL(PacketMsg)

    s.buf_val = RegRst(Bits1, reset_value=0)
    s.buf_msg = RegEnRst(PacketMsg, reset_value=PacketMsg(0, 0, 0))

    s.recv.rdy //= lambda: ~s.buf_val.out | s.send.rdy
    s.send.en //= lambda: s.buf_val.out & s.send.rdy
    s.send.msg //= s.buf_msg.out

    @update
    def up_ctrl():
      s.buf_msg.en @= s.recv.en & s.recv.rdy
      s.buf_msg.in_ @= PacketMsg(
          s.recv.msg.tag ^ Bits4(0x5),
          s.recv.msg.addr + Bits12(1),
          s.recv.msg.data ^ Bits16(0x00ff),
      )
      if s.recv.en & s.recv.rdy:
        s.buf_val.in_ @= 1
      elif s.send.rdy:
        s.buf_val.in_ @= 0
      else:
        s.buf_val.in_ @= s.buf_val.out
