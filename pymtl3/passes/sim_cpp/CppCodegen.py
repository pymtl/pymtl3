"""
========================================================================
CppCodegen.py
========================================================================
Hybrid RTL Python-AST -> C++17 kernel compiler and fused segment builder.

Compiles eligible @update and @update_ff blocks (plus native NetCopy,
FlipAll, and SCC fixed-point loops) directly into C++17 functions operating
in-place on CppBitsObject* signal pointers shared with Python.

Any block using non-RTL Python features (method ports, greenlets, Python
collections, arbitrary method calls) cleanly falls back to PyCallableStep
sharing the exact same CppBitsObject memory with zero marshalling overhead.
"""
import ast
import hashlib
import os
import platform
import subprocess
import sysconfig
import tempfile

from pymtl3.datatypes import (
    Bits,
    concat,
    is_bitstruct_inst,
    reduce_and,
    reduce_or,
    reduce_xor,
    sext,
    trunc,
    zext,
)
from pymtl3.datatypes._cpp_ext import load_cpp_ext


class UnsupportedRTL(Exception):
  """Raised when an update block uses non-RTL Python features; triggers Python fallback."""


def _mask_lit(nbits):
  if nbits >= 64:
    return "0xFFFFFFFFFFFFFFFFULL"
  return f"0x{((1 << nbits) - 1):x}ULL"


def _u64_lit(v):
  return f"{int(v) & 0xFFFFFFFFFFFFFFFF}ULL"


def _flatten_bitstruct_leaves(obj, CppBitsCls):
  """Recursively flatten a BitStruct (or nested list of Bits/BitStructs) into leaf CppBits."""
  if isinstance(obj, CppBitsCls):
    return [obj]
  if isinstance(obj, list):
    leaves = []
    for item in obj:
      leaves.extend(_flatten_bitstruct_leaves(item, CppBitsCls))
    return leaves
  if is_bitstruct_inst(obj):
    leaves = []
    for fname in obj.__bitstruct_fields__:
      leaves.extend(_flatten_bitstruct_leaves(getattr(obj, fname), CppBitsCls))
    return leaves
  raise UnsupportedRTL(f"Non-Bits leaf in BitStruct: {type(obj)}")


class _Expr:
  """Represents a lowered C++ expression."""
  __slots__ = ("code", "nbits", "is_wide_slot", "slot_expr", "struct_leaves")

  def __init__(self, code=None, nbits=None, is_wide_slot=False, slot_expr=None, struct_leaves=None):
    # Scalar <=64-bit value: code is C++ uint64_t expression, nbits is width (or None for untyped int literal)
    self.code = code
    self.nbits = nbits
    # Wide >64-bit signal pointer: slot_expr is C++ CppBitsObject* expression
    self.is_wide_slot = is_wide_slot
    self.slot_expr = slot_expr
    # BitStruct: list of ("slot", slot_expr, nbits) or ("const", uint64_val, nbits) or ("wide_slot", slot_expr, nbits)
    self.struct_leaves = struct_leaves


class _StaticArray:
  """A resolved static list of CppBits or BitStructs indexed dynamically in C++."""
  __slots__ = ("name", "length", "is_struct", "elem_nbits", "leaf_nbits", "decl")

  def __init__(self, name, length, is_struct, elem_nbits, leaf_nbits, decl):
    self.name = name
    self.length = length
    self.is_struct = is_struct
    self.elem_nbits = elem_nbits
    self.leaf_nbits = leaf_nbits
    self.decl = decl


