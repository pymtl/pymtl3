"""
========================================================================
InterfaceIntrospector.py
========================================================================
Introspects an elaborated PyMTL3 CL or RTL Component to discover all
top-level memory, stream, accelerator, and scalar interfaces and their
exact BitStruct field layouts for gem5 SimObject code generation.

Supports:
  - RTL and CL Memory Master interfaces -> gem5 RequestPort / VectorRequestPort
  - RTL and CL Memory Minion interfaces -> gem5 ResponsePort / VectorResponsePort
  - RTL (en/rdy and val/rdy) and CL Stream interfaces -> gem5 stimulus/sink queues
  - RTL and CL Xcel Master interfaces -> clean null-accelerator tie-off
  - Scalar InPort / OutPort -> gem5 Param.UInt64 / stats / halt detection

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from pymtl3.datatypes import Bits, is_bitstruct_class
from pymtl3.dsl import (
    CalleeIfcCL,
    CallerIfcCL,
    Component,
    InPort,
    Interface,
    OutPort,
)


# ------------------------------------------------------------------------
# Strongly typed interface specification dataclasses
# ------------------------------------------------------------------------

@dataclass
class BitFieldLayout:
  """LSB bit offset and width of a single field in a packed BitStruct."""
  name: str
  lo: int
  width: int


@dataclass
class MemMsgLayout:
  """Packed bit layout of a PyMTL3 MemReqMsg or MemRespMsg BitStruct."""
  total_nbits: int
  fields: Dict[str, BitFieldLayout] = field(default_factory=dict)

  def field_lo(self, name: str, default: int = 0) -> int:
    return self.fields[name].lo if name in self.fields else default

  def field_width(self, name: str, default: int = 0) -> int:
    return self.fields[name].width if name in self.fields else default

  @property
  def data_nbits(self) -> int:
    return self.field_width("data", 32)

  @property
  def data_nbytes(self) -> int:
    return max(1, self.data_nbits // 8)

  @property
  def addr_nbits(self) -> int:
    return self.field_width("addr", 32)

  @property
  def opaque_nbits(self) -> int:
    return self.field_width("opaque", 8)


@dataclass
class MemPortSpec:
  """Specification of a PyMTL3 memory interface mapped to a gem5 port."""
  name: str
  direction: str          # "master" (RequestPort) or "minion" (ResponsePort)
  is_cl: bool             # True for MemMasterIfcCL / MemMinionIfcCL
  protocol: str           # "cl", "enrdy", or "valrdy"
  is_vector: bool         # True if attribute is a list of interfaces
  vector_size: int        # 1 for scalar, len(list) for vector
  is_inst_port: bool      # True -> tag gem5 Requests with Request::INST_FETCH
  req_layout: MemMsgLayout
  resp_layout: MemMsgLayout
  req_type_cls: Any = None
  resp_type_cls: Any = None


@dataclass
class StreamPortSpec:
  """Specification of a PyMTL3 stream/control interface (e.g. mngr2proc)."""
  name: str
  direction: str          # "in" (host->DUT) or "out" (DUT->host)
  is_cl: bool
  protocol: str           # "cl", "enrdy", or "valrdy"
  nbits: int
  msg_type_cls: Any = None


@dataclass
class XcelPortSpec:
  """Specification of a PyMTL3 accelerator master interface (tied off when unused)."""
  name: str
  is_cl: bool
  protocol: str           # "cl", "enrdy", or "valrdy"
  req_nbits: int
  resp_nbits: int
  resp_type_cls: Any = None


@dataclass
class ScalarPortSpec:
  """Specification of a top-level scalar InPort or OutPort."""
  name: str
  direction: str          # "in" or "out"
  nbits: int


@dataclass
class ComponentInterfaceSpec:
  """Complete top-level interface specification of a PyMTL3 Component."""
  component_class_name: str
  module_path: str
  qualname: str
  is_pure_rtl: bool
  has_clk: bool
  has_reset: bool
  mem_masters: List[MemPortSpec] = field(default_factory=list)
  mem_minions: List[MemPortSpec] = field(default_factory=list)
  stream_ins: List[StreamPortSpec] = field(default_factory=list)
  stream_outs: List[StreamPortSpec] = field(default_factory=list)
  xcel_masters: List[XcelPortSpec] = field(default_factory=list)
  scalar_ins: List[ScalarPortSpec] = field(default_factory=list)
  scalar_outs: List[ScalarPortSpec] = field(default_factory=list)
  commit_signal: Optional[str] = None
  halt_signal: Optional[str] = None


# ------------------------------------------------------------------------
# Helpers for BitStruct / Bits width and packed layout extraction
# ------------------------------------------------------------------------

def get_dtype_nbits(dtype: Any) -> int:
  """Return total packed bitwidth of a Bits type or BitStruct class."""
  if dtype is None:
    return 32
  if isinstance(dtype, type) and issubclass(dtype, Bits):
    return int(dtype.nbits)
  if is_bitstruct_class(dtype):
    return sum(
        get_dtype_nbits(ft) for ft in dtype.__bitstruct_fields__.values()
    )
  if hasattr(dtype, "nbits"):
    return int(dtype.nbits)
  return 32


def extract_mem_msg_layout(msg_cls: Any) -> MemMsgLayout:
  """Compute exact LSB-to-MSB bit offsets matching PyMTL3 Verilog packing.

  PyMTL3 packs BitStruct fields in declaration order from MSB to LSB:
  the last declared field starts at bit 0, and earlier fields sit above it.
  """
  if msg_cls is None or not is_bitstruct_class(msg_cls):
    total = get_dtype_nbits(msg_cls)
    return MemMsgLayout(
        total_nbits=total,
        fields={"data": BitFieldLayout("data", 0, total)},
    )

  fields_dict: Dict[str, BitFieldLayout] = {}
  bit_offset = 0
  items = list(msg_cls.__bitstruct_fields__.items())
  for fname, ftype in reversed(items):
    w = get_dtype_nbits(ftype)
    fields_dict[fname] = BitFieldLayout(name=fname, lo=bit_offset, width=w)
    bit_offset += w

  return MemMsgLayout(total_nbits=bit_offset, fields=fields_dict)


# ------------------------------------------------------------------------
# Interface classification helpers
# ------------------------------------------------------------------------

def _get_rtl_channel_protocol(ifc: Interface) -> Optional[Tuple[str, str, Any]]:
  """Classify a single RTL unidirectional channel interface.

  Returns ``(direction, protocol, msg_type)`` where:
    - direction is ``"out"`` (DUT sends) or ``"in"`` (DUT receives)
    - protocol is ``"enrdy"`` or ``"valrdy"``
  Returns ``None`` if *ifc* is not a recognized RTL stream channel.
  """
  if not isinstance(ifc, Interface):
    return None

  has_msg = hasattr(ifc, "msg") and isinstance(ifc.msg, (InPort, OutPort))
  has_rdy = hasattr(ifc, "rdy") and isinstance(ifc.rdy, (InPort, OutPort))
  if not (has_msg and has_rdy):
    return None

  if hasattr(ifc, "en") and isinstance(ifc.en, (InPort, OutPort)):
    proto = "enrdy"
    ctrl_port = ifc.en
  elif hasattr(ifc, "val") and isinstance(ifc.val, (InPort, OutPort)):
    proto = "valrdy"
    ctrl_port = ifc.val
  else:
    return None

  direction = "out" if isinstance(ctrl_port, OutPort) else "in"
  msg_type = getattr(ifc.msg, "_dsl", None)
  msg_dtype = msg_type.Type if msg_type is not None else None
  return (direction, proto, msg_dtype)


def _is_mem_msg_struct(msg_cls: Any) -> bool:
  """Return True if *msg_cls* looks like a PyMTL3 MemReqMsg / MemRespMsg."""
  if msg_cls is None or not is_bitstruct_class(msg_cls):
    return False
  fnames = set(msg_cls.__bitstruct_fields__.keys())
  return {"type_", "addr", "data"}.issubset(fnames) or {
      "type_", "data"
  }.issubset(fnames)


def _is_xcel_ifc(ifc: Interface) -> bool:
  """Return True if *ifc* is a PyMTL3 accelerator master/minion interface."""
  cls_names = [c.__name__ for c in type(ifc).__mro__]
  return any("Xcel" in name for name in cls_names)


def _classify_req_resp_pair(
    name: str,
    ifc: Interface,
    inst_ports_override: List[str],
) -> Optional[Any]:
  """Classify a bidirectional req/resp Interface (MemMaster, MemMinion, Xcel)."""
  if not isinstance(ifc, Interface):
    return None
  if not (hasattr(ifc, "req") and hasattr(ifc, "resp")):
    return None

  req_attr = ifc.req
  resp_attr = ifc.resp

  # Check Xcel interface first (e.g., ProcRTL.xcel / ProcCL.xcel)
  if _is_xcel_ifc(ifc):
    if isinstance(req_attr, CallerIfcCL) and isinstance(resp_attr, CalleeIfcCL):
      req_cls = getattr(ifc, "ReqType", None)
      resp_cls = getattr(ifc, "RespType", None)
      return XcelPortSpec(
          name=name,
          is_cl=True,
          protocol="cl",
          req_nbits=get_dtype_nbits(req_cls),
          resp_nbits=get_dtype_nbits(resp_cls),
          resp_type_cls=resp_cls,
      )
    req_rtl = _get_rtl_channel_protocol(req_attr)
    resp_rtl = _get_rtl_channel_protocol(resp_attr)
    if req_rtl and resp_rtl and req_rtl[0] == "out" and resp_rtl[0] == "in":
      return XcelPortSpec(
          name=name,
          is_cl=False,
          protocol=req_rtl[1],
          req_nbits=get_dtype_nbits(req_rtl[2]),
          resp_nbits=get_dtype_nbits(resp_rtl[2]),
          resp_type_cls=resp_rtl[2],
      )
    return None

  # Check CL memory interface (MemMasterIfcCL / MemMinionIfcCL / MasterIfcCL)
  if isinstance(req_attr, (CallerIfcCL, CalleeIfcCL)) and isinstance(
      resp_attr, (CallerIfcCL, CalleeIfcCL)
  ):
    req_cls = getattr(ifc, "ReqType", None)
    resp_cls = getattr(ifc, "RespType", None)
    if isinstance(req_attr, CallerIfcCL) and isinstance(resp_attr, CalleeIfcCL):
      direction = "master"
    elif isinstance(req_attr, CalleeIfcCL) and isinstance(resp_attr, CallerIfcCL):
      direction = "minion"
    else:
      return None

    is_inst = _infer_is_inst_port(name, direction, inst_ports_override)
    return MemPortSpec(
        name=name,
        direction=direction,
        is_cl=True,
        protocol="cl",
        is_vector=False,
        vector_size=1,
        is_inst_port=is_inst,
        req_layout=extract_mem_msg_layout(req_cls),
        resp_layout=extract_mem_msg_layout(resp_cls),
        req_type_cls=req_cls,
        resp_type_cls=resp_cls,
    )

  # Check RTL memory interface (MemMasterIfcRTL / MemMinionIfcRTL)
  req_rtl = _get_rtl_channel_protocol(req_attr)
  resp_rtl = _get_rtl_channel_protocol(resp_attr)
  if req_rtl and resp_rtl:
    req_dir, req_proto, req_cls = req_rtl
    resp_dir, resp_proto, resp_cls = resp_rtl
    if req_proto != resp_proto:
      raise ValueError(
          f"Memory interface '{name}' mixes mismatched req/resp protocols "
          f"({req_proto!r} vs {resp_proto!r})"
      )
    if req_dir == "out" and resp_dir == "in":
      direction = "master"
    elif req_dir == "in" and resp_dir == "out":
      direction = "minion"
    else:
      return None

    # Accept explicit Mem*Ifc classes or any req/resp pair with MemMsg structs
    cls_names = [c.__name__ for c in type(ifc).__mro__]
    is_mem_cls = any("Mem" in cname or "MasterIfc" in cname or "MinionIfc" in cname
                     for cname in cls_names)
    if is_mem_cls or _is_mem_msg_struct(req_cls):
      is_inst = _infer_is_inst_port(name, direction, inst_ports_override)
      return MemPortSpec(
          name=name,
          direction=direction,
          is_cl=False,
          protocol=req_proto,
          is_vector=False,
          vector_size=1,
          is_inst_port=is_inst,
          req_layout=extract_mem_msg_layout(req_cls),
          resp_layout=extract_mem_msg_layout(resp_cls),
          req_type_cls=req_cls,
          resp_type_cls=resp_cls,
      )

  return None


def _infer_is_inst_port(
    name: str, direction: str, inst_ports_override: List[str]
) -> bool:
  if direction != "master":
    return False
  if inst_ports_override:
    return name in inst_ports_override
  lower = name.lower()
  return "imem" in lower or "inst" in lower or "icache" in lower


def _check_is_pure_rtl(top: Component) -> bool:
  """Return True if *top* and its entire hierarchy contain only RTL constructs."""
  from pymtl3.dsl.Connectable import MethodPort
  if top.get_all_update_once():
    return False
  if top.get_all_object_filter(lambda x: isinstance(x, MethodPort)):
    return False
  return True


# ------------------------------------------------------------------------
# Main entry point
# ------------------------------------------------------------------------

def inspect_component_interfaces(
    top: Component,
    inst_ports: Optional[List[str]] = None,
    commit_signal: str = "",
    halt_signal: str = "",
) -> ComponentInterfaceSpec:
  """Inspect an elaborated PyMTL3 Component and return its interface spec."""
  inst_ports_override = list(inst_ports or [])
  cls = type(top)

  spec = ComponentInterfaceSpec(
      component_class_name=cls.__name__,
      module_path=cls.__module__,
      qualname=cls.__qualname__,
      is_pure_rtl=_check_is_pure_rtl(top),
      has_clk=hasattr(top, "clk") and isinstance(top.clk, InPort),
      has_reset=hasattr(top, "reset") and isinstance(top.reset, InPort),
  )

  # Inspect top-level attributes in deterministic sorted order.
  for name in sorted(top.__dict__.keys()):
    if name.startswith("_") or name in ("clk", "reset"):
      continue
    attr = top.__dict__[name]

    # 1. Vector/list of memory interfaces (e.g. s.ifc = [MemMasterIfcRTL(...), ...])
    if isinstance(attr, list) and attr and isinstance(attr[0], Interface):
      first = _classify_req_resp_pair(name, attr[0], inst_ports_override)
      if isinstance(first, MemPortSpec):
        first.is_vector = True
        first.vector_size = len(attr)
        if first.direction == "master":
          spec.mem_masters.append(first)
        else:
          spec.mem_minions.append(first)
        continue

    # 2. Bidirectional req/resp Interface (MemMaster, MemMinion, XcelMaster)
    if isinstance(attr, Interface):
      classified = _classify_req_resp_pair(name, attr, inst_ports_override)
      if isinstance(classified, MemPortSpec):
        if classified.direction == "master":
          spec.mem_masters.append(classified)
        else:
          spec.mem_minions.append(classified)
        continue
      if isinstance(classified, XcelPortSpec):
        spec.xcel_masters.append(classified)
        continue

      # 3. Unidirectional RTL stream interface (RecvIfcRTL / SendIfcRTL / IStream / OStream)
      rtl_chan = _get_rtl_channel_protocol(attr)
      if rtl_chan is not None:
        direction, proto, msg_cls = rtl_chan
        stream_spec = StreamPortSpec(
            name=name,
            direction=direction,
            is_cl=False,
            protocol=proto,
            nbits=get_dtype_nbits(msg_cls),
            msg_type_cls=msg_cls,
        )
        if direction == "in":
          spec.stream_ins.append(stream_spec)
        else:
          spec.stream_outs.append(stream_spec)
        continue

    # 4. Unidirectional CL stream interface (CalleeIfcCL / CallerIfcCL)
    if isinstance(attr, CalleeIfcCL):
      msg_cls = getattr(attr, "Type", None)
      spec.stream_ins.append(
          StreamPortSpec(
              name=name,
              direction="in",
              is_cl=True,
              protocol="cl",
              nbits=get_dtype_nbits(msg_cls),
              msg_type_cls=msg_cls,
          )
      )
      continue

    if isinstance(attr, CallerIfcCL):
      msg_cls = getattr(attr, "Type", None)
      spec.stream_outs.append(
          StreamPortSpec(
              name=name,
              direction="out",
              is_cl=True,
              protocol="cl",
              nbits=get_dtype_nbits(msg_cls),
              msg_type_cls=msg_cls,
          )
      )
      continue

    # 5. Scalar InPort / OutPort
    if isinstance(attr, InPort):
      nbits = get_dtype_nbits(attr._dsl.Type)
      spec.scalar_ins.append(ScalarPortSpec(name=name, direction="in", nbits=nbits))
      continue

    if isinstance(attr, OutPort):
      nbits = get_dtype_nbits(attr._dsl.Type)
      spec.scalar_outs.append(ScalarPortSpec(name=name, direction="out", nbits=nbits))
      continue

  # Resolve commit_signal and halt_signal
  out_names = {p.name for p in spec.scalar_outs}
  if commit_signal:
    if commit_signal not in out_names:
      raise ValueError(
          f"Configured commit_signal '{commit_signal}' not found among "
          f"scalar OutPorts: {sorted(out_names)}"
      )
    spec.commit_signal = commit_signal
  elif "commit_inst" in out_names:
    spec.commit_signal = "commit_inst"

  if halt_signal:
    if halt_signal not in out_names:
      raise ValueError(
          f"Configured halt_signal '{halt_signal}' not found among "
          f"scalar OutPorts: {sorted(out_names)}"
      )
    spec.halt_signal = halt_signal
  elif "halted" in out_names:
    spec.halt_signal = "halted"

  return spec
