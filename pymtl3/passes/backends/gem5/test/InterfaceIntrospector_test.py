"""
========================================================================
InterfaceIntrospector_test.py
========================================================================
Unit tests for PyMTL3 CL/RTL component interface introspection used by
Gem5SimObjectPass.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import pytest

from examples.ex03_proc.ProcCL import ProcCL
from examples.ex03_proc.ProcRTL import ProcRTL
from pymtl3 import *
from pymtl3.passes.backends.gem5 import inspect_component_interfaces
from pymtl3.stdlib.mem import (
    MemMasterIfcCL,
    MemMasterIfcRTL,
    MemMinionIfcCL,
    MemMinionIfcRTL,
    mk_mem_msg,
)
from pymtl3.stdlib.stream.ifcs import RecvIfcRTL as ValRdyRecvIfcRTL
from pymtl3.stdlib.stream.ifcs import SendIfcRTL as ValRdySendIfcRTL


class _DummyMinionRTL(Component):
  def construct(s, data_nbits=64):
    req_cls, resp_cls = mk_mem_msg(8, 32, data_nbits)
    s.mem = MemMinionIfcRTL(req_cls, resp_cls)
    s.cfg = InPort(Bits32)
    s.busy = OutPort(Bits1)


class _DummyVectorMasterRTL(Component):
  def construct(s):
    req_cls, resp_cls = mk_mem_msg(8, 64, 64)
    s.ports = [MemMasterIfcRTL(req_cls, resp_cls) for _ in range(2)]
    s.in_stream = ValRdyRecvIfcRTL(Bits32)
    s.out_stream = ValRdySendIfcRTL(Bits32)
    s.halted = OutPort(Bits1)


class _DummyMinionCL(Component):
  def construct(s):
    req_cls, resp_cls = mk_mem_msg(8, 32, 32)
    s.mem = MemMinionIfcCL(req_cls, resp_cls)


def test_introspect_proc_rtl():
  dut = ProcRTL()
  dut.elaborate()
  spec = inspect_component_interfaces(dut)

  assert spec.component_class_name == "ProcRTL"
  assert spec.is_pure_rtl is True
  assert spec.has_clk is True
  assert spec.has_reset is True

  master_names = [p.name for p in spec.mem_masters]
  assert master_names == ["dmem", "imem"]

  dmem = next(p for p in spec.mem_masters if p.name == "dmem")
  imem = next(p for p in spec.mem_masters if p.name == "imem")
  assert dmem.is_cl is False
  assert dmem.protocol == "enrdy"
  assert dmem.is_inst_port is False
  assert imem.is_inst_port is True

  # Verify MSB->LSB packed BitStruct layout of mk_mem_msg(8, 32, 32)
  # type_(4) | opaque(8) | addr(32) | len(2) | data(32) = 78 bits
  assert dmem.req_layout.total_nbits == 78
  assert dmem.req_layout.field_lo("data") == 0
  assert dmem.req_layout.field_width("data") == 32
  assert dmem.req_layout.field_lo("len") == 32
  assert dmem.req_layout.field_lo("addr") == 34
  assert dmem.req_layout.field_lo("opaque") == 66
  assert dmem.req_layout.field_lo("type_") == 74

  # MemRespMsg: type_(4) | opaque(8) | test(2) | len(2) | data(32) = 48 bits
  assert dmem.resp_layout.total_nbits == 48
  assert dmem.resp_layout.field_lo("data") == 0
  assert dmem.resp_layout.field_lo("test") == 34
  assert dmem.resp_layout.field_lo("opaque") == 36
  assert dmem.resp_layout.field_lo("type_") == 44

  assert [s.name for s in spec.stream_ins] == ["mngr2proc"]
  assert [s.name for s in spec.stream_outs] == ["proc2mngr"]
  assert [x.name for x in spec.xcel_masters] == ["xcel"]
  assert spec.commit_signal == "commit_inst"


def test_introspect_proc_cl():
  dut = ProcCL()
  dut.elaborate()
  spec = inspect_component_interfaces(dut)

  assert spec.component_class_name == "ProcCL"
  assert spec.is_pure_rtl is False

  master_names = [p.name for p in spec.mem_masters]
  assert master_names == ["dmem", "imem"]
  for p in spec.mem_masters:
    assert p.is_cl is True
    assert p.protocol == "cl"

  assert [s.name for s in spec.stream_ins] == ["mngr2proc"]
  assert spec.stream_ins[0].is_cl is True
  assert [s.name for s in spec.stream_outs] == ["proc2mngr"]
  assert spec.stream_outs[0].is_cl is True
  assert [x.name for x in spec.xcel_masters] == ["xcel"]
  assert spec.commit_signal == "commit_inst"


def test_introspect_minion_rtl_and_cl():
  dut_rtl = _DummyMinionRTL(data_nbits=64)
  dut_rtl.elaborate()
  spec_rtl = inspect_component_interfaces(dut_rtl)
  assert spec_rtl.is_pure_rtl is True
  assert len(spec_rtl.mem_minions) == 1
  assert spec_rtl.mem_minions[0].name == "mem"
  assert spec_rtl.mem_minions[0].req_layout.data_nbits == 64
  assert spec_rtl.mem_minions[0].req_layout.data_nbytes == 8
  assert [p.name for p in spec_rtl.scalar_ins] == ["cfg"]
  assert [p.name for p in spec_rtl.scalar_outs] == ["busy"]

  dut_cl = _DummyMinionCL()
  dut_cl.elaborate()
  spec_cl = inspect_component_interfaces(dut_cl)
  assert spec_cl.is_pure_rtl is False
  assert len(spec_cl.mem_minions) == 1
  assert spec_cl.mem_minions[0].is_cl is True


def test_introspect_vector_and_valrdy_streams():
  dut = _DummyVectorMasterRTL()
  dut.elaborate()
  spec = inspect_component_interfaces(dut)

  assert len(spec.mem_masters) == 1
  p = spec.mem_masters[0]
  assert p.is_vector is True
  assert p.vector_size == 2
  assert p.req_layout.addr_nbits == 64
  assert p.req_layout.data_nbits == 64

  assert len(spec.stream_ins) == 1
  assert spec.stream_ins[0].protocol == "valrdy"
  assert len(spec.stream_outs) == 1
  assert spec.stream_outs[0].protocol == "valrdy"
  assert spec.halt_signal == "halted"
