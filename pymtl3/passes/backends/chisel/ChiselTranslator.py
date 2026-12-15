"""
========================================================================
ChiselTranslator.py
========================================================================
Translates a PyMTL3 RTL component hierarchy (using PyMTL3's type-checked
Structural RTLIR L4 and Behavioral RTLIR L5) into idiomatic, standard
Chisel (Scala) source code compatible with Chisel 6/7 + CIRCT firtool.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
from collections import defaultdict
import math

from pymtl3.passes.backends.generic.structural.StructuralTranslatorL1 import (
    gen_connections,
)
from pymtl3.passes.backends.verilog.util.utility import get_component_unique_name
from pymtl3.passes.rtlir import BehavioralRTLIR as bir
from pymtl3.passes.rtlir import RTLIRDataType as rdt
from pymtl3.passes.rtlir import RTLIRType as rt
from pymtl3.passes.rtlir import StructuralRTLIRSignalExpr as sexp
from pymtl3.passes.rtlir.behavioral.BehavioralRTLIRGenL5Pass import (
    BehavioralRTLIRGenL5Pass,
)
from pymtl3.passes.rtlir.behavioral.BehavioralRTLIRTypeCheckL5Pass import (
    BehavioralRTLIRTypeCheckL5Pass,
)
from pymtl3.passes.rtlir.RTLIRPass import RTLIRPass
from pymtl3.passes.rtlir.structural.StructuralRTLIRGenL4Pass import (
    StructuralRTLIRGenL4Pass,
)
from pymtl3.passes.rtlir.util.utility import get_ordered_upblks, get_ordered_update_ff

# Scala + Chisel RawModule reserved identifiers that must be backtick-escaped
SCALA_RESERVED = frozenset({
    "abstract", "case", "catch", "class", "def", "do", "else", "enum",
    "export", "extends", "false", "final", "finally", "for", "forSome",
    "given", "if", "implicit", "import", "lazy", "macro", "match", "new",
    "null", "object", "override", "package", "private", "protected",
    "return", "sealed", "super", "then", "this", "throw", "trait", "true",
    "try", "type", "val", "var", "while", "with", "yield",
    # Chisel RawModule member names that collide with port/wire vals
    "name", "desiredName", "clock", "io",
})


def _esc(name: str) -> str:
  """Escape Scala/Chisel reserved identifiers using backticks."""
  if name in SCALA_RESERVED:
    return f"`{name}`"
  return name


def _u_lit(nbits: int, val: int) -> str:
  """Format a Chisel UInt literal matching exact bitwidth."""
  v = int(val)
  if v < 0:
    v = v & ((1 << nbits) - 1)
  if nbits <= 64 and v <= 0x7fffffff:
    return f"{v}.U({nbits}.W)"
  return f'"h{v:x}".U({nbits}.W)'


def _dtype_nbits(dtype) -> int:
  if isinstance(dtype, rdt.Bool):
    return 1
  if isinstance(dtype, rdt.Vector):
    return dtype.get_length()
  if isinstance(dtype, rdt.Struct):
    return dtype.get_length()
  if isinstance(dtype, rdt.PackedArray):
    n = 1
    for d in dtype.get_dim_sizes():
      n *= d
    return n * _dtype_nbits(dtype.get_sub_dtype())
  raise TypeError(f"Unsupported RTLIR dtype for bitwidth: {dtype}")


def _chisel_dtype(dtype, struct_registry: dict) -> str:
  """Convert an RTLIRDataType to a Chisel Data type expression."""
  if isinstance(dtype, rdt.Bool):
    return "UInt(1.W)"
  if isinstance(dtype, rdt.Vector):
    return f"UInt({dtype.get_length()}.W)"
  if isinstance(dtype, rdt.Struct):
    sname = _register_struct(dtype, struct_registry)
    return f"new {sname}"
  if isinstance(dtype, rdt.PackedArray):
    inner = _chisel_dtype(dtype.get_sub_dtype(), struct_registry)
    res = inner
    for dim in reversed(dtype.get_dim_sizes()):
      res = f"Vec({dim}, {res})"
    return res
  raise TypeError(f"Unsupported RTLIR data type: {dtype}")


def _scala_data_type(dtype, dims, struct_registry: dict) -> str:
  """Return the Scala static type name for a Chisel Data declaration (for traits)."""
  if isinstance(dtype, (rdt.Bool, rdt.Vector)):
    base = "UInt"
  elif isinstance(dtype, rdt.Struct):
    base = _register_struct(dtype, struct_registry)
  elif isinstance(dtype, rdt.PackedArray):
    base = _scala_data_type(dtype.get_sub_dtype(), dtype.get_dim_sizes(), struct_registry)
  else:
    base = "Data"
  res = base
  for _ in dims:
    res = f"Vec[{res}]"
  return res


def _chisel_array_wrapped(base_type: str, dims) -> str:
  """Wrap a Chisel type in nested Vec(d0, Vec(d1, base_type))."""
  res = base_type
  for dim in reversed(dims):
    res = f"Vec({dim}, {res})"
  return res


def _register_struct(dtype: rdt.Struct, registry: dict) -> str:
  """Register a BitStruct and all nested BitStructs in topological order."""
  sname = dtype.get_name()
  if sname in registry:
    return sname
  # Register dependencies first
  for _fname, fdtype in dtype.get_all_properties().items():
    if isinstance(fdtype, rdt.Struct):
      _register_struct(fdtype, registry)
    elif isinstance(fdtype, rdt.PackedArray):
      sub = fdtype.get_sub_dtype()
      if isinstance(sub, rdt.Struct):
        _register_struct(sub, registry)
  registry[sname] = dtype
  return sname


def _chisel_const_value(dtype, dims, val, struct_registry: dict) -> str:
  """Emit a Chisel constant value (UInt literal, Bundle literal, or VecInit)."""
  if dims:
    elems = [_chisel_const_value(dtype, dims[1:], val[i], struct_registry)
             for i in range(dims[0])]
    return f"VecInit({', '.join(elems)})"
  if isinstance(dtype, rdt.Bool):
    return _u_lit(1, 1 if val else 0)
  if isinstance(dtype, rdt.Vector):
    return _u_lit(dtype.get_length(), val)
  if isinstance(dtype, rdt.Struct):
    sname = _register_struct(dtype, struct_registry)
    # Pack struct fields in MSB->LSB order and cast via asTypeOf
    parts = []
    for fname, fdtype in dtype.get_all_properties().items():
      fval = getattr(val, fname)
      parts.append(_chisel_const_packed_bits(fdtype, fval))
    packed = parts[0] if len(parts) == 1 else f"Cat({', '.join(parts)})"
    return f"{packed}.asTypeOf(new {sname})"
  if isinstance(dtype, rdt.PackedArray):
    return _chisel_const_value(dtype.get_sub_dtype(), dtype.get_dim_sizes(), val, struct_registry)
  raise TypeError(f"Unsupported constant dtype: {dtype}")


def _chisel_const_packed_bits(dtype, val) -> str:
  if isinstance(dtype, rdt.Bool):
    return _u_lit(1, 1 if val else 0)
  if isinstance(dtype, rdt.Vector):
    return _u_lit(dtype.get_length(), val)
  if isinstance(dtype, rdt.Struct):
    parts = [_chisel_const_packed_bits(ft, getattr(val, fn))
             for fn, ft in dtype.get_all_properties().items()]
    return parts[0] if len(parts) == 1 else f"Cat({', '.join(parts)})"
  if isinstance(dtype, rdt.PackedArray):
    dims = dtype.get_dim_sizes()
    sub = dtype.get_sub_dtype()
    def _pack_arr(d, a):
      if not d:
        return _chisel_const_packed_bits(sub, a)
      # PyMTL3 packs array element 0 at LSB (so reverse for Cat MSB->LSB)
      items = [_pack_arr(d[1:], a[i]) for i in reversed(range(d[0]))]
      return items[0] if len(items) == 1 else f"Cat({', '.join(items)})"
    return _pack_arr(dims, val)
  raise TypeError(f"Unsupported packed const dtype: {dtype}")


def _flatten_interface_ports(prefix: str, ifc_rtype, outer_dims, struct_registry: dict):
  """Flatten a PyMTL3 Interface (possibly nested / array) into a list of
  (flat_port_name, direction, chisel_type_str, port_rtype, total_dims)."""
  result = []
  for prop_name, prop_rtype in ifc_rtype.get_all_properties_packed():
    if isinstance(prop_rtype, rt.Array):
      prop_dims = prop_rtype.get_dim_sizes()
      sub_rtype = prop_rtype.get_sub_type()
    else:
      prop_dims = []
      sub_rtype = prop_rtype
    full_name = f"{prefix}__{prop_name}"
    comb_dims = list(outer_dims) + list(prop_dims)
    if isinstance(sub_rtype, rt.Port):
      base_ty = _chisel_dtype(sub_rtype.get_dtype(), struct_registry)
      full_ty = _chisel_array_wrapped(base_ty, comb_dims) if comb_dims else base_ty
      result.append((full_name, sub_rtype.get_direction(), full_ty, sub_rtype, comb_dims))
    elif isinstance(sub_rtype, rt.InterfaceView):
      result.extend(_flatten_interface_ports(full_name, sub_rtype, comb_dims, struct_registry))
  return result


# =========================================================================
# AST Analysis Helpers for Chisel Lowering
# =========================================================================

def _extract_root_lhs_name(expr) -> str:
  """Find the component-level signal/port/wire/interface name written by a BehavioralRTLIR LHS."""
  if isinstance(expr, bir.Attribute):
    if isinstance(expr.value, bir.Base):
      return expr.attr
    # Check if expr.value is an interface path: s.ifc.port -> ifc__port
    if isinstance(expr.value.Type, rt.InterfaceView):
      parent = _extract_root_lhs_name(expr.value)
      return f"{parent}__{expr.attr}"
    if isinstance(expr.value.Type, rt.Component) and not isinstance(expr.value, bir.Base):
      parent = _extract_root_lhs_name(expr.value)
      return f"{parent}__{expr.attr}"
    # Struct field access: root is the struct signal itself
    return _extract_root_lhs_name(expr.value)
  if isinstance(expr, (bir.Index, bir.Slice)):
    return _extract_root_lhs_name(expr.value)
  if isinstance(expr, bir.TmpVar):
    return f"__tmpvar__{expr.upblk_name}_{expr.name}"
  return ""


def _collect_seq_targets(seq_upblks) -> set:
  """Collect root signal names assigned in any @update_ff (SeqUpblk) block."""
  targets = set()

  def walk_stmts(stmts):
    for stmt in stmts:
      if isinstance(stmt, bir.Assign):
        for tgt in stmt.targets:
          root = _extract_root_lhs_name(tgt)
          if root:
            targets.add(root)
      elif isinstance(stmt, bir.If):
        walk_stmts(stmt.body)
        walk_stmts(stmt.orelse)
      elif isinstance(stmt, bir.For):
        walk_stmts(stmt.body)

  for _blk, ir in seq_upblks:
    walk_stmts(ir.body)
  return targets


def _collect_behavioral_slice_targets(upblks) -> set:
  """Collect root signal names written via bit/part Slice or bit-Index on LHS in @update."""
  slice_targets = set()

  def is_bit_write(tgt):
    if isinstance(tgt, bir.Slice):
      return True
    if isinstance(tgt, bir.Index) and isinstance(tgt.value.Type, rt.Signal) and \
       isinstance(tgt.value.Type.get_dtype(), rdt.Vector):
      return True
    return False

  def walk_stmts(stmts):
    for stmt in stmts:
      if isinstance(stmt, bir.Assign):
        for tgt in stmt.targets:
          if is_bit_write(tgt):
            root = _extract_root_lhs_name(tgt)
            if root:
              slice_targets.add(root)
      elif isinstance(stmt, bir.If):
        walk_stmts(stmt.body)
        walk_stmts(stmt.orelse)
      elif isinstance(stmt, bir.For):
        walk_stmts(stmt.body)

  for _blk, ir in upblks:
    walk_stmts(ir.body)
  return slice_targets


def _collect_when_assigned_tmpvars(upblks) -> set:
  """Find TmpVars assigned inside an `if`/`else` (hardware `when`) block."""
  when_tmps = set()

  def walk(stmts, in_if):
    for stmt in stmts:
      if isinstance(stmt, bir.Assign):
        if in_if:
          for tgt in stmt.targets:
            if isinstance(tgt, bir.TmpVar):
              when_tmps.add((tgt.upblk_name, tgt.name))
      elif isinstance(stmt, bir.If):
        walk(stmt.body, True)
        walk(stmt.orelse, True)
      elif isinstance(stmt, bir.For):
        walk(stmt.body, in_if)

  for _blk, ir in upblks:
    walk(ir.body, False)
  return when_tmps


# =========================================================================
# Structural Signal Expression -> Chisel Expression Translator
# =========================================================================

class _StructuralExprToChisel:
  """Lowers StructuralRTLIRSignalExpr trees into Chisel signal expressions."""

  def __init__(self, struct_registry: dict, subcomp_names: set):
    self.struct_registry = struct_registry
    self.subcomp_names = subcomp_names

  def lower(self, expr) -> str:
    if isinstance(expr, sexp.CurComp):
      return ""
    if isinstance(expr, sexp.ConstInstance):
      dtype = expr.get_rtype().get_dtype()
      return _chisel_const_value(dtype, [], expr.get_value(), self.struct_registry)
    if isinstance(expr, sexp.CurCompAttr):
      return _esc(expr.get_attr())
    if isinstance(expr, sexp.SubCompAttr):
      base = self.lower(expr.get_base())
      attr = expr.get_attr()
      # Subcomponent port: sub.port or sub(i).port
      return f"{base}.{_esc(attr)}"
    if isinstance(expr, sexp.InterfaceAttr):
      # Flattened interface port on either current comp or subcomp:
      # Walk up to find the base (CurComp vs SubComp) and collect indices!
      return self._lower_ifc_chain(expr)
    if isinstance(expr, sexp.StructAttr):
      base = self.lower(expr.get_base())
      return f"{base}.{_esc(expr.get_attr())}"
    if isinstance(expr, (sexp.PortIndex, sexp.WireIndex, sexp.ConstIndex,
                         sexp.PackedIndex, sexp.ComponentIndex)):
      base = self.lower(expr.get_base())
      idx = expr.get_index()
      return f"{base}({idx})"
    if isinstance(expr, sexp.InterfaceViewIndex):
      # Should normally be consumed by _lower_ifc_chain, fallback:
      base = self.lower(expr.get_base())
      return f"{base}({expr.get_index()})"
    if isinstance(expr, sexp.BitSelection):
      base = self.lower(expr.get_base())
      idx = expr.get_index()
      return f"{base}({idx})"
    if isinstance(expr, sexp.PartSelection):
      base = self.lower(expr.get_base())
      lo, hi = expr.get_slice()
      return f"{base}({hi - 1}, {lo})"
    raise TypeError(f"Unsupported StructuralRTLIRSignalExpr: {type(expr).__name__}")

  def _lower_ifc_chain(self, expr) -> str:
    """Flatten nested IfcAttr / IfcIndex into `<owner><ifc>__<port>(idx0)(idx1)`."""
    attrs = []
    indices = []
    cur = expr
    while True:
      if isinstance(cur, sexp.InterfaceAttr):
        attrs.append(cur.get_attr())
        cur = cur.get_base()
      elif isinstance(cur, sexp.InterfaceViewIndex):
        indices.append(cur.get_index())
        cur = cur.get_base()
      elif isinstance(cur, sexp.CurCompAttr):
        attrs.append(cur.get_attr())
        owner = ""
        break
      elif isinstance(cur, sexp.SubCompAttr):
        attrs.append(cur.get_attr())
        sub_base = self.lower(cur.get_base())
        owner = f"{sub_base}."
        break
      else:
        owner = self.lower(cur) + "."
        break

    attrs.reverse()
    indices.reverse()
    flat_name = _esc("__".join(attrs))
    idx_str = "".join(f"({i})" for i in indices)
    return f"{owner}{flat_name}{idx_str}"


# =========================================================================
# Behavioral RTLIR -> Chisel Statement & Expression Translator
# =========================================================================

class _BehavioralToChisel(bir.BehavioralRTLIRNodeVisitor):
  """Lowers BehavioralRTLIR CombUpblk / SeqUpblk to idiomatic Chisel statements."""

  def __init__(self, struct_registry: dict, seq_port_regs: dict,
               when_tmps: set, slice_wire_vecs: dict, blk):
    self.struct_registry = struct_registry
    self.seq_port_regs = seq_port_regs      # port_name -> _reg_<port_name>
    self.when_tmps = when_tmps              # set of (upblk_name, var_name)
    self.slice_wire_vecs = slice_wire_vecs  # wire_name -> (vec_name, nbits)
    self.blk = blk
    self.in_seq = False
    self.in_lhs = False

  def translate_upblk(self, ir) -> list:
    self.in_seq = isinstance(ir, bir.SeqUpblk)
    lines = []
    for stmt in ir.body:
      lines.extend(self.visit(stmt))
    return lines

  def _node_nbits(self, node) -> int:
    t = getattr(node, "Type", None)
    if t is None:
      return 0
    if isinstance(t, rt.Signal):
      return _dtype_nbits(t.get_dtype())
    if isinstance(t, rt.Const):
      return _dtype_nbits(t.get_dtype())
    return 0

  def _is_struct_node(self, node) -> bool:
    t = getattr(node, "Type", None)
    if isinstance(t, (rt.Signal, rt.Const)):
      return isinstance(t.get_dtype(), rdt.Struct)
    return False

  def _as_bool(self, expr_str: str, node) -> str:
    # Ensure condition is a Chisel Bool
    if isinstance(node, bir.Compare):
      # Compare already produces a Bool before .asUInt; unwrap if needed
      return f"({expr_str} =/= 0.U)"
    return f"({expr_str} =/= 0.U)"

  # -----------------------------------------------------------------------
  # Statements
  # -----------------------------------------------------------------------

  def visit_Assign(self, node: bir.Assign):
    lines = []
    val_str = self.visit(node.value)
    val_is_struct = self._is_struct_node(node.value)

    for tgt in node.targets:
      # Case 1: Behavioral bit/slice assignment on LHS (e.g. s.x[lo:hi] @= v)
      if isinstance(tgt, bir.Slice):
        root = _extract_root_lhs_name(tgt)
        if root in self.slice_wire_vecs:
          vec_name, _w = self.slice_wire_vecs[root]
          lo = self._static_int(tgt.lower)
          hi = self._static_int(tgt.upper)
          width = hi - lo
          rhs = f"({val_str})"
          for bi in range(width):
            lines.append(f"{vec_name}({lo + bi}) := {rhs}({bi})")
          continue
      if isinstance(tgt, bir.Index) and isinstance(tgt.value.Type, rt.Signal) and \
         isinstance(tgt.value.Type.get_dtype(), rdt.Vector):
        root = _extract_root_lhs_name(tgt)
        if root in self.slice_wire_vecs:
          vec_name, _w = self.slice_wire_vecs[root]
          idx_s = self._visit_index_expr(tgt.idx)
          lines.append(f"{vec_name}({idx_s}) := ({val_str})(0)")
          continue

      # Case 2: Scalar TmpVar (Scala `var` using `=` vs hardware `Wire` using `:=`)
      if isinstance(tgt, bir.TmpVar) and (tgt.upblk_name, tgt.name) not in self.when_tmps:
        tname = f"__tmpvar__{tgt.upblk_name}_{tgt.name}"
        tgt_nb = self._node_nbits(tgt)
        val_nb = self._node_nbits(node.value)
        rhs = val_str
        if tgt_nb and val_nb and val_nb > tgt_nb:
          rhs = f"({rhs})({tgt_nb - 1}, 0)"
        lines.append(f"{tname} = {rhs}")
        continue

      # Case 3: Normal Chisel hardware connection `lhs := rhs`
      self.in_lhs = True
      lhs_str = self.visit(tgt)
      self.in_lhs = False

      tgt_is_struct = self._is_struct_node(tgt)
      tgt_nb = self._node_nbits(tgt)
      val_nb = self._node_nbits(node.value)

      rhs = val_str
      if tgt_is_struct and not val_is_struct:
        rhs = f"({rhs}).asTypeOf({lhs_str})"
      elif not tgt_is_struct and val_is_struct:
        rhs = f"({rhs}).asUInt"
      elif not tgt_is_struct and tgt_nb and val_nb and val_nb > tgt_nb:
        rhs = f"({rhs})({tgt_nb - 1}, 0)"

      lines.append(f"{lhs_str} := {rhs}")
    return lines

  def visit_If(self, node: bir.If):
    lines = []
    cond = self._as_bool(self.visit(node.cond), node.cond)
    lines.append(f"when ({cond}) {{")
    for s in node.body:
      for ln in self.visit(s):
        lines.append("  " + ln)

    cur_orelse = node.orelse
    while cur_orelse:
      if len(cur_orelse) == 1 and isinstance(cur_orelse[0], bir.If):
        elif_node = cur_orelse[0]
        econd = self._as_bool(self.visit(elif_node.cond), elif_node.cond)
        lines.append(f"}} .elsewhen ({econd}) {{")
        for s in elif_node.body:
          for ln in self.visit(s):
            lines.append("  " + ln)
        cur_orelse = elif_node.orelse
      else:
        lines.append("} .otherwise {")
        for s in cur_orelse:
          for ln in self.visit(s):
            lines.append("  " + ln)
        cur_orelse = []

    lines.append("}")
    return lines

  def visit_For(self, node: bir.For):
    lv = _esc(node.var.name)
    start = self._static_int(node.start)
    end = self._static_int(node.end)
    step = self._static_int(node.step)
    if step == 1:
      header = f"for ({lv} <- {start} until {end}) {{"
    else:
      header = f"for ({lv} <- {start} until {end} by {step}) {{"
    lines = [header]
    for s in node.body:
      for ln in self.visit(s):
        lines.append("  " + ln)
    lines.append("}")
    return lines

  def _static_int(self, node) -> int:
    if isinstance(node, bir.Number):
      return int(node.value)
    if hasattr(node, "_value"):
      return int(node._value)
    if isinstance(node, bir.FreeVar):
      return int(node.obj)
    if isinstance(node, bir.UnaryOp) and isinstance(node.op, bir.USub):
      return -self._static_int(node.operand)
    raise ValueError(f"Expected constant integer in RTLIR, got {type(node).__name__}")

  # -----------------------------------------------------------------------
  # Expressions
  # -----------------------------------------------------------------------

  def _is_static_int_expr(self, node) -> bool:
    if isinstance(node, (bir.Number, bir.LoopVar)):
      return True
    if isinstance(node, bir.FreeVar) and isinstance(node.obj, int):
      return True
    if isinstance(node, bir.UnaryOp) and isinstance(node.op, (bir.UAdd, bir.USub, bir.Invert)):
      return self._is_static_int_expr(node.operand)
    if isinstance(node, bir.BinOp) and isinstance(node.op, (
        bir.Add, bir.Sub, bir.Mult, bir.Div, bir.Mod,
        bir.BitAnd, bir.BitOr, bir.BitXor, bir.ShiftLeft, bir.ShiftRightLogic)):
      return self._is_static_int_expr(node.left) and self._is_static_int_expr(node.right)
    return False

  def _emit_static_int_expr(self, node) -> str:
    if isinstance(node, bir.Number):
      v = int(node.value)
      return f"{v}L" if abs(v) > 0x7fffffff else str(v)
    if isinstance(node, bir.LoopVar):
      return _esc(node.name)
    if isinstance(node, bir.FreeVar) and isinstance(node.obj, int):
      v = int(node.obj)
      return f"{v}L" if abs(v) > 0x7fffffff else str(v)
    if isinstance(node, bir.UnaryOp):
      opd = self._emit_static_int_expr(node.operand)
      if isinstance(node.op, bir.USub):
        return f"(-({opd}))"
      if isinstance(node.op, bir.Invert):
        return f"(~({opd}))"
      return f"({opd})"
    if isinstance(node, bir.BinOp):
      l = self._emit_static_int_expr(node.left)
      r = self._emit_static_int_expr(node.right)
      op_map = {
          bir.Add: "+", bir.Sub: "-", bir.Mult: "*", bir.Div: "/", bir.Mod: "%",
          bir.BitAnd: "&", bir.BitOr: "|", bir.BitXor: "^",
          bir.ShiftLeft: "<<", bir.ShiftRightLogic: ">>>",
      }
      return f"(({l}) {op_map[type(node.op)]} ({r}))"
    raise ValueError(f"Not a static int expr: {type(node).__name__}")

  def _static_int_to_uint(self, node, nb: int) -> str:
    s_expr = self._emit_static_int_expr(node)
    if nb <= 30:
      mask = (1 << nb) - 1
      return f"(({s_expr}) & {mask}).U({nb}.W)"
    if nb <= 62:
      mask = (1 << nb) - 1
      return f"(({s_expr}).toLong & {mask}L).U({nb}.W)"
    return f'(BigInt({s_expr}) & ((BigInt(1) << {nb}) - 1)).U({nb}.W)'

  def visit_Number(self, node: bir.Number):
    nb = self._node_nbits(node)
    if nb > 0:
      return _u_lit(nb, node.value)
    return f"{int(node.value)}.U"

  def visit_SizeCast(self, node: bir.SizeCast):
    nb = int(node.nbits)
    if isinstance(node.value, bir.Number):
      return _u_lit(nb, node.value.value)
    if self._is_static_int_expr(node.value):
      return self._static_int_to_uint(node.value, nb)
    v = self.visit(node.value)
    v_nb = self._node_nbits(node.value)
    if v_nb == nb:
      return v
    if v_nb > nb:
      return f"({v})({nb - 1}, 0)"
    return f"({v}).pad({nb})"

  def visit_Truncate(self, node: bir.Truncate):
    nb = int(node.nbits)
    v = self.visit(node.value)
    if self._is_struct_node(node.value):
      v = f"({v}).asUInt"
    return f"({v})({nb - 1}, 0)"

  def visit_ZeroExt(self, node: bir.ZeroExt):
    nb = int(node.nbits)
    v = self.visit(node.value)
    if self._is_struct_node(node.value):
      v = f"({v}).asUInt"
    v_nb = self._node_nbits(node.value)
    if v_nb == nb:
      return v
    if v_nb > 0 and nb > v_nb:
      return f"Cat(0.U({nb - v_nb}.W), {v})"
    return f"({v}).pad({nb})"

  def visit_SignExt(self, node: bir.SignExt):
    nb = int(node.nbits)
    v = self.visit(node.value)
    return f"({v}).asSInt.pad({nb}).asUInt"

  def visit_Concat(self, node: bir.Concat):
    parts = []
    for val in node.values:
      vs = self.visit(val)
      if self._is_struct_node(val):
        vs = f"({vs}).asUInt"
      parts.append(vs)
    if len(parts) == 1:
      return parts[0]
    return f"Cat({', '.join(parts)})"

  def visit_Reduce(self, node: bir.Reduce):
    v = self.visit(node.value)
    if isinstance(node.op, bir.BitAnd):
      return f"({v}).andR.asUInt"
    if isinstance(node.op, bir.BitOr):
      return f"({v}).orR.asUInt"
    if isinstance(node.op, bir.BitXor):
      return f"({v}).xorR.asUInt"
    raise TypeError(f"Unsupported Reduce op: {type(node.op)}")

  def visit_StructInst(self, node: bir.StructInst):
    dtype = node.Type.get_dtype()
    sname = _register_struct(dtype, self.struct_registry)
    parts = []
    for val in node.values:
      vs = self.visit(val)
      if self._is_struct_node(val):
        vs = f"({vs}).asUInt"
      parts.append(vs)
    packed = parts[0] if len(parts) == 1 else f"Cat({', '.join(parts)})"
    return f"{packed}.asTypeOf(new {sname})"

  def visit_IfExp(self, node: bir.IfExp):
    cond = self._as_bool(self.visit(node.cond), node.cond)
    t = self.visit(node.body)
    f = self.visit(node.orelse)
    return f"Mux({cond}, {t}, {f})"

  def visit_UnaryOp(self, node: bir.UnaryOp):
    operand = self.visit(node.operand)
    if isinstance(node.op, bir.Invert):
      return f"(~({operand}))"
    if isinstance(node.op, bir.UAdd):
      return f"({operand})"
    if isinstance(node.op, bir.USub):
      nb = self._node_nbits(node)
      if nb > 0:
        return f"(0.U({nb}.W) - ({operand}))"
      return f"(-({operand}))"
    raise TypeError(f"Unsupported UnaryOp: {type(node.op)}")

  def visit_BinOp(self, node: bir.BinOp):
    lhs = self.visit(node.left)
    rhs = self.visit(node.right)
    nb = self._node_nbits(node) or self._node_nbits(node.left)
    op = node.op

    if isinstance(op, bir.Add):
      return f"(({lhs}) + ({rhs}))"
    if isinstance(op, bir.Sub):
      return f"(({lhs}) - ({rhs}))"
    if isinstance(op, bir.Mult):
      # Chisel UInt * UInt doubles width; truncate back to PyMTL3 width
      return f"((({lhs}) * ({rhs}))({nb - 1}, 0))"
    if isinstance(op, bir.Div):
      return f"(({lhs}) / ({rhs}))"
    if isinstance(op, bir.Mod):
      return f"(({lhs}) % ({rhs}))"
    if isinstance(op, bir.BitAnd):
      return f"(({lhs}) & ({rhs}))"
    if isinstance(op, bir.BitOr):
      return f"(({lhs}) | ({rhs}))"
    if isinstance(op, bir.BitXor):
      return f"(({lhs}) ^ ({rhs}))"
    if isinstance(op, bir.ShiftLeft):
      # Constant shift vs dynamic shift (bound shift width so FIRRTL doesn't explode!)
      if isinstance(node.right, bir.Number):
        sh = int(node.right.value)
        if sh >= nb:
          return f"0.U({nb}.W)"
        if sh == 0:
          return f"({lhs})"
        return f"((({lhs}) << {sh})({nb - 1}, 0))"
      sh_bits = max(1, int(math.ceil(math.log2(max(2, nb)))))
      return f"Mux(({rhs}) >= {nb}.U, 0.U({nb}.W), (({lhs}) << ({rhs})({sh_bits - 1}, 0))({nb - 1}, 0))"
    if isinstance(op, bir.ShiftRightLogic):
      if isinstance(node.right, bir.Number):
        sh = int(node.right.value)
        if sh >= nb:
          return f"0.U({nb}.W)"
        if sh == 0:
          return f"({lhs})"
        return f"(({lhs}) >> {sh})"
      sh_bits = max(1, int(math.ceil(math.log2(max(2, nb)))))
      return f"Mux(({rhs}) >= {nb}.U, 0.U({nb}.W), ({lhs}) >> ({rhs})({sh_bits - 1}, 0))"
    raise TypeError(f"Unsupported BinOp: {type(op)}")

  def visit_Compare(self, node: bir.Compare):
    lhs = self.visit(node.left)
    rhs = self.visit(node.right)
    if self._is_struct_node(node.left):
      lhs = f"({lhs}).asUInt"
    if self._is_struct_node(node.right):
      rhs = f"({rhs}).asUInt"
    op_map = {
        bir.Eq: "===",
        bir.NotEq: "=/=",
        bir.Lt: "<",
        bir.LtE: "<=",
        bir.Gt: ">",
        bir.GtE: ">=",
    }
    op_s = op_map[type(node.op)]
    return f"(({lhs}) {op_s} ({rhs})).asUInt"

  def visit_LoopVar(self, node: bir.LoopVar):
    nb = self._node_nbits(node)
    if nb > 0:
      return f"{_esc(node.name)}.U({nb}.W)"
    return f"{_esc(node.name)}.U"

  def visit_FreeVar(self, node: bir.FreeVar):
    return f"__const__{node.name}"

  def visit_TmpVar(self, node: bir.TmpVar):
    return f"__tmpvar__{node.upblk_name}_{node.name}"

  def visit_Base(self, node: bir.Base):
    return ""

  def _visit_index_expr(self, idx_node) -> str:
    """For Vec(...) indexing in Chisel: Scala Int for compile-time ints, UInt for hardware signals."""
    if self._is_static_int_expr(idx_node):
      return self._emit_static_int_expr(idx_node)
    return self.visit(idx_node)

  def _lower_ifc_expr(self, node) -> str:
    """Flatten InterfaceView attribute/index chain in BehavioralRTLIR into
    `<owner><ifc>__<port>(idx0)(idx1)`."""
    attrs = []
    indices = []
    cur = node
    while True:
      if isinstance(cur, bir.Attribute):
        if isinstance(cur.value, bir.Base):
          attrs.append(cur.attr)
          owner = ""
          break
        elif isinstance(cur.value.Type, rt.InterfaceView):
          attrs.append(cur.attr)
          cur = cur.value
        elif isinstance(cur.value.Type, rt.Component):
          attrs.append(cur.attr)
          owner = self.visit(cur.value) + "."
          break
        else:
          attrs.append(cur.attr)
          owner = self.visit(cur.value) + "."
          break
      elif isinstance(cur, bir.Index):
        indices.append(self._visit_index_expr(cur.idx))
        cur = cur.value
      else:
        owner = self.visit(cur) + "."
        break

    attrs.reverse()
    indices.reverse()
    raw_name = "__".join(attrs)
    if owner == "" and self.in_seq and raw_name in self.seq_port_regs:
      flat_name = _esc(self.seq_port_regs[raw_name])
    else:
      flat_name = _esc(raw_name)
    idx_str = "".join(f"({i})" for i in indices)
    return f"{owner}{flat_name}{idx_str}"

  def visit_Attribute(self, node: bir.Attribute):
    # Direct attribute of current component `s.<attr>`
    if isinstance(node.value, bir.Base):
      attr = node.attr
      if self.in_seq and attr in self.seq_port_regs:
        return _esc(self.seq_port_regs[attr])
      return _esc(attr)

    # Interface port access `s.ifc.port` or `s.sub.ifc.port` or `s.ifc[i].port`
    if isinstance(node.value.Type, rt.InterfaceView):
      return self._lower_ifc_expr(node)

    # Subcomponent port access `s.sub.port` or `s.sub[i].port`
    if isinstance(node.value.Type, rt.Component):
      base = self.visit(node.value)
      return f"{base}.{_esc(node.attr)}"

    # Struct field access `s.msg.addr`
    base = self.visit(node.value)
    return f"{base}.{_esc(node.attr)}"

  def _try_eval_const_int(self, node):
    """Evaluate a compile-time constant int expression (no LoopVar), or return None."""
    if isinstance(node, bir.Number):
      return int(node.value)
    if isinstance(node, bir.FreeVar) and isinstance(node.obj, int):
      return int(node.obj)
    if isinstance(node, bir.UnaryOp):
      v = self._try_eval_const_int(node.operand)
      if v is None:
        return None
      if isinstance(node.op, bir.USub):
        return -v
      if isinstance(node.op, bir.UAdd):
        return v
      if isinstance(node.op, bir.Invert):
        return ~v
    if isinstance(node, bir.BinOp):
      lv = self._try_eval_const_int(node.left)
      rv = self._try_eval_const_int(node.right)
      if lv is None or rv is None:
        return None
      if isinstance(node.op, bir.Add): return lv + rv
      if isinstance(node.op, bir.Sub): return lv - rv
      if isinstance(node.op, bir.Mult): return lv * rv
    return None

  def visit_Index(self, node: bir.Index):
    # Array of interfaces -> wait for enclosing Attribute to flatten
    if isinstance(node.value.Type, rt.Array) and \
       isinstance(node.value.Type.get_sub_type(), rt.InterfaceView):
      return self._lower_ifc_expr(node)

    base = self.visit(node.value)
    const_idx = self._try_eval_const_int(node.idx)
    if const_idx is not None and const_idx < 0:
      outer_dim = None
      if isinstance(node.value.Type, rt.Array):
        outer_dim = node.value.Type.get_dim_sizes()[0]
      elif isinstance(node.value.Type, (rt.Signal, rt.Const)) and \
           isinstance(node.value.Type.get_dtype(), rdt.PackedArray):
        outer_dim = node.value.Type.get_dtype().get_dim_sizes()[0]
      elif isinstance(node.value.Type, (rt.Signal, rt.Const)) and \
           isinstance(node.value.Type.get_dtype(), rdt.Vector):
        outer_dim = node.value.Type.get_dtype().get_length()
      if outer_dim is not None:
        idx = str(outer_dim + const_idx)
      else:
        idx = self._visit_index_expr(node.idx)
    else:
      idx = self._visit_index_expr(node.idx)

    # Bit selection on a Vector signal: x(i) returns Bool -> convert to UInt(1.W) on RHS
    if isinstance(node.value.Type, (rt.Signal, rt.Const)) and \
       isinstance(node.value.Type.get_dtype(), rdt.Vector):
      return f"({base})({idx}).asUInt"

    return f"{base}({idx})"

  def visit_Slice(self, node: bir.Slice):
    base = self.visit(node.value)
    if getattr(node, "slice_size", None) is not None and getattr(node, "slice_base", None) is not None:
      # Dynamic constant-width slice: (base >> slice_base)(size - 1, 0)
      sb = self.visit(node.slice_base)
      sz = int(node.slice_size)
      return f"(({base}) >> ({sb}))({sz - 1}, 0)"
    lo = self._static_int(node.lower)
    hi = self._static_int(node.upper)
    return f"({base})({hi - 1}, {lo})"


# =========================================================================
# Top-Level ChiselTranslator
# =========================================================================

class ChiselTranslator:
  """Translates a PyMTL3 component hierarchy rooted at `tr_top` into Chisel Scala."""

  def __init__(self, top):
    self.top = top
    self.inst_conns = gen_connections(top)
    self.src = ""
    self.top_module_name = ""
    self.packed_wrapper_name = ""

  def translate(self, tr_top, cfg):
    # Run PyMTL3's official Structural L4 + Behavioral L5 RTLIR passes
    tr_top.apply(StructuralRTLIRGenL4Pass(self.inst_conns))
    bgen = BehavioralRTLIRGenL5Pass(tr_top)
    bchk = BehavioralRTLIRTypeCheckL5Pass(tr_top)

    def gen_behavioral_rec(m):
      m.apply(bgen)
      m.apply(bchk)
      for child in m.get_child_components(repr):
        gen_behavioral_rec(child)

    gen_behavioral_rec(tr_top)

    rtlir_getter = tr_top.get_metadata(RTLIRPass.rtlir_getter)
    struct_registry = {}   # struct_name -> rdt.Struct (insertion-ordered)
    comp_sources = {}      # unique_module_name -> scala class definition
    trait_defs = {}        # trait_name -> trait source
    sig_to_trait = {}      # port_sig_tuple -> trait_name
    mod_traits = defaultdict(list)   # mod_name -> [trait_name, ...]
    arr_elem_trait = {}    # (id(parent_comp), scid) -> trait_name

    def get_mod_name(m):
      c_rtype = rtlir_getter.get_rtlir(m)
      if m is tr_top and cfg.explicit_module_name:
        return cfg.explicit_module_name
      return get_component_unique_name(c_rtype)

    def collect_leaf_comps(arr_obj, dims):
      if not dims:
        return [arr_obj]
      res = []
      for i in range(dims[0]):
        res.extend(collect_leaf_comps(arr_obj[i], dims[1:]))
      return res

    def get_port_sig(comp):
      cr = rtlir_getter.get_rtlir(comp)
      sig = []
      for pid, prtype in cr.get_ports_packed():
        if isinstance(prtype, rt.Array):
          pdims, sub_p = prtype.get_dim_sizes(), prtype.get_sub_type()
        else:
          pdims, sub_p = [], prtype
        if pid == "clk" and not pdims:
          sig.append(("clk", "Clock"))
        elif pid == "reset" and not pdims:
          sig.append(("reset", "UInt"))
        else:
          sig.append((_esc(pid), _scala_data_type(sub_p.get_dtype(), pdims, struct_registry)))
      for iid, irtype in cr.get_ifc_views_packed():
        if isinstance(irtype, rt.Array):
          idims, sub_i = irtype.get_dim_sizes(), irtype.get_sub_type()
        else:
          idims, sub_i = [], irtype
        for fname, _fdir, _fty, prtype, fdims in _flatten_interface_ports(iid, sub_i, idims, struct_registry):
          sig.append((_esc(fname), _scala_data_type(prtype.get_dtype(), fdims, struct_registry)))
      return tuple(sig)

    def scan_hetero_arrays(m):
      cr = rtlir_getter.get_rtlir(m)
      for scid, scrtype in cr.get_subcomps_packed():
        if isinstance(scrtype, rt.Array):
          leaves = collect_leaf_comps(getattr(m, scid), scrtype.get_dim_sizes())
          mod_names = {get_mod_name(x) for x in leaves}
          if len(mod_names) > 1:
            psig = get_port_sig(leaves[0])
            if psig not in sig_to_trait:
              tname = f"_SubCompIface_{len(sig_to_trait)}"
              sig_to_trait[psig] = tname
              tlines = [f"trait {tname} extends RawModule {{"]
              for pname, sty in psig:
                tlines.append(f"  def {pname} : {sty}")
              tlines.append("}")
              trait_defs[tname] = "\n".join(tlines)
            tname = sig_to_trait[psig]
            arr_elem_trait[(id(m), scid)] = tname
            for mn in sorted(mod_names):
              if tname not in mod_traits[mn]:
                mod_traits[mn].append(tname)
      for child in m.get_child_components(repr):
        scan_hetero_arrays(child)

    scan_hetero_arrays(tr_top)

    def translate_rec(m):
      for child in m.get_child_components(repr):
        translate_rec(child)
      mname = get_mod_name(m)
      if mname not in comp_sources:
        comp_sources[mname] = self._translate_component(
            m, mname, rtlir_getter, struct_registry, get_mod_name,
            mod_traits.get(mname, []), arr_elem_trait
        )

    translate_rec(tr_top)
    self.top_module_name = get_mod_name(tr_top)

    # Assemble complete Scala source file
    sections = []

    if cfg.emit_scala_cli_header:
      sections.append("\n".join([
          f"//> using scala {cfg.scala_version}",
          f"//> using dep org.chipsalliance::chisel:{cfg.chisel_version}",
          f"//> using plugin org.chipsalliance:::chisel-plugin:{cfg.chisel_version}",
          "//> using options -unchecked -deprecation -language:reflectiveCalls -feature -Xcheckinit -Ymacro-annotations",
      ]))

    sections.append("\n".join([
        "//-------------------------------------------------------------------------",
        f"// {self.top_module_name}.scala",
        "//-------------------------------------------------------------------------",
        "// Generated by PyMTL3 Chisel translation pass (pymtl3.passes.backends.chisel).",
    ]))

    if cfg.package_name:
      sections.append(f"package {cfg.package_name}")

    imports = [
        "import chisel3._",
        "import chisel3.util._",
    ]
    if cfg.emit_main:
      imports.append("import _root_.circt.stage.ChiselStage")
    sections.append("\n".join(imports))

    # Emit BitStruct Bundle definitions
    for sname, sdtype in struct_registry.items():
      sections.append(self._emit_struct_bundle(sname, sdtype, struct_registry))

    # Emit shared interface traits for heterogeneous subcomponent arrays (if any)
    for _tname, tsrc in trait_defs.items():
      sections.append(tsrc)

    # Optional packed-port wrapper matching PyMTL3 VerilogTranslationPass port ABI
    wrapper_src = ""
    if cfg.emit_packed_wrapper:
      wrapper_src, wrapper_name = self._emit_packed_wrapper(
          tr_top, self.top_module_name, rtlir_getter, struct_registry
      )
      if wrapper_src:
        self.packed_wrapper_name = wrapper_name
        # Rename inner unpacked module's emitted Verilog name so the outer
        # packed wrapper owns the exact `top_module_name` without CIRCT collision.
        top_src = comp_sources[self.top_module_name]
        hdr = f"class {self.top_module_name} extends RawModule"
        idx = top_src.find("\n")
        if top_src.startswith(hdr) and idx != -1:
          comp_sources[self.top_module_name] = (
              top_src[:idx + 1]
              + f'  override def desiredName: String = "{self.top_module_name}_Core"\n'
              + top_src[idx + 1:]
          )
      else:
        self.packed_wrapper_name = self.top_module_name

    # Emit Module definitions (bottom-up dependency order)
    for mname, msrc in comp_sources.items():
      sections.append(msrc)

    if wrapper_src:
      sections.append(wrapper_src)

    # Optional Main app for direct ChiselStage SystemVerilog emission (single pickled SV file)
    if cfg.emit_main:
      emit_cls = self.packed_wrapper_name if (cfg.emit_packed_wrapper and self.packed_wrapper_name) else self.top_module_name
      sections.append("\n".join([
          f"object {self.top_module_name}Main extends App {{",
          "  val outDir = if (args.nonEmpty) args(0) else \".\"",
          "  val sv = ChiselStage.emitSystemVerilog(",
          f"    new {emit_cls},",
          "    firtoolOpts = Array(",
          "      \"-disable-all-randomization\",",
          "      \"-strip-debug-info\",",
          "      \"-default-layer-specialization=enable\"",
          "    )",
          "  )",
          "  val dir = new java.io.File(outDir)",
          "  dir.mkdirs()",
          f"  val outFile = new java.io.File(dir, \"{self.top_module_name}.sv\")",
          "  val pw = new java.io.PrintWriter(outFile, \"UTF-8\")",
          "  try { pw.write(sv) } finally { pw.close() }",
          "}",
      ]))

    self.src = "\n\n".join(sections) + "\n"
    return self.src

  def _emit_struct_bundle(self, sname: str, sdtype: rdt.Struct, struct_registry: dict) -> str:
    lines = [f"class {sname} extends Bundle {{"]
    for fname, fdtype in sdtype.get_all_properties().items():
      cty = _chisel_dtype(fdtype, struct_registry)
      lines.append(f"  val {_esc(fname)} = {cty}")
    lines.append("}")
    return "\n".join(lines)

  def _translate_component(self, m, mname: str, rtlir_getter, struct_registry: dict,
                           get_mod_name, traits=None, arr_elem_trait=None) -> str:
    c_rtype = rtlir_getter.get_rtlir(m)

    # Gather Behavioral RTLIR blocks
    rtlir_upblks = m.get_metadata(BehavioralRTLIRGenL5Pass.rtlir_upblks)
    comb_blks = [(b, rtlir_upblks[b]) for b in sorted(get_ordered_upblks(m), key=lambda x: x.__name__)]
    seq_blks = [(b, rtlir_upblks[b]) for b in sorted(get_ordered_update_ff(m), key=lambda x: x.__name__)]
    all_blks = comb_blks + seq_blks

    seq_targets = _collect_seq_targets(seq_blks)
    slice_targets = _collect_behavioral_slice_targets(comb_blks)
    when_tmps = _collect_when_assigned_tmpvars(all_blks)

    # Collect ports, interfaces, wires, consts, subcomponents
    ports_raw = c_rtype.get_ports_packed()
    ifcs_raw = c_rtype.get_ifc_views_packed()
    wires_raw = c_rtype.get_wires_packed()
    consts_raw = c_rtype.get_consts_packed()
    subcomps_raw = c_rtype.get_subcomps_packed()

    body = []

    # 1. Ports (clk as Clock(), reset as UInt(1.W), others as Data)
    seq_port_regs = {}      # port_name -> _reg_<port_name>
    out_ports_default = []  # (escaped_name, chisel_type) for combinational Output defaults
    reg_decls = []          # Register declarations placed inside withClock(clk)
    reg_post_conns = []     # Connections from backing _reg_port -> port

    for pid, prtype in ports_raw:
      if isinstance(prtype, rt.Array):
        pdims = prtype.get_dim_sizes()
        sub_p = prtype.get_sub_type()
      else:
        pdims = []
        sub_p = prtype

      if pid == "clk" and not pdims:
        body.append("val clk = IO(Input(Clock()))")
        continue
      if pid == "reset" and not pdims:
        body.append("val reset = IO(Input(UInt(1.W)))")
        continue

      direc = "Input" if sub_p.get_direction() == "input" else "Output"
      base_ty = _chisel_dtype(sub_p.get_dtype(), struct_registry)
      full_ty = _chisel_array_wrapped(base_ty, pdims) if pdims else base_ty
      body.append(f"val {_esc(pid)} = IO({direc}({full_ty}))")

      if direc == "Output":
        if pid in seq_targets:
          rname = f"_reg_{pid}"
          seq_port_regs[pid] = rname
          reg_decls.append(f"val {_esc(rname)} = withClock(clk) {{ Reg({full_ty}) }}")
          reg_post_conns.append(f"{_esc(pid)} := {_esc(rname)}")
        else:
          out_ports_default.append((_esc(pid), full_ty))

    # 2. Interfaces (flattened ports matching PyMTL3 naming: ifc__port)
    for iid, irtype in ifcs_raw:
      if isinstance(irtype, rt.Array):
        idims = irtype.get_dim_sizes()
        sub_i = irtype.get_sub_type()
      else:
        idims = []
        sub_i = irtype
      flat_ports = _flatten_interface_ports(iid, sub_i, idims, struct_registry)
      for fname, fdir, fty, _prtype, _fdims in flat_ports:
        direc = "Input" if fdir == "input" else "Output"
        body.append(f"val {_esc(fname)} = IO({direc}({fty}))")
        if direc == "Output":
          if fname in seq_targets:
            rname = f"_reg_{fname}"
            seq_port_regs[fname] = rname
            reg_decls.append(f"val {_esc(rname)} = withClock(clk) {{ Reg({fty}) }}")
            reg_post_conns.append(f"{_esc(fname)} := {_esc(rname)}")
          else:
            out_ports_default.append((_esc(fname), fty))

    # Initialize combinational Output ports with 0 (Chisel last-connect semantics guarantee no uninit FIRRTL errors)
    for pname, _pty in out_ports_default:
      body.append(f"{pname} := 0.U.asTypeOf({pname})")

    # 3. Constants & FreeVars
    for cid, crtype in consts_raw:
      if isinstance(crtype, rt.Array):
        cdims = crtype.get_dim_sizes()
        sub_c = crtype.get_sub_type()
      else:
        cdims = []
        sub_c = crtype
      cval = getattr(m, cid)
      expr_s = _chisel_const_value(sub_c.get_dtype(), cdims, cval, struct_registry)
      body.append(f"val {_esc(cid)} = {expr_s}")

    freevars = m.get_metadata(BehavioralRTLIRTypeCheckL5Pass.rtlir_freevars)
    for fvid in sorted(freevars.keys()):
      obj, frtype = freevars[fvid]
      if isinstance(frtype, rt.Array):
        fdims = frtype.get_dim_sizes()
        sub_f = frtype.get_sub_type()
      else:
        fdims = []
        sub_f = frtype
      expr_s = _chisel_const_value(sub_f.get_dtype(), fdims, obj, struct_registry)
      body.append(f"val __const__{fvid} = {expr_s}")

    # 4. Wires (combinational -> WireDefault, sequential -> RegInit inside withClock)
    slice_wire_vecs = {}  # wire_name -> (vec_name, nbits)
    slice_vec_post = []
    for wid, wrtype in wires_raw:
      if isinstance(wrtype, rt.Array):
        wdims = wrtype.get_dim_sizes()
        sub_w = wrtype.get_sub_type()
      else:
        wdims = []
        sub_w = wrtype
      base_ty = _chisel_dtype(sub_w.get_dtype(), struct_registry)
      full_ty = _chisel_array_wrapped(base_ty, wdims) if wdims else base_ty
      if wid in seq_targets:
        reg_decls.append(f"val {_esc(wid)} = withClock(clk) {{ Reg({full_ty}) }}")
      else:
        body.append(f"val {_esc(wid)} = WireDefault(0.U.asTypeOf({full_ty}))")
        if wid in slice_targets and not wdims and isinstance(sub_w.get_dtype(), rdt.Vector):
          nb = sub_w.get_dtype().get_length()
          vname = f"_vec_{wid}"
          slice_wire_vecs[wid] = (vname, nb)
          body.append(f"val {vname} = WireDefault(VecInit(Seq.fill({nb})(false.B)))")
          slice_vec_post.append(f"{_esc(wid)} := {vname}.asUInt")

    # 5. Subcomponents (plus 0-defaults on all subcomponent Input ports so partially
    #    connected PyMTL3 ports/Bundles satisfy FIRRTL full-initialization checks)
    def get_subcomp_input_ports(comp):
      cr = rtlir_getter.get_rtlir(comp)
      in_ports = []
      for pid, prtype in cr.get_ports_packed():
        sub_p = prtype.get_sub_type() if isinstance(prtype, rt.Array) else prtype
        if pid == "clk":
          continue
        if sub_p.get_direction() == "input":
          in_ports.append(_esc(pid))
      for iid, irtype in cr.get_ifc_views_packed():
        if isinstance(irtype, rt.Array):
          idims, sub_i = irtype.get_dim_sizes(), irtype.get_sub_type()
        else:
          idims, sub_i = [], irtype
        for fname, fdir, _fty, _prtype, _fdims in _flatten_interface_ports(iid, sub_i, idims, struct_registry):
          if fdir == "input":
            in_ports.append(_esc(fname))
      return in_ports

    subcomp_names = set()
    for scid, scrtype in subcomps_raw:
      subcomp_names.add(scid)
      if isinstance(scrtype, rt.Array):
        scdims = scrtype.get_dim_sizes()
        # Instantiate nested Seq of Module(new SubComp) matching exact per-element module class!
        arr_obj = getattr(m, scid)
        elem_trait = (arr_elem_trait or {}).get((id(m), scid))
        expr_s = self._emit_subcomp_seq(arr_obj, scdims, get_mod_name, elem_trait)
        body.append(f"val {_esc(scid)} = {expr_s}")
        # Default-initialize all subcomponent input ports via compact Scala for-comprehension
        sample = arr_obj
        for _ in scdims:
          sample = sample[0]
        in_ports = get_subcomp_input_ports(sample)
        if in_ports:
          gens = "; ".join(f"_i{k} <- 0 until {d}" for k, d in enumerate(scdims))
          idxs = "".join(f"(_i{k})" for k in range(len(scdims)))
          body.append(f"for ({gens}) {{")
          for ip in in_ports:
            body.append(f"  {_esc(scid)}{idxs}.{ip} := 0.U.asTypeOf({_esc(scid)}{idxs}.{ip})")
          body.append("}")
      else:
        sub_obj = getattr(m, scid)
        sub_cls = get_mod_name(sub_obj)
        body.append(f"val {_esc(scid)} = Module(new {sub_cls})")
        for ip in get_subcomp_input_ports(sub_obj):
          body.append(f"{_esc(scid)}.{ip} := 0.U.asTypeOf({_esc(scid)}.{ip})")

    # 6. Emit registers at module scope (visible to @update & connections) + @update_ff inside withClock(clk)
    for rd in reg_decls:
      body.append(rd)
    for rc in reg_post_conns:
      body.append(rc)

    if seq_blks:
      body.append("withClock(clk) {")
      # Temporary variables belonging to seq blocks
      tmpvars = m.get_metadata(BehavioralRTLIRTypeCheckL5Pass.rtlir_tmpvars)
      seq_blk_names = {b.__name__ for b, _ in seq_blks}
      for (tname, upblk_name), trtype in sorted(tmpvars.items()):
        if upblk_name not in seq_blk_names:
          continue
        tty = _chisel_dtype(trtype.get_dtype(), struct_registry)
        cname = f"__tmpvar__{upblk_name}_{tname}"
        if (upblk_name, tname) in when_tmps:
          body.append(f"  val {cname} = WireDefault(0.U.asTypeOf({tty}))")
        else:
          body.append(f"  var {cname} = 0.U.asTypeOf({tty})")

      for blk, ir in seq_blks:
        body.append(f"  // @update_ff {blk.__name__}")
        visitor = _BehavioralToChisel(struct_registry, seq_port_regs, when_tmps, slice_wire_vecs, blk)
        for ln in visitor.translate_upblk(ir):
          body.append("  " + ln)
      body.append("}")

    # 7. Emit temporary variables & @update (combinational) blocks
    tmpvars = m.get_metadata(BehavioralRTLIRTypeCheckL5Pass.rtlir_tmpvars)
    comb_blk_names = {b.__name__ for b, _ in comb_blks}
    for (tname, upblk_name), trtype in sorted(tmpvars.items()):
      if upblk_name not in comb_blk_names:
        continue
      tty = _chisel_dtype(trtype.get_dtype(), struct_registry)
      cname = f"__tmpvar__{upblk_name}_{tname}"
      if (upblk_name, tname) in when_tmps:
        body.append(f"val {cname} = WireDefault(0.U.asTypeOf({tty}))")
      else:
        body.append(f"var {cname} = 0.U.asTypeOf({tty})")

    for blk, ir in comb_blks:
      body.append(f"// @update {blk.__name__}")
      visitor = _BehavioralToChisel(struct_registry, seq_port_regs, when_tmps, slice_wire_vecs, blk)
      body.extend(visitor.translate_upblk(ir))

    for sp in slice_vec_post:
      body.append(sp)

    # 8. Structural connections (coalescing partial bit/part slice writes into Cat(...)!)
    conns = m.get_metadata(StructuralRTLIRGenL4Pass.connections)
    sexpr_tr = _StructuralExprToChisel(struct_registry, subcomp_names)

    slice_groups = defaultdict(list)  # rd_base_str -> [(lo, hi, wr_str, rd_base_nbits)]
    normal_conns = []

    for wr_expr, rd_expr in conns:
      wr_str = sexpr_tr.lower(wr_expr)
      if isinstance(rd_expr, sexp.PartSelection):
        rd_base = sexpr_tr.lower(rd_expr.get_base())
        lo, hi = rd_expr.get_slice()
        base_nb = _dtype_nbits(rd_expr.get_base().get_rtype().get_dtype())
        slice_groups[rd_base].append((lo, hi, wr_str, base_nb))
      elif isinstance(rd_expr, sexp.BitSelection):
        rd_base = sexpr_tr.lower(rd_expr.get_base())
        idx = rd_expr.get_index()
        base_nb = _dtype_nbits(rd_expr.get_base().get_rtype().get_dtype())
        slice_groups[rd_base].append((idx, idx + 1, wr_str, base_nb))
      else:
        rd_str = sexpr_tr.lower(rd_expr)
        wr_is_struct = isinstance(wr_expr.get_rtype(), (rt.Signal, rt.Const)) and \
            isinstance(wr_expr.get_rtype().get_dtype(), rdt.Struct)
        rd_is_struct = isinstance(rd_expr.get_rtype(), rt.Signal) and \
            isinstance(rd_expr.get_rtype().get_dtype(), rdt.Struct)
        if rd_is_struct and not wr_is_struct:
          normal_conns.append(f"{rd_str} := ({wr_str}).asTypeOf({rd_str})")
        elif not rd_is_struct and wr_is_struct:
          normal_conns.append(f"{rd_str} := ({wr_str}).asUInt")
        else:
          normal_conns.append(f"{rd_str} := {wr_str}")

    all_conns = sorted(normal_conns)

    for rd_base in sorted(slice_groups.keys()):
      slices = sorted(slice_groups[rd_base], key=lambda t: t[0])
      total_nb = slices[0][3]
      # Build MSB->LSB Cat chunks, zero-filling any uncovered gaps
      chunks = []
      cursor = 0
      for lo, hi, wr_str, _ in slices:
        if lo > cursor:
          chunks.append(f"0.U({lo - cursor}.W)")
        chunks.append(wr_str)
        cursor = hi
      if cursor < total_nb:
        chunks.append(f"0.U({total_nb - cursor}.W)")
      chunks.reverse()  # MSB first for Chisel Cat()
      rhs = chunks[0] if len(chunks) == 1 else f"Cat({', '.join(chunks)})"
      all_conns.append(f"{rd_base} := {rhs}")

    # Split large connection blocks into private helper methods to stay well under JVM 64KB <init> limit
    CHUNK = 150
    if len(all_conns) <= CHUNK:
      body.extend(all_conns)
    else:
      for idx in range(0, len(all_conns), CHUNK):
        cid = idx // CHUNK
        body.append(f"private def _connect_{cid}(): Unit = {{")
        for cn in all_conns[idx:idx + CHUNK]:
          body.append("  " + cn)
        body.append("}")
        body.append(f"_connect_{cid}()")

    # Assemble module class
    trait_clause = (" with " + " with ".join(traits)) if traits else ""
    out = [f"class {mname} extends RawModule{trait_clause} {{"]
    for ln in body:
      out.append("  " + ln)
    out.append("}")
    return "\n".join(out)

  def _emit_subcomp_seq(self, arr_obj, dims, get_mod_name, elem_trait=None) -> str:
    # Fast path: if all leaf subcomponents share the exact same class, emit compact Seq.fill(...)
    def collect_classes(obj, d):
      if not d:
        return {get_mod_name(obj)}
      s = set()
      for i in range(d[0]):
        s |= collect_classes(obj[i], d[1:])
      return s

    leaf_classes = collect_classes(arr_obj, dims)
    if len(leaf_classes) == 1:
      cls_name = next(iter(leaf_classes))
      expr = f"Module(new {cls_name})"
      for dim in reversed(dims):
        expr = f"Seq.fill({dim})({expr})"
      return expr

    if len(dims) == 1:
      elems = [f"Module(new {get_mod_name(arr_obj[i])})" for i in range(dims[0])]
      tparam = f"[{elem_trait}]" if elem_trait else ""
      return f"Seq{tparam}({', '.join(elems)})"
    elems = [self._emit_subcomp_seq(arr_obj[i], dims[1:], get_mod_name, elem_trait) for i in range(dims[0])]
    return f"Seq({', '.join(elems)})"

  def _emit_packed_wrapper(self, m, inner_name: str, rtlir_getter, struct_registry: dict):
    """If the top-level module has any Bundle (BitStruct) ports, emit a thin
    RawModule wrapper with packed UInt ports matching PyMTL3's SystemVerilog ABI."""
    c_rtype = rtlir_getter.get_rtlir(m)
    has_struct_port = False

    port_entries = []  # (name, dir_str, is_clk, is_reset, rtype_or_None, dims)
    for pid, prtype in c_rtype.get_ports_packed():
      if isinstance(prtype, rt.Array):
        pdims = prtype.get_dim_sizes()
        sub_p = prtype.get_sub_type()
      else:
        pdims = []
        sub_p = prtype
      if isinstance(sub_p.get_dtype(), rdt.Struct):
        has_struct_port = True
      port_entries.append((pid, sub_p.get_direction(), pid == "clk", pid == "reset", sub_p, pdims))

    for iid, irtype in c_rtype.get_ifc_views_packed():
      if isinstance(irtype, rt.Array):
        idims = irtype.get_dim_sizes()
        sub_i = irtype.get_sub_type()
      else:
        idims = []
        sub_i = irtype
      for fname, fdir, _fty, fprtype, fdims in _flatten_interface_ports(iid, sub_i, idims, struct_registry):
        if isinstance(fprtype.get_dtype(), rdt.Struct):
          has_struct_port = True
        port_entries.append((fname, fdir, False, False, fprtype, fdims))

    if not has_struct_port:
      return "", inner_name

    wrapper_name = f"{inner_name}_Packed"
    lines = [
        f"class {wrapper_name} extends RawModule {{",
        f"  override def desiredName: String = \"{inner_name}\"",
        f"  val inner = Module(new {inner_name})",
    ]
    for pname, pdir, is_clk, is_reset, prtype, pdims in port_entries:
      ep = _esc(pname)
      if is_clk:
        lines.append("  val clk = IO(Input(Clock()))")
        lines.append("  inner.clk := clk")
      elif is_reset:
        lines.append("  val reset = IO(Input(UInt(1.W)))")
        lines.append("  inner.reset := reset")
      else:
        direc = "Input" if pdir == "input" else "Output"
        dtype = prtype.get_dtype()
        nb = _dtype_nbits(dtype)
        packed_ty = _chisel_array_wrapped(f"UInt({nb}.W)", pdims) if pdims else f"UInt({nb}.W)"
        lines.append(f"  val {ep} = IO({direc}({packed_ty}))")
        if isinstance(dtype, rdt.Struct):
          if not pdims:
            if direc == "Input":
              lines.append(f"  inner.{ep} := {ep}.asTypeOf(inner.{ep})")
            else:
              lines.append(f"  {ep} := inner.{ep}.asUInt")
          else:
            # Recursive loop for arrays of structs
            def _connect_arr(dims, idx_str, indent):
              if not dims:
                if direc == "Input":
                  lines.append(f"{indent}inner.{ep}{idx_str} := {ep}{idx_str}.asTypeOf(inner.{ep}{idx_str})")
                else:
                  lines.append(f"{indent}{ep}{idx_str} := inner.{ep}{idx_str}.asUInt")
              else:
                iv = f"_i{len(dims)}"
                lines.append(f"{indent}for ({iv} <- 0 until {dims[0]}) {{")
                _connect_arr(dims[1:], f"{idx_str}({iv})", indent + "  ")
                lines.append(f"{indent}}}")
            _connect_arr(pdims, "", "  ")
        else:
          if direc == "Input":
            lines.append(f"  inner.{ep} := {ep}")
          else:
            lines.append(f"  {ep} := inner.{ep}")
    lines.append("}")
    return "\n".join(lines), wrapper_name