class CppKernelBuilder:
  """Builds a C++17 translation unit for a simulation model's native kernels and fused segments."""

  def __init__(self, top, signal_object_mapping):
    self.top = top
    self.cpp_ext = load_cpp_ext()
    self.CppBitsCls = self.cpp_ext.Bits
    self.signal_object_mapping = signal_object_mapping

    # Global signal table: CppBitsObject* S[slot]
    self.signal_list = []
    self._sig_id_to_slot = {}

    # Set of id(obj) for all live simulation signals (Bits instances)
    self._live_signal_ids = set()
    for _sig, (_cur, _idx, _is_list, val) in signal_object_mapping.items():
      if isinstance(val, self.CppBitsCls):
        self._live_signal_ids.add(id(val))
      elif is_bitstruct_inst(val):
        try:
          for leaf in _flatten_bitstruct_leaves(val, self.CppBitsCls):
            self._live_signal_ids.add(id(leaf))
        except UnsupportedRTL:
          pass

    # Generated C++ helper functions and static tables
    self.static_decls = []
    self.func_defs = []
    self._fn_counter = 0
    self._arr_counter = 0

    # Compiled cache per update block object
    self.compiled_blks = {}   # blk -> c_fn_name
    self.failed_blks = {}     # blk -> reason string

  def intern_signal(self, bits_obj):
    if not isinstance(bits_obj, self.CppBitsCls):
      raise UnsupportedRTL(f"Expected CppBits, got {type(bits_obj)}")
    oid = id(bits_obj)
    slot = self._sig_id_to_slot.get(oid)
    if slot is None:
      slot = len(self.signal_list)
      self.signal_list.append(bits_obj)
      self._sig_id_to_slot[oid] = slot
    return slot

  def _next_fn_name(self, prefix):
    self._fn_counter += 1
    return f"{prefix}_{self._fn_counter}"

  def _next_arr_name(self):
    self._arr_counter += 1
    return f"_arr_{self._arr_counter}"

  # -----------------------------------------------------------------------
  # Compile a single @update or @update_ff block
  # -----------------------------------------------------------------------

  def try_compile_block(self, blk, is_ff=False):
    if blk in self.compiled_blks:
      return self.compiled_blks[blk]
    if blk in self.failed_blks:
      return None

    # Never compile greenlet-wrapped blocks
    greenlet_map = getattr(self.top._dag, "blk_greenlet_mapping", {})
    if blk in greenlet_map or blk in greenlet_map.values():
      self.failed_blks[blk] = "greenlet"
      return None

    try:
      hostobj = self.top.get_update_block_host_component(blk)
    except Exception as e:
      self.failed_blks[blk] = f"no hostobj: {e}"
      return None

    info = hostobj.get_update_block_info(blk)
    if info is None:
      self.failed_blks[blk] = "no update_block_info"
      return None

    _is_lambda, _src, _lineno, _filename, ast_mod = info
    if not isinstance(ast_mod, ast.Module) or len(ast_mod.body) != 1:
      self.failed_blks[blk] = "unexpected AST root"
      return None
    fn_def = ast_mod.body[0]
    if not isinstance(fn_def, ast.FunctionDef):
      self.failed_blks[blk] = "AST root is not FunctionDef"
      return None

    # Build closure + globals lookup dict for this specific block instance
    env = dict(blk.__globals__)
    if blk.__closure__:
      for var_name, cell in zip(blk.__code__.co_freevars, blk.__closure__):
        try:
          env[var_name] = cell.cell_contents
        except ValueError:
          pass

    compiler = _BlockCompiler(self, hostobj, env, is_ff)
    try:
      body_lines, local_decls = compiler.compile_func(fn_def)
    except UnsupportedRTL as e:
      self.failed_blks[blk] = str(e)
      return None
    except Exception as e:
      self.failed_blks[blk] = f"codegen error: {type(e).__name__}: {e}"
      return None

    fn_name = self._next_fn_name("_blk")
    lines = [f"static inline void {fn_name}(CppBitsObject** __restrict S) {{"]
    for decl in local_decls:
      lines.append(f"  {decl}")
    for line in body_lines:
      lines.append(f"  {line}")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    self.compiled_blks[blk] = fn_name
    return fn_name

  # -----------------------------------------------------------------------
  # Emit native NetCopy function
  # -----------------------------------------------------------------------

  def emit_net_copy_fn(self, copy_items):
    """copy_items: list of (src_bits_or_None, src_lo_or_const, dst_bits, dst_lo, width)"""
    fn_name = self._next_fn_name("_net")
    lines = [f"static inline void {fn_name}(CppBitsObject** __restrict S) {{"]
    for src, slo, dst, dlo, width in copy_items:
      dslot = self.intern_signal(dst)
      if src is None:
        if width <= 64:
          cval = int(slo) & ((1 << width) - 1)
          if dlo == 0 and width == dst.nbits and dst.nbits <= 64:
            lines.append(f"  S[{dslot}]->val = {_u64_lit(cval)};")
          else:
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {dlo}, {dlo + width}, {_u64_lit(cval)});")
        else:
          rem = width
          cur_lo = dlo
          v = int(slo)
          while rem > 0:
            chunk = 64 if rem >= 64 else rem
            chunk_v = v & ((1 << chunk) - 1)
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {cur_lo}, {cur_lo + chunk}, {_u64_lit(chunk_v)});")
            v >>= chunk
            cur_lo += chunk
            rem -= chunk
      else:
        sslot = self.intern_signal(src)
        if slo == 0 and dlo == 0 and width == src.nbits and width == dst.nbits:
          if width <= 64:
            lines.append(f"  S[{dslot}]->val = S[{sslot}]->val;")
          else:
            lines.append(f"  bits_copy_val(S[{dslot}], S[{sslot}]);")
        elif width <= 64:
          if src.nbits <= 64:
            if slo == 0:
              val_expr = f"(S[{sslot}]->val & {_mask_lit(width)})"
            else:
              val_expr = f"((S[{sslot}]->val >> {slo}) & {_mask_lit(width)})"
          else:
            val_expr = f"bits_slice_u64(S[{sslot}], {slo}, {slo + width})"

          if dlo == 0 and width == dst.nbits and dst.nbits <= 64:
            lines.append(f"  S[{dslot}]->val = {val_expr};")
          else:
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {dlo}, {dlo + width}, {val_expr});")
        else:
          lines.append(f"  bits_copy_slice(S[{dslot}], {dlo}, S[{sslot}], {slo}, {width});")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return fn_name

  # -----------------------------------------------------------------------
  # Emit native FlipAll function
  # -----------------------------------------------------------------------

  def emit_flip_all_fn(self, flip_bits):
    fn_name = self._next_fn_name("_flip_all")
    lines = [f"static inline void {fn_name}(CppBitsObject** __restrict S) {{"]
    for b in flip_bits:
      slot = self.intern_signal(b)
      if b.nbits <= 64:
        lines.append(f"  S[{slot}]->val = S[{slot}]->next;")
      else:
        lines.append(f"  bits_flip(S[{slot}]);")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return fn_name

  # -----------------------------------------------------------------------
  # Emit native SCC fixed-point convergence loop function
  # -----------------------------------------------------------------------

  def emit_scc_fn(self, sub_fn_names, watch_bits):
    fn_name = self._next_fn_name("_scc")
    lines = [f"static inline int {fn_name}(CppBitsObject** __restrict S) {{"]
    watch_slots = [(self.intern_signal(b), b.nbits, (b.nbits + 63) // 64) for b in watch_bits]

    lines.append("  for (int _iter = 0; _iter < 100; ++_iter) {")
    # 1. Snapshot
    for i, (slot, nb, nw) in enumerate(watch_slots):
      if nb <= 64:
        lines.append(f"    uint64_t _sn_{i} = S[{slot}]->val;")
      else:
        lines.append(f"    uint64_t _sn_{i}[{nw}]; std::memcpy(_sn_{i}, S[{slot}]->big_val, {nw * 8});")
    # 2. Body
    for sub in sub_fn_names:
      lines.append(f"    {sub}(S);")
    # 3. Check convergence
    conds = []
    for i, (slot, nb, nw) in enumerate(watch_slots):
      if nb <= 64:
        conds.append(f"(S[{slot}]->val != _sn_{i})")
      else:
        conds.append(f"(std::memcmp(S[{slot}]->big_val, _sn_{i}, {nw * 8}) != 0)")
    if conds:
      lines.append(f"    if (!({' || '.join(conds)})) return 0;")
    else:
      lines.append("    return 0;")
    lines.append("  }")
    lines.append("  return 1;")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return fn_name

  # -----------------------------------------------------------------------
  # Emit fused extern "C" entry point for a contiguous segment of native calls
  # -----------------------------------------------------------------------

  def emit_fused_segment(self, calls):
    """calls: list of (fn_name, returns_int_bool)"""
    sym_name = self._next_fn_name("pymtl_seg")
    lines = [f'extern "C" int {sym_name}(CppBitsObject** __restrict S) {{']
    for fn_name, returns_int in calls:
      if returns_int:
        lines.append(f"  if ({fn_name}(S) != 0) return 1;")
      else:
        lines.append(f"  {fn_name}(S);")
    lines.append("  return 0;")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return sym_name

  # -----------------------------------------------------------------------
  # Compile generated C++ source into a cached shared library (.so)
  # -----------------------------------------------------------------------

  def build_shared_lib(self, cache_dir=None):
    abi_ver = self.cpp_ext.ABI_VERSION
    header = (
        f"// PyMTL3 C++ Generated Simulation Kernel (ABI v{abi_ver})\n"
        '#include "cpp_bits_abi.h"\n'
        "#include <cstdint>\n"
        "#include <cstring>\n"
        "using namespace pymtl3_cpp;\n\n"
    )
    src = header + "\n".join(self.static_decls) + "\n\n" + "\n\n".join(self.func_defs) + "\n"

    key = hashlib.sha256(f"abi={abi_ver}\n{src}".encode("utf-8")).hexdigest()[:24]
    if cache_dir is None:
      cache_dir = os.path.join(tempfile.gettempdir(), "pymtl3_cpp_cache")
    os.makedirs(cache_dir, exist_ok=True)

    so_path = os.path.join(cache_dir, f"kernel_{key}.so")
    if os.path.exists(so_path):
      return so_path, False  # cache hit

    cpp_path = os.path.join(cache_dir, f"kernel_{key}.cpp")
    tmp_so = os.path.join(cache_dir, f"kernel_{key}.{os.getpid()}.tmp.so")
    with open(cpp_path, "w", encoding="utf-8") as f:
      f.write(src)

    here = os.path.dirname(os.path.abspath(__file__))
    csrc_dir = os.path.join(here, "csrc")
    py_inc = sysconfig.get_path("include")
    cxx = os.environ.get("CXX", "clang++" if platform.system() == "Darwin" else "g++")

    cmd = [
        cxx,
        "-std=c++17",
        "-O3",
        "-fPIC",
        "-shared",
        f"-I{py_inc}",
        f"-I{csrc_dir}",
    ]
    if platform.system() == "Darwin":
      cmd += ["-undefined", "dynamic_lookup"]
    cmd += [cpp_path, "-o", tmp_so]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
      raise RuntimeError(
          f"Failed to compile generated C++ simulation kernel ({cpp_path}):\n{res.stderr}"
      )
    os.replace(tmp_so, so_path)
    return so_path, True  # freshly compiled


# =========================================================================
# Per-Block AST -> C++17 Compiler
# =========================================================================

class _BlockCompiler:
  def __init__(self, builder: CppKernelBuilder, hostobj, env: dict, is_ff: bool):
    self.builder = builder
    self.CppBitsCls = builder.CppBitsCls
    self.hostobj = hostobj
    self.env = env
    self.is_ff = is_ff

    # Local variable tracking: name -> ("bits", nbits) | ("int", None)
    self.locals = {}
    self.const_locals = {}  # unrolled loop vars: name -> python int
    self.declared_locals = set()
    self.local_decls = []
    self._tmp_counter = 0

  def _new_tmp(self):
    self._tmp_counter += 1
    return f"_t{self._tmp_counter}"

  def compile_func(self, fn_def: ast.FunctionDef):
    lines = []
    for stmt in fn_def.body:
      lines.extend(self._compile_stmt(stmt))
    return lines, self.local_decls

  # -----------------------------------------------------------------------
  # Resolve a static Python object path from AST (e.g. s.ctrl.inst_D, RS1, NOP)
  # Returns (found: bool, py_obj)
  # -----------------------------------------------------------------------

  def _try_resolve_py_obj(self, node):
    if isinstance(node, ast.Name):
      if node.id in self.const_locals:
        return True, self.const_locals[node.id]
      if node.id in self.locals:
        return False, None
      if node.id in self.env:
        return True, self.env[node.id]
      return False, None

    if isinstance(node, ast.Attribute):
      ok, base = self._try_resolve_py_obj(node.value)
      if not ok:
        return False, None
      if hasattr(base, node.attr):
        return True, getattr(base, node.attr)
      return False, None

    if isinstance(node, ast.Subscript):
      ok_base, base = self._try_resolve_py_obj(node.value)
      if not ok_base:
        return False, None
      # Only statically resolve indexing into a Python list/tuple (NOT Bits slicing!)
      if isinstance(base, (list, tuple)):
        ok_idx, idx = self._try_resolve_const_int(node.slice)
        if ok_idx and -len(base) <= idx < len(base):
          return True, base[idx]
      return False, None

    return False, None

  def _try_resolve_const_int(self, node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, bool)):
      return True, int(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
      ok, v = self._try_resolve_const_int(node.operand)
      if ok:
        return True, -v
    if isinstance(node, ast.BinOp):
      ok1, v1 = self._try_resolve_const_int(node.left)
      ok2, v2 = self._try_resolve_const_int(node.right)
      if ok1 and ok2:
        if isinstance(node.op, ast.Add): return True, v1 + v2
        if isinstance(node.op, ast.Sub): return True, v1 - v2
        if isinstance(node.op, ast.Mult): return True, v1 * v2
        if isinstance(node.op, ast.FloorDiv) and v2 != 0: return True, v1 // v2
    ok, obj = self._try_resolve_py_obj(node)
    if ok:
      if isinstance(obj, (int, bool)):
        return True, int(obj)
      if isinstance(obj, self.CppBitsCls) and id(obj) not in self.builder._live_signal_ids:
        return True, obj.uint()
    return False, None

  def _try_resolve_slice(self, node, parent_nbits):
    """Resolve slice AST node (or named slice variable like RS1 = slice(15, 20)) -> (lo, hi)."""
    if isinstance(node, ast.Slice):
      if node.step is not None:
        raise UnsupportedRTL("slice with step")
      if node.lower is None:
        lo = 0
      else:
        ok, lo = self._try_resolve_const_int(node.lower)
        if not ok:
          return False, 0, 0
      if node.upper is None:
        hi = parent_nbits
      else:
        ok, hi = self._try_resolve_const_int(node.upper)
        if not ok:
          return False, 0, 0
      return True, lo, hi

    ok, obj = self._try_resolve_py_obj(node)
    if ok and isinstance(obj, slice):
      if obj.step is not None:
        raise UnsupportedRTL("slice with step")
      lo = 0 if obj.start is None else int(obj.start)
      hi = parent_nbits if obj.stop is None else int(obj.stop)
      return True, lo, hi

    return False, 0, 0

  # -----------------------------------------------------------------------
  # Register a static list of Bits or BitStructs for dynamic indexing
  # -----------------------------------------------------------------------

  def _register_signal_array(self, py_list):
    if not isinstance(py_list, list) or len(py_list) == 0:
      raise UnsupportedRTL("empty or non-list array")

    first = py_list[0]
    arr_name = self.builder._next_arr_name()

    if isinstance(first, self.CppBitsCls):
      nbits = first.nbits
      slots = []
      for elem in py_list:
        if not isinstance(elem, self.CppBitsCls) or elem.nbits != nbits:
          raise UnsupportedRTL("heterogeneous Bits list")
        slots.append(self.builder.intern_signal(elem))
      vals = ", ".join(str(s) for s in slots)
      decl = f"static const uint32_t {arr_name}[{len(slots)}] = {{{vals}}};"
      self.builder.static_decls.append(decl)
      return _StaticArray(arr_name, len(slots), False, nbits, None, decl)

    if is_bitstruct_inst(first):
      first_leaves = _flatten_bitstruct_leaves(first, self.CppBitsCls)
      leaf_nbits = [lf.nbits for lf in first_leaves]
      n_leaves = len(leaf_nbits)
      rows = []
      for elem in py_list:
        if not is_bitstruct_inst(elem):
          raise UnsupportedRTL("heterogeneous BitStruct list")
        leaves = _flatten_bitstruct_leaves(elem, self.CppBitsCls)
        if len(leaves) != n_leaves:
          raise UnsupportedRTL("mismatched BitStruct leaf count")
        row_slots = [self.builder.intern_signal(lf) for lf in leaves]
        rows.append("{" + ", ".join(str(s) for s in row_slots) + "}")
      decl = f"static const uint32_t {arr_name}[{len(rows)}][{n_leaves}] = {{{', '.join(rows)}}};"
      self.builder.static_decls.append(decl)
      return _StaticArray(arr_name, len(rows), True, None, leaf_nbits, decl)

    raise UnsupportedRTL(f"Unsupported array element type: {type(first)}")

  # -----------------------------------------------------------------------
  # Statements
  # -----------------------------------------------------------------------

  def _compile_stmt(self, stmt):
    if isinstance(stmt, ast.Pass):
      return []

    if isinstance(stmt, ast.AugAssign):
      if isinstance(stmt.op, ast.MatMult):
        return self._compile_signal_assign(stmt.target, stmt.value, non_blocking=False)
      if isinstance(stmt.op, ast.LShift):
        return self._compile_signal_assign(stmt.target, stmt.value, non_blocking=True)
      raise UnsupportedRTL(f"Unsupported AugAssign op: {type(stmt.op).__name__}")

    if isinstance(stmt, ast.Assign):
      if len(stmt.targets) != 1:
        raise UnsupportedRTL("multi-target assign")
      target = stmt.targets[0]
      # Local variable assignment: temp1 = ...
      if isinstance(target, ast.Name):
        rhs = self._compile_expr(stmt.value)
        if rhs.is_wide_slot or rhs.struct_leaves is not None:
          raise UnsupportedRTL("local variable of wide Bits or BitStruct")
        vname = target.id
        cname = f"_v_{vname}"
        if vname not in self.declared_locals:
          self.declared_locals.add(vname)
          self.local_decls.append(f"uint64_t {cname} = 0;")
        self.locals[vname] = rhs.nbits
        if rhs.nbits is not None:
          return [f"{cname} = ({rhs.code}) & {_mask_lit(rhs.nbits)};"]
        return [f"{cname} = {rhs.code};"]
      # Bit-slice assignment: s.a[lo:hi] = val or s.a[i] = val
      if isinstance(target, ast.Subscript):
        return self._compile_slice_store(target, stmt.value)
      raise UnsupportedRTL(f"Unsupported Assign target: {type(target).__name__}")

    if isinstance(stmt, ast.If):
      test_expr = self._compile_bool_expr(stmt.test)
      lines = [f"if ({test_expr}) {{"]
      for s in stmt.body:
        for ln in self._compile_stmt(s):
          lines.append("  " + ln)
      if stmt.orelse:
        lines.append("} else {")
        for s in stmt.orelse:
          for ln in self._compile_stmt(s):
            lines.append("  " + ln)
      lines.append("}")
      return lines

    if isinstance(stmt, ast.For):
      return self._compile_for(stmt)

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
      # Docstring
      return []

    raise UnsupportedRTL(f"Unsupported statement: {type(stmt).__name__}")

  def _compile_for(self, stmt: ast.For):
    if stmt.orelse:
      raise UnsupportedRTL("for-else")
    if not isinstance(stmt.target, ast.Name):
      raise UnsupportedRTL("non-simple for target")
    if not (isinstance(stmt.iter, ast.Call) and isinstance(stmt.iter.func, ast.Name)
            and stmt.iter.func.id == "range"):
      raise UnsupportedRTL("for loop not over range()")

    args = stmt.iter.args
    if len(args) == 1:
      ok, stop = self._try_resolve_const_int(args[0])
      if not ok: raise UnsupportedRTL("non-constant range stop")
      start, step = 0, 1
    elif len(args) == 2:
      ok1, start = self._try_resolve_const_int(args[0])
      ok2, stop = self._try_resolve_const_int(args[1])
      if not (ok1 and ok2): raise UnsupportedRTL("non-constant range bounds")
      step = 1
    elif len(args) == 3:
      ok1, start = self._try_resolve_const_int(args[0])
      ok2, stop = self._try_resolve_const_int(args[1])
      ok3, step = self._try_resolve_const_int(args[2])
      if not (ok1 and ok2 and ok3) or step == 0:
        raise UnsupportedRTL("non-constant range args")
    else:
      raise UnsupportedRTL("invalid range()")

    vname = stmt.target.id
    trip_count = len(range(start, stop, step))

    # Unroll small constant loops (<= 64 iterations) so component arrays like
    # s.pes[r][c].acc or s.nodes[i].stop resolve directly to CppBitsObject* slots!
    if trip_count <= 64:
      old_const = self.const_locals.get(vname, ("__NONE__",))
      lines = []
      for iv in range(start, stop, step):
        self.const_locals[vname] = iv
        for s in stmt.body:
          lines.extend(self._compile_stmt(s))
      if old_const == ("__NONE__",):
        self.const_locals.pop(vname, None)
      else:
        self.const_locals[vname] = old_const
      return lines

    cname = f"_v_{vname}"
    old_local = self.locals.get(vname, ("__NONE__",))
    self.locals[vname] = None  # untyped integer loop counter

    cmp_op = "<" if step > 0 else ">"
    lines = [f"for (int64_t {cname} = {start}; {cname} {cmp_op} {stop}; {cname} += {step}) {{"]
    for s in stmt.body:
      for ln in self._compile_stmt(s):
        lines.append("  " + ln)
    lines.append("}")

    if old_local == ("__NONE__",):
      self.locals.pop(vname, None)
    else:
      self.locals[vname] = old_local
    return lines

  # -----------------------------------------------------------------------
  # Signal assignments: @= (blocking) and <<= (non-blocking)
  # -----------------------------------------------------------------------

  def _compile_signal_assign(self, target, value_node, non_blocking: bool):
    field = "next" if non_blocking else "val"

    # Case 1: Static resolved target object (s.out, s.arr[0], s.enq.msg, etc.)
    ok, py_obj = self._try_resolve_py_obj(target)
    if ok:
      if isinstance(py_obj, self.CppBitsCls):
        slot = self.builder.intern_signal(py_obj)
        nbits = py_obj.nbits
        rhs = self._compile_expr(value_node, expected_nbits=nbits)
        return self._emit_bits_store(f"S[{slot}]", nbits, rhs, non_blocking)

      if is_bitstruct_inst(py_obj):
        dst_leaves = _flatten_bitstruct_leaves(py_obj, self.CppBitsCls)
        rhs = self._compile_expr(value_node)
        return self._emit_struct_store_static(dst_leaves, rhs, non_blocking)

      raise UnsupportedRTL(f"Unsupported signal assign target type: {type(py_obj)}")

    # Case 2: Subscript target (either dynamic list index s.out[i] / s.regs[s.waddr[i]] OR Bits slice s.a[lo:hi])
    if isinstance(target, ast.Subscript):
      ok_base, base = self._try_resolve_py_obj(target.value)
      if ok_base:
        if isinstance(base, list):
          arr = self._register_signal_array(base)
          idx_expr = self._compile_expr(target.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar array index")
          rhs = self._compile_expr(value_node, expected_nbits=arr.elem_nbits)
          idx_tmp = self._new_tmp()
          lines = [f"uint64_t {idx_tmp} = {idx_expr.code};"]
          if not arr.is_struct:
            store_lines = self._emit_bits_store(
                f"S[{arr.name}[{idx_tmp}]]", arr.elem_nbits, rhs, non_blocking)
          else:
            store_lines = self._emit_struct_store_indexed(
                arr, idx_tmp, rhs, non_blocking)
          lines.extend(store_lines)
          return lines

        if isinstance(base, self.CppBitsCls):
          if non_blocking:
            raise UnsupportedRTL("non-blocking slice assignment")
          return self._compile_slice_store(target, value_node)

      # Nested list indexing e.g. s.mat[i][j] not yet needed -> fallback
      raise UnsupportedRTL("unsupported subscript assignment target")

    raise UnsupportedRTL(f"cannot resolve assignment target: {ast.dump(target)}")

  def _compile_slice_store(self, target: ast.Subscript, value_node):
    ok_base, base = self._try_resolve_py_obj(target.value)
    if not (ok_base and isinstance(base, self.CppBitsCls)):
      raise UnsupportedRTL("slice store on non-Bits signal")
    slot = self.builder.intern_signal(base)

    # Slice [lo:hi] or named slice
    ok_sl, lo, hi = self._try_resolve_slice(target.slice, base.nbits)
    if ok_sl:
      width = hi - lo
      if width > 64:
        raise UnsupportedRTL("wide >64-bit slice store")
      rhs = self._compile_expr(value_node, expected_nbits=width)
      if rhs.is_wide_slot or rhs.struct_leaves is not None:
        raise UnsupportedRTL("non-scalar slice store RHS")
      return [f"bits_set_slice_u64(S[{slot}], {lo}, {hi}, {rhs.code});"]

    # Single bit index s.a[i] = val
    idx_expr = self._compile_expr(target.slice)
    if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
      raise UnsupportedRTL("non-scalar bit index")
    rhs = self._compile_expr(value_node, expected_nbits=1)
    if rhs.is_wide_slot or rhs.struct_leaves is not None:
      raise UnsupportedRTL("non-scalar bit store RHS")
    itmp = self._new_tmp()
    return [
        f"uint32_t {itmp} = static_cast<uint32_t>({idx_expr.code});",
        f"bits_set_slice_u64(S[{slot}], {itmp}, {itmp} + 1, {rhs.code});",
    ]

  def _emit_bits_store(self, dst_ptr_expr, nbits, rhs: _Expr, non_blocking: bool):
    field = "next" if non_blocking else "val"
    if nbits <= 64:
      if rhs.is_wide_slot or rhs.struct_leaves is not None:
        raise UnsupportedRTL("storing wide/struct into <=64-bit signal")
      return [f"{dst_ptr_expr}->{field} = ({rhs.code}) & {_mask_lit(nbits)};"]

    # Wide >64-bit destination
    if rhs.is_wide_slot:
      if non_blocking:
        return [f"bits_copy_to_next({dst_ptr_expr}, {rhs.slot_expr});"]
      return [f"bits_copy_val({dst_ptr_expr}, {rhs.slot_expr});"]
    # Assigning integer 0 to wide signal (e.g. reset_value = 0)
    if rhs.code is not None and rhs.nbits is None and rhs.code in ("0ULL", "0"):
      if non_blocking:
        return [f"bits_zero_next({dst_ptr_expr});"]
      return [f"bits_zero_val({dst_ptr_expr});"]
    raise UnsupportedRTL(f"unsupported wide {nbits}-bit store")

  def _emit_struct_store_static(self, dst_leaves, rhs: _Expr, non_blocking: bool):
    if rhs.struct_leaves is None or len(rhs.struct_leaves) != len(dst_leaves):
      raise UnsupportedRTL("BitStruct assignment mismatch")
    lines = []
    for dst_b, src_leaf in zip(dst_leaves, rhs.struct_leaves):
      dslot = self.builder.intern_signal(dst_b)
      lines.extend(self._emit_leaf_copy(f"S[{dslot}]", dst_b.nbits, src_leaf, non_blocking))
    return lines

  def _emit_struct_store_indexed(self, arr: _StaticArray, idx_tmp: str, rhs: _Expr, non_blocking: bool):
    if rhs.struct_leaves is None or len(rhs.struct_leaves) != len(arr.leaf_nbits):
      raise UnsupportedRTL("Indexed BitStruct assignment mismatch")
    lines = []
    for fidx, (nb, src_leaf) in enumerate(zip(arr.leaf_nbits, rhs.struct_leaves)):
      lines.extend(self._emit_leaf_copy(
          f"S[{arr.name}[{idx_tmp}][{fidx}]]", nb, src_leaf, non_blocking))
    return lines

  def _emit_leaf_copy(self, dst_ptr, nb, src_leaf, non_blocking):
    kind = src_leaf[0]
    field = "next" if non_blocking else "val"
    if kind == "slot":
      _, src_ptr, _ = src_leaf
      return [f"{dst_ptr}->{field} = {src_ptr}->val;"]
    if kind == "wide_slot":
      _, src_ptr, _ = src_leaf
      if non_blocking:
        return [f"bits_copy_to_next({dst_ptr}, {src_ptr});"]
      return [f"bits_copy_val({dst_ptr}, {src_ptr});"]
    if kind == "const_u64":
      _, val, _ = src_leaf
      return [f"{dst_ptr}->{field} = {_u64_lit(val)};"]
    if kind == "const_zero_wide":
      if non_blocking:
        return [f"bits_zero_next({dst_ptr});"]
      return [f"bits_zero_val({dst_ptr});"]
    raise UnsupportedRTL(f"Unknown struct leaf kind: {kind}")

  # -----------------------------------------------------------------------
  # Expressions
  # -----------------------------------------------------------------------

  def _compile_bool_expr(self, node):
    e = self._compile_expr(node)
    if e.is_wide_slot or e.struct_leaves is not None:
      raise UnsupportedRTL("wide/struct in boolean condition")
    return f"(({e.code}) != 0ULL)"

  def _compile_expr(self, node, expected_nbits=None) -> _Expr:
    # 1. Constants (int, bool)
    if isinstance(node, ast.Constant):
      if isinstance(node.value, (int, bool)):
        v = int(node.value)
        if v < 0:
          # Negative integer constant (e.g. Bits32(-1) or reset_value=-1)
          if expected_nbits is not None and expected_nbits <= 64:
            return _Expr(_u64_lit(v & ((1 << expected_nbits) - 1)), None)
          raise UnsupportedRTL("negative integer constant without known width")
        if v >= (1 << 64):
          raise UnsupportedRTL("integer constant >= 2^64")
        return _Expr(_u64_lit(v), None)
      raise UnsupportedRTL(f"unsupported constant: {type(node.value)}")

    # 2. Local variable
    if isinstance(node, ast.Name) and node.id in self.locals:
      nb = self.locals[node.id]
      if nb is None:
        return _Expr(f"static_cast<uint64_t>(_v_{node.id})", None)
      return _Expr(f"_v_{node.id}", nb)

    # 3. Statically resolved Python object (signal, BitStruct, constant Bits, constant int)
    ok, py_obj = self._try_resolve_py_obj(node)
    if ok:
      if isinstance(py_obj, self.CppBitsCls):
        if id(py_obj) in self.builder._live_signal_ids or isinstance(node, (ast.Attribute, ast.Subscript)):
          slot = self.builder.intern_signal(py_obj)
          if py_obj.nbits <= 64:
            return _Expr(f"S[{slot}]->val", py_obj.nbits)
          return _Expr(None, py_obj.nbits, is_wide_slot=True, slot_expr=f"S[{slot}]")
        else:
          # Immutable closure/global Bits constant
          if py_obj.nbits <= 64:
            return _Expr(_u64_lit(py_obj.uint()), py_obj.nbits)
          slot = self.builder.intern_signal(py_obj)
          return _Expr(None, py_obj.nbits, is_wide_slot=True, slot_expr=f"S[{slot}]")

      if is_bitstruct_inst(py_obj):
        leaves = _flatten_bitstruct_leaves(py_obj, self.CppBitsCls)
        is_live = isinstance(node, (ast.Attribute, ast.Subscript)) or any(
            id(lf) in self.builder._live_signal_ids for lf in leaves)
        s_leaves = []
        for lf in leaves:
          if is_live:
            slot = self.builder.intern_signal(lf)
            if lf.nbits <= 64:
              s_leaves.append(("slot", f"S[{slot}]", lf.nbits))
            else:
              s_leaves.append(("wide_slot", f"S[{slot}]", lf.nbits))
          else:
            if lf.nbits <= 64:
              s_leaves.append(("const_u64", lf.uint(), lf.nbits))
            elif lf.uint() == 0:
              s_leaves.append(("const_zero_wide", 0, lf.nbits))
            else:
              slot = self.builder.intern_signal(lf)
              s_leaves.append(("wide_slot", f"S[{slot}]", lf.nbits))
        return _Expr(struct_leaves=s_leaves)

      if isinstance(py_obj, (int, bool)):
        v = int(py_obj)
        if v < 0:
          if expected_nbits is not None and expected_nbits <= 64:
            return _Expr(_u64_lit(v & ((1 << expected_nbits) - 1)), None)
          raise UnsupportedRTL("negative constant int")
        if v >= (1 << 64):
          raise UnsupportedRTL("constant int >= 2^64")
        return _Expr(_u64_lit(v), None)

      raise UnsupportedRTL(f"unsupported resolved object: {type(py_obj)}")

    # 4. Subscript: either array indexing (s.in_[s.sel], s.regs[s.raddr[i]]) OR Bits slice/bit indexing
    if isinstance(node, ast.Subscript):
      return self._compile_subscript_expr(node)

    # 5. UnaryOp (~, not, -)
    if isinstance(node, ast.UnaryOp):
      if isinstance(node.op, ast.Invert):
        x = self._compile_expr(node.operand)
        if x.is_wide_slot or x.struct_leaves is not None or x.nbits is None:
          raise UnsupportedRTL("invert on wide/struct/untyped")
        return _Expr(f"((~({x.code})) & {_mask_lit(x.nbits)})", x.nbits)
      if isinstance(node.op, ast.Not):
        cond = self._compile_bool_expr(node.operand)
        return _Expr(f"((!{cond}) ? 1ULL : 0ULL)", 1)
      if isinstance(node.op, ast.USub):
        ok_c, v = self._try_resolve_const_int(node)
        if ok_c and expected_nbits is not None and expected_nbits <= 64:
          return _Expr(_u64_lit(v & ((1 << expected_nbits) - 1)), None)
        raise UnsupportedRTL("unary minus")
      raise UnsupportedRTL(f"unsupported UnaryOp: {type(node.op).__name__}")

    # 6. BinOp (+, -, *, //, %, &, |, ^, <<, >>)
    if isinstance(node, ast.BinOp):
      return self._compile_binop(node)

    # 7. BoolOp (and, or)
    if isinstance(node, ast.BoolOp):
      parts = [self._compile_bool_expr(v) for v in node.values]
      joiner = " && " if isinstance(node.op, ast.And) else " || "
      return _Expr(f"(({joiner.join(parts)}) ? 1ULL : 0ULL)", 1)

    # 8. Compare (==, !=, <, <=, >, >=)
    if isinstance(node, ast.Compare):
      return self._compile_compare(node)

    # 9. IfExp (a if cond else b)
    if isinstance(node, ast.IfExp):
      cond = self._compile_bool_expr(node.test)
      t_e = self._compile_expr(node.body, expected_nbits=expected_nbits)
      f_e = self._compile_expr(node.orelse, expected_nbits=expected_nbits)
      if t_e.is_wide_slot or f_e.is_wide_slot or t_e.struct_leaves or f_e.struct_leaves:
        raise UnsupportedRTL("wide/struct in IfExp")
      nb = t_e.nbits if t_e.nbits is not None else f_e.nbits
      return _Expr(f"({cond} ? ({t_e.code}) : ({f_e.code}))", nb)

    # 10. Call (zext, sext, trunc, concat, reduce_and/or/xor, BitsN(...), int(...))
    if isinstance(node, ast.Call):
      return self._compile_call(node)

    raise UnsupportedRTL(f"Unsupported expression AST: {type(node).__name__}")

  def _compile_subscript_expr(self, node: ast.Subscript) -> _Expr:
    # Check if base is a static Python list (signal array)
    ok_base, base = self._try_resolve_py_obj(node.value)
    if ok_base and isinstance(base, list):
      arr = self._register_signal_array(base)
      idx_expr = self._compile_expr(node.slice)
      if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
        raise UnsupportedRTL("non-scalar list index")
      if not arr.is_struct:
        if arr.elem_nbits <= 64:
          return _Expr(f"S[{arr.name}[{idx_expr.code}]]->val", arr.elem_nbits)
        return _Expr(None, arr.elem_nbits, is_wide_slot=True,
                     slot_expr=f"S[{arr.name}[{idx_expr.code}]]")
      else:
        # BitStruct element from dynamically indexed array
        s_leaves = []
        for fidx, nb in enumerate(arr.leaf_nbits):
          ptr = f"S[{arr.name}[{idx_expr.code}][{fidx}]]"
          s_leaves.append(("slot" if nb <= 64 else "wide_slot", ptr, nb))
        return _Expr(struct_leaves=s_leaves)

    # Otherwise, Bits slicing or single-bit indexing
    base_expr = self._compile_expr(node.value)
    if base_expr.struct_leaves is not None or base_expr.nbits is None:
      raise UnsupportedRTL("subscript on struct or untyped int")

    # Try static slice [lo:hi] or named slice (RS1, OPCODE, etc.)
    ok_sl, lo, hi = self._try_resolve_slice(node.slice, base_expr.nbits)
    if ok_sl:
      width = hi - lo
      if width <= 0 or width > 64 or hi > base_expr.nbits:
        raise UnsupportedRTL(f"unsupported slice [{lo}:{hi}] on Bits{base_expr.nbits}")
      if base_expr.is_wide_slot:
        return _Expr(f"bits_slice_u64({base_expr.slot_expr}, {lo}, {hi})", width)
      if lo == 0:
        return _Expr(f"(({base_expr.code}) & {_mask_lit(width)})", width)
      return _Expr(f"((({base_expr.code}) >> {lo}) & {_mask_lit(width)})", width)

    # Single bit index (possibly dynamic: s.in_[i])
    if isinstance(node.slice, ast.Slice):
      raise UnsupportedRTL("dynamic slice bounds")
    idx_expr = self._compile_expr(node.slice)
    if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
      raise UnsupportedRTL("non-scalar bit index")
    if base_expr.is_wide_slot:
      return _Expr(
          f"bits_slice_u64({base_expr.slot_expr}, static_cast<uint32_t>({idx_expr.code}), "
          f"static_cast<uint32_t>({idx_expr.code}) + 1)", 1)
    return _Expr(f"((({base_expr.code}) >> ({idx_expr.code})) & 1ULL)", 1)

  def _compile_binop(self, node: ast.BinOp) -> _Expr:
    l = self._compile_expr(node.left)
    r = self._compile_expr(node.right)
    if l.is_wide_slot or r.is_wide_slot or l.struct_leaves or r.struct_leaves:
      raise UnsupportedRTL("wide/struct binop")

    nb = l.nbits if l.nbits is not None else r.nbits
    if nb is None:
      # Pure integer arithmetic (e.g. loop index arithmetic i + 1)
      op_map = {
          ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "/",
          ast.Mod: "%", ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^",
          ast.LShift: "<<", ast.RShift: ">>",
      }
      op_s = op_map.get(type(node.op))
      if op_s is None:
        raise UnsupportedRTL(f"unsupported int binop: {type(node.op).__name__}")
      return _Expr(f"(({l.code}) {op_s} ({r.code}))", None)

    mask = _mask_lit(nb)
    op = node.op
    if isinstance(op, ast.Add):
      return _Expr(f"((({l.code}) + ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Sub):
      return _Expr(f"((({l.code}) - ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Mult):
      return _Expr(f"((({l.code}) * ({r.code})) & {mask})", nb)
    if isinstance(op, ast.FloorDiv):
      return _Expr(f"((({l.code}) / ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Mod):
      return _Expr(f"((({l.code}) % ({r.code})) & {mask})", nb)
    if isinstance(op, ast.BitAnd):
      return _Expr(f"(({l.code}) & ({r.code}))", nb)
    if isinstance(op, ast.BitOr):
      return _Expr(f"(({l.code}) | ({r.code}))", nb)
    if isinstance(op, ast.BitXor):
      return _Expr(f"(({l.code}) ^ ({r.code}))", nb)
    if isinstance(op, ast.LShift):
      return _Expr(f"lshift_u64({l.code}, {r.code}, {nb})", nb)
    if isinstance(op, ast.RShift):
      return _Expr(f"rshift_u64({l.code}, {r.code})", nb)
    raise UnsupportedRTL(f"unsupported binop: {type(op).__name__}")

  def _compile_compare(self, node: ast.Compare) -> _Expr:
    op_map = {
        ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<",
        ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    }
    parts = []
    cur = self._compile_expr(node.left)
    for cmp_op, comp_node in zip(node.ops, node.comparators):
      nxt = self._compile_expr(comp_node)
      op_s = op_map.get(type(cmp_op))
      if op_s is None:
        raise UnsupportedRTL(f"unsupported compare op: {type(cmp_op).__name__}")
      if cur.is_wide_slot and nxt.is_wide_slot and op_s in ("==", "!="):
        eq_call = f"bits_equal_val({cur.slot_expr}, {nxt.slot_expr})"
        parts.append(eq_call if op_s == "==" else f"(!{eq_call})")
      elif cur.is_wide_slot or nxt.is_wide_slot or cur.struct_leaves or nxt.struct_leaves:
        raise UnsupportedRTL("unsupported wide/struct comparison")
      else:
        parts.append(f"(({cur.code}) {op_s} ({nxt.code}))")
      cur = nxt
    return _Expr(f"(({' && '.join(parts)}) ? 1ULL : 0ULL)", 1)

  def _compile_call(self, node: ast.Call) -> _Expr:
    ok_fn, fn_obj = self._try_resolve_py_obj(node.func)
    if not ok_fn:
      # Check builtin int(...)
      if isinstance(node.func, ast.Name) and node.func.id == "int" and len(node.args) == 1 and not node.keywords:
        arg = self._compile_expr(node.args[0])
        if arg.is_wide_slot or arg.struct_leaves:
          raise UnsupportedRTL("int() on wide/struct")
        return _Expr(arg.code, None)
      raise UnsupportedRTL("unresolved call target")

    if fn_obj is zext:
      if len(node.args) != 2 or node.keywords:
        raise UnsupportedRTL("invalid zext call")
      val = self._compile_expr(node.args[0])
      w = self._resolve_width_arg(node.args[1])
      if val.is_wide_slot or val.struct_leaves or w > 64:
        raise UnsupportedRTL("wide zext")
      return _Expr(f"({val.code})", w)

    if fn_obj is sext:
      if len(node.args) != 2 or node.keywords:
        raise UnsupportedRTL("invalid sext call")
      val = self._compile_expr(node.args[0])
      w = self._resolve_width_arg(node.args[1])
      if val.is_wide_slot or val.struct_leaves or val.nbits is None or w > 64:
        raise UnsupportedRTL("wide or untyped sext")
      return _Expr(f"sext_u64({val.code}, {val.nbits}, {w})", w)

    if fn_obj is trunc:
      if len(node.args) != 2 or node.keywords:
        raise UnsupportedRTL("invalid trunc call")
      val = self._compile_expr(node.args[0])
      w = self._resolve_width_arg(node.args[1])
      if val.struct_leaves or w > 64:
        raise UnsupportedRTL("wide/struct trunc")
      if val.is_wide_slot:
        return _Expr(f"bits_slice_u64({val.slot_expr}, 0, {w})", w)
      return _Expr(f"(({val.code}) & {_mask_lit(w)})", w)

    if fn_obj is concat:
      if not node.args or node.keywords:
        raise UnsupportedRTL("empty or kwarg concat")
      elems = [self._compile_expr(a) for a in node.args]
      total_bits = 0
      for e in elems:
        if e.is_wide_slot or e.struct_leaves or e.nbits is None:
          raise UnsupportedRTL("wide/struct/untyped concat arg")
        total_bits += e.nbits
      if total_bits > 64:
        raise UnsupportedRTL("concat > 64 bits")
      shift = total_bits
      terms = []
      for e in elems:
        shift -= e.nbits
        if shift == 0:
          terms.append(f"({e.code})")
        else:
          terms.append(f"(({e.code}) << {shift})")
      return _Expr(f"({' | '.join(terms)})", total_bits)

    if fn_obj is reduce_and and len(node.args) == 1:
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves or val.nbits is None:
        raise UnsupportedRTL("wide reduce_and")
      return _Expr(f"reduce_and_u64({val.code}, {val.nbits})", 1)

    if fn_obj is reduce_or and len(node.args) == 1:
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves:
        raise UnsupportedRTL("wide reduce_or")
      return _Expr(f"((({val.code}) != 0ULL) ? 1ULL : 0ULL)", 1)

    if fn_obj is reduce_xor and len(node.args) == 1:
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves or val.nbits is None:
        raise UnsupportedRTL("wide reduce_xor")
      return _Expr(f"reduce_xor_u64({val.code}, {val.nbits})", 1)

    # BitsN(val) or Bits(N, val) constructor
    if isinstance(fn_obj, type) and issubclass(fn_obj, Bits):
      if fn_obj is Bits or fn_obj is self.CppBitsCls:
        if len(node.args) < 1 or len(node.args) > 2:
          raise UnsupportedRTL("unsupported Bits(...) call")
        ok_w, w = self._try_resolve_const_int(node.args[0])
        if not ok_w or w > 64:
          raise UnsupportedRTL("wide or dynamic Bits(N)")
        if len(node.args) == 1:
          return _Expr("0ULL", w)
        val = self._compile_expr(node.args[1], expected_nbits=w)
        if val.is_wide_slot or val.struct_leaves:
          raise UnsupportedRTL("wide/struct in Bits()")
        return _Expr(f"(({val.code}) & {_mask_lit(w)})", w)
      else:
        w = fn_obj.nbits
        if w > 64:
          raise UnsupportedRTL("wide BitsN() call")
        if len(node.args) == 0:
          return _Expr("0ULL", w)
        if len(node.args) == 1:
          val = self._compile_expr(node.args[0], expected_nbits=w)
          if val.is_wide_slot or val.struct_leaves:
            raise UnsupportedRTL("wide/struct in BitsN()")
          return _Expr(f"(({val.code}) & {_mask_lit(w)})", w)

    raise UnsupportedRTL(f"unsupported call: {fn_obj}")

  def _resolve_width_arg(self, node):
    ok, v = self._try_resolve_const_int(node)
    if ok:
      return int(v)
    ok_o, obj = self._try_resolve_py_obj(node)
    if ok_o and isinstance(obj, type) and issubclass(obj, Bits):
      return int(obj.nbits)
    raise UnsupportedRTL("non-constant width argument")
