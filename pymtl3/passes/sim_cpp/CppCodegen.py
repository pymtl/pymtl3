"""
========================================================================
CppCodegen.py
========================================================================
Hybrid RTL Python-AST -> C++17 kernel compiler with:
  - Split-Width Flat SoA Arena (`F32I`/`F32O`/`C32`/`F64I`/`F64O`/`C64`)
  - Template-Guided Loop Rolling (`CppArenaOpt`)
  - Producer-Consumer Comb->FF Loop Fusion & Reset Predicate Hoisting
  - Branchless If-Conversion & 32-bit Native SIMD Vectorization
  - Double-Pumped Ping-Pong Batch Loops & Bulk `memcpy` FlipAll
  - Automatic per-block Python fallback for CL/FL/greenlet blocks

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import ast
import hashlib
import os
import platform
import re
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

from .CppArenaOpt import (
    ArenaLayout,
    CompiledBlockIR,
    emit_rolled_batch_cpp,
    emit_single_block_arena_cpp,
)


class UnsupportedRTL(Exception):
  """Raised when an update block uses non-RTL Python features; triggers Python fallback."""


def _mask_lit(nbits, u32=False):
  if u32:
    if nbits >= 32:
      return "0xFFFFFFFFU"
    return f"0x{((1 << nbits) - 1):x}U"
  if nbits >= 64:
    return "0xFFFFFFFFFFFFFFFFULL"
  return f"0x{((1 << nbits) - 1):x}ULL"


def _int_lit(v, u32=False):
  if u32:
    return f"{int(v) & 0xFFFFFFFF}U"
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
    self.code = code
    self.nbits = nbits
    self.is_wide_slot = is_wide_slot
    self.slot_expr = slot_expr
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


ARENA_SIG = (
    "uint32_t* __restrict__ F32I, uint32_t* __restrict__ F32O, "
    "uint32_t* __restrict__ C32, uint64_t* __restrict__ F64I, "
    "uint64_t* __restrict__ F64O, uint64_t* __restrict__ C64, "
    "CppBitsObject** __restrict__ S"
)
ARENA_ARGS = "F32I, F32O, C32, F64I, F64O, C64, S"


class CppKernelBuilder:
  """Builds a C++17 translation unit for arena-backed native kernels,
  rolled SIMD batches, fused segments, and ping-pong batch loops."""

  def __init__(self, top, signal_object_mapping, flip_bits=None, const_sig_vals=None):
    self.top = top
    self.cpp_ext = load_cpp_ext()
    self.CppBitsCls = self.cpp_ext.Bits
    self.signal_object_mapping = signal_object_mapping
    self.flip_ids = {id(b) for b in (flip_bits or ())}
    self.const_sig_vals = const_sig_vals or {}

    # Global fallback signal table: CppBitsObject* S[slot] (for wide/dynamic arrays)
    self.signal_list = []
    self._sig_id_to_slot = {}

    # Content-deduplicated constant ROM tables (e.g., imem[128] shared across all cores)
    self._rom_cache = {}      # tuple_of_u32_vals -> rom_name
    self._rom_counter = 0

    # Deduplicated <=32b scalar dynamic signal arrays (candidates for in-place C32 slabs)
    self.scalar_dyn_arrays = {}   # arr_key -> (aid, objs, nbits)
    self.dyn_arr_reads = {}       # arr_key -> set of (blk, is_ff)
    self.dyn_arr_writes = {}      # arr_key -> set of (blk, is_ff)
    self.dyn_arr_non_nb_writes = set()  # arr_keys written via blocking @=
    self._dyn_arr_counter = 0
    self.has_unpromotable_dyn_array = False

    # All referenced live CppBits objects (for ArenaLayout planning)
    self.all_referenced_bits = []
    self._ref_bits_seen = set()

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

    self.static_decls = []
    self.func_defs = []
    self._fn_counter = 0
    self._arr_counter = 0

    self.compiled_blks = {}   # blk -> CompiledBlockIR
    self.failed_blks = {}     # blk -> reason string

  def register_ref_bits(self, bits_obj):
    oid = id(bits_obj)
    if oid not in self._ref_bits_seen:
      self._ref_bits_seen.add(oid)
      self.all_referenced_bits.append(bits_obj)

  def intern_signal(self, bits_obj):
    if not isinstance(bits_obj, self.CppBitsCls):
      raise UnsupportedRTL(f"Expected CppBits, got {type(bits_obj)}")
    self.register_ref_bits(bits_obj)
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

  def intern_const_rom(self, vals_tuple):
    name = self._rom_cache.get(vals_tuple)
    if name is None:
      self._rom_counter += 1
      name = f"_rom_{self._rom_counter}"
      self._rom_cache[vals_tuple] = name
      vals_s = ", ".join(f"{int(v) & 0xFFFFFFFF}U" for v in vals_tuple)
      self.static_decls.append(f"static const uint32_t {name}[{len(vals_tuple)}] = {{{vals_s}}};")
    return name

  def intern_scalar_dyn_array(self, objs, nbits, blk, is_ff, is_write, non_blocking=False):
    arr_key = tuple(id(x) for x in objs)
    entry = self.scalar_dyn_arrays.get(arr_key)
    if entry is None:
      self._dyn_arr_counter += 1
      aid = self._dyn_arr_counter
      entry = (aid, list(objs), nbits)
      self.scalar_dyn_arrays[arr_key] = entry
      self.dyn_arr_reads[arr_key] = set()
      self.dyn_arr_writes[arr_key] = set()
      for x in objs:
        self.register_ref_bits(x)
    else:
      aid = entry[0]
    if is_write:
      self.dyn_arr_writes[arr_key].add((blk, is_ff))
      if not non_blocking:
        self.dyn_arr_non_nb_writes.add(arr_key)
    else:
      self.dyn_arr_reads[arr_key].add((blk, is_ff))
    return aid

  def emit_scalar_dyn_array_accessors(self, promoted_bases: dict):
    """Emit static inline read/write accessors for every registered <=32b scalar
    dynamic array: direct C32[base + idx] for promoted in-place slabs, or
    fallback S[_arr[idx]] pointer table otherwise."""
    for arr_key, (aid, objs, nbits) in self.scalar_dyn_arrays.items():
      n = len(objs)
      mask_v = _mask_lit(nbits, True)
      is_pow2 = (n & (n - 1)) == 0
      idx_e = f"(idx & {n - 1}U)" if is_pow2 else f"(idx < {n}U ? idx : 0U)"
      if arr_key in promoted_bases:
        base = promoted_bases[arr_key]
        self.static_decls.append(
            f"static inline uint32_t _dyn_r_{aid}(const uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx) noexcept {{\n"
            f"  (void)S; return C32[{base}U + {idx_e}];\n}}"
        )
        wr_val = "v" if nbits == 32 else f"(v & {mask_v})"
        self.static_decls.append(
            f"static inline void _dyn_wn_{aid}(uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx, uint32_t v) noexcept {{\n"
            f"  (void)S; C32[{base}U + {idx_e}] = {wr_val};\n}}"
        )
        self.static_decls.append(
            f"static inline void _dyn_w_{aid}(uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx, uint32_t v) noexcept {{\n"
            f"  (void)S; C32[{base}U + {idx_e}] = {wr_val};\n}}"
        )
      else:
        arr_name = self._next_arr_name()
        slots = [self.intern_signal(x) for x in objs]
        vals = ", ".join(str(s) for s in slots)
        self.static_decls.append(f"static const uint32_t {arr_name}[{n}] = {{{vals}}};")
        self.static_decls.append(
            f"static inline uint32_t _dyn_r_{aid}(const uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx) noexcept {{\n"
            f"  (void)C32; return static_cast<uint32_t>(bits_read_u64(S[{arr_name}[{idx_e}]]));\n}}"
        )
        self.static_decls.append(
            f"static inline void _dyn_wn_{aid}(uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx, uint32_t v) noexcept {{\n"
            f"  (void)C32; bits_write_next_u64(S[{arr_name}[{idx_e}]], static_cast<uint64_t>(v));\n}}"
        )
        self.static_decls.append(
            f"static inline void _dyn_w_{aid}(uint32_t* __restrict__ C32, "
            f"CppBitsObject** __restrict__ S, uint32_t idx, uint32_t v) noexcept {{\n"
            f"  (void)C32; bits_write_u64(S[{arr_name}[{idx_e}]], static_cast<uint64_t>(v));\n}}"
        )

  # -----------------------------------------------------------------------
  # Phase 1: Compile a single @update or @update_ff block into symbolic IR
  # -----------------------------------------------------------------------

  def try_compile_block_ir(self, blk, is_ff=False):
    if blk in self.compiled_blks:
      return self.compiled_blks[blk]
    if blk in self.failed_blks:
      return None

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

    env = dict(blk.__globals__)
    if blk.__closure__:
      for var_name, cell in zip(blk.__code__.co_freevars, blk.__closure__):
        try:
          env[var_name] = cell.cell_contents
        except ValueError:
          pass

    # Try 32-bit native lowering first (unlocks 4-wide NEON/AVX2 SIMD with zero masks!),
    # falling back seamlessly to 64-bit lowering if any operand exceeds 32 bits.
    bname = getattr(blk, "__name__", "")
    if bname.startswith("_lambda__"):
      code_id = ("_lambda__", re.sub(r"_\d+(?=_)", "_*", bname))
    else:
      code_obj = getattr(blk, "__code__", None)
      code_id = (code_obj.co_filename, code_obj.co_firstlineno, code_obj.co_name) if code_obj else id(blk)

    for use_u32 in (True, False):
      compiler = _BlockCompiler(self, hostobj, env, is_ff, use_u32=use_u32, blk=blk)
      try:
        ir = compiler.compile_func_to_ir(blk, fn_def, code_id)
        for obj, _nb, _h in ir.sig_params:
          self.register_ref_bits(obj)
        self.compiled_blks[blk] = ir
        return ir
      except _Need64Bit:
        continue
      except UnsupportedRTL as e:
        self.failed_blks[blk] = str(e)
        return None
      except Exception as e:
        self.failed_blks[blk] = f"codegen error: {type(e).__name__}: {e}"
        return None

    self.failed_blks[blk] = "failed u32 and u64 lowering"
    return None

  # -----------------------------------------------------------------------
  # Phase 3: Emit Arena-Backed C++ Functions
  # -----------------------------------------------------------------------

  def emit_block_fn(self, ir: CompiledBlockIR, arena: ArenaLayout, preserve_ff_objs=None):
    fn_name = self._next_fn_name("_blk")
    src = emit_single_block_arena_cpp(
        ir, arena, self.intern_signal, fn_name, preserve_ff_objs=preserve_ff_objs
    )
    self.func_defs.append(src)
    return fn_name

  def emit_rolled_batch_fn(self, batch, arena: ArenaLayout, fused_comb=None, comb_to_ff_map=None):
    fn_name = self._next_fn_name("_rolled")
    src = emit_rolled_batch_cpp(
        batch, arena, self.static_decls, self._next_arr_name, fn_name,
        fused_comb=fused_comb, comb_to_ff_map=comb_to_ff_map,
    )
    if src is None:
      return None
    self.func_defs.append(src)
    return fn_name

  def emit_net_copy_fn(self, copy_items, arena: ArenaLayout):
    fn_name = self._next_fn_name("_net")
    lines = [f"static inline void {fn_name}({ARENA_SIG}) {{"]
    for src, slo, dst, dlo, width in copy_items:
      if src is None:
        if width <= 64:
          cval = int(slo) & ((1 << width) - 1)
          if dlo == 0 and width == dst.nbits and dst.nbits <= 64:
            lines.append("  " + arena.write_stmt(dst, _int_lit(cval, False), False, self.intern_signal))
          else:
            dslot = self.intern_signal(dst)
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {dlo}, {dlo + width}, {_int_lit(cval, False)});")
        else:
          dslot = self.intern_signal(dst)
          rem = width
          cur_lo = dlo
          v = int(slo)
          while rem > 0:
            chunk = 64 if rem >= 64 else rem
            chunk_v = v & ((1 << chunk) - 1)
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {cur_lo}, {cur_lo + chunk}, {_int_lit(chunk_v, False)});")
            v >>= chunk
            cur_lo += chunk
            rem -= chunk
      else:
        if slo == 0 and dlo == 0 and width == src.nbits and width == dst.nbits:
          if width <= 64:
            s_expr = arena.read_expr(src, self.intern_signal)
            lines.append("  " + arena.write_stmt(dst, s_expr, False, self.intern_signal))
          else:
            sslot = self.intern_signal(src)
            dslot = self.intern_signal(dst)
            lines.append(f"  bits_copy_val(S[{dslot}], S[{sslot}]);")
        elif width <= 64:
          if src.nbits <= 64:
            s_expr = arena.read_expr(src, self.intern_signal)
            if slo == 0:
              val_expr = f"(({s_expr}) & {_mask_lit(width)})"
            else:
              val_expr = f"((({s_expr}) >> {slo}) & {_mask_lit(width)})"
          else:
            sslot = self.intern_signal(src)
            val_expr = f"bits_slice_u64(S[{sslot}], {slo}, {slo + width})"

          if dlo == 0 and width == dst.nbits and dst.nbits <= 64:
            lines.append("  " + arena.write_stmt(dst, val_expr, False, self.intern_signal))
          else:
            dslot = self.intern_signal(dst)
            lines.append(f"  bits_set_slice_u64(S[{dslot}], {dlo}, {dlo + width}, {val_expr});")
        else:
          sslot = self.intern_signal(src)
          dslot = self.intern_signal(dst)
          lines.append(f"  bits_copy_slice(S[{dslot}], {dlo}, S[{sslot}], {slo}, {width});")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return fn_name

  def emit_flip_all_fn(self, flip_bits, arena: ArenaLayout):
    """Bulk contiguous memcpy for <=64-bit arena FFs + bits_flip for wide FFs."""
    fn_name = self._next_fn_name("_flip_all")
    lines = [f"static inline void {fn_name}({ARENA_SIG}) {{"]
    n_ff32 = len(arena.ff32_objs)
    n_ff64 = len(arena.ff64_objs)
    if n_ff32 > 0:
      lines.append(f"  std::memcpy(F32I, F32O, {n_ff32 * 4}ULL);")
    if n_ff64 > 0:
      lines.append(f"  std::memcpy(F64I, F64O, {n_ff64 * 8}ULL);")
    for b in flip_bits:
      if b.nbits > 64:
        slot = self.intern_signal(b)
        lines.append(f"  bits_flip(S[{slot}]);")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return fn_name

  def emit_scc_fn(self, sub_fn_names, watch_bits, arena: ArenaLayout):
    fn_name = self._next_fn_name("_scc")
    lines = [f"static inline int {fn_name}({ARENA_SIG}) {{"]
    lines.append("  for (int _iter = 0; _iter < 100; ++_iter) {")
    watch_info = []
    for i, b in enumerate(watch_bits):
      if b.nbits <= 64:
        expr = arena.read_expr(b, self.intern_signal)
        lines.append(f"    uint64_t _sn_{i} = {expr};")
        watch_info.append((False, expr, None, None))
      else:
        slot = self.intern_signal(b)
        nw = (b.nbits + 63) // 64
        lines.append(f"    uint64_t _sn_{i}[{nw}]; std::memcpy(_sn_{i}, S[{slot}]->big_val, {nw * 8});")
        watch_info.append((True, None, slot, nw))
    for sub in sub_fn_names:
      lines.append(f"    {sub}({ARENA_ARGS});")
    conds = []
    for i, (is_wide, expr, slot, nw) in enumerate(watch_info):
      if not is_wide:
        conds.append(f"(({expr}) != _sn_{i})")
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

  def emit_fused_segment(self, calls):
    """calls: list of (fn_name, returns_int_bool)"""
    sym_name = self._next_fn_name("pymtl_seg")
    lines = [f'extern "C" int {sym_name}({ARENA_SIG}) {{']
    for fn_name, returns_int in calls:
      if returns_int:
        lines.append(f"  if ({fn_name}({ARENA_ARGS}) != 0) return 1;")
      else:
        lines.append(f"  {fn_name}({ARENA_ARGS});")
    lines.append("  return 0;")
    lines.append("}")
    self.func_defs.append("\n".join(lines))
    return sym_name

  def emit_batch_loop_fn(
      self,
      ff_step_calls,
      ff_feeding_comb_calls,
      flip_fn_name,
      post_comb_sym,
      arena: ArenaLayout,
      ping_pong_safe: bool,
  ):
    """Emit `extern "C" int pymtl_batch_N(uint64_t n, ...)` executing N pure-RTL
    cycles entirely in native C++ with double-pumped zero-copy ping-pong when safe,
    dead observer-comb elision, and single final full-comb materialization."""
    sym_name = self._next_fn_name("pymtl_batch")
    n_ff32 = len(arena.ff32_objs)
    n_ff64 = len(arena.ff64_objs)

    lines = [
        f'extern "C" int {sym_name}(uint64_t n_cycles, {ARENA_SIG}) {{',
    ]

    def emit_call_list(calls, f32i, f32o, f64i, f64o, indent="    "):
      out = []
      for fn_name, ret_int in calls:
        args = f"{f32i}, {f32o}, C32, {f64i}, {f64o}, C64, S"
        if ret_int:
          out.append(f"{indent}if ({fn_name}({args}) != 0) return 1;")
        else:
          out.append(f"{indent}{fn_name}({args});")
      return out

    if ping_pong_safe:
      # Single-loop pointer-swap ping-pong: ZERO memcpy between cycles,
      # cleaner register allocation (lets LLVM emit aligned stp q1,q2 vector pairs!).
      lines.append("  uint32_t* _f32_a = F32I;")
      lines.append("  uint32_t* _f32_b = F32O;")
      lines.append("  uint64_t* _f64_a = F64I;")
      lines.append("  uint64_t* _f64_b = F64O;")
      lines.append("  for (uint64_t _t = 0; _t < n_cycles; ++_t) {")
      lines.extend(emit_call_list(ff_step_calls, "_f32_a", "_f32_b", "_f64_a", "_f64_b", "    "))
      lines.extend(emit_call_list(ff_feeding_comb_calls, "_f32_b", "_f32_a", "_f64_b", "_f64_a", "    "))
      lines.append("    uint32_t* _tmp32 = _f32_a; _f32_a = _f32_b; _f32_b = _tmp32;")
      lines.append("    uint64_t* _tmp64 = _f64_a; _f64_a = _f64_b; _f64_b = _tmp64;")
      lines.append("  }")
      if n_ff32 > 0:
        lines.append("  if (_f32_a != F32I) {")
        lines.append(f"    std::memcpy(F32I, _f32_a, {n_ff32 * 4}ULL);")
        lines.append("  } else {")
        lines.append(f"    std::memcpy(F32O, F32I, {n_ff32 * 4}ULL);")
        lines.append("  }")
      if n_ff64 > 0:
        lines.append("  if (_f64_a != F64I) {")
        lines.append(f"    std::memcpy(F64I, _f64_a, {n_ff64 * 8}ULL);")
        lines.append("  } else {")
        lines.append(f"    std::memcpy(F64O, F64I, {n_ff64 * 8}ULL);")
        lines.append("  }")
    else:
      # General safe batch loop (supports wide FFs and conditional RegEnRst FFs)
      lines.append("  for (uint64_t _t = 0; _t < n_cycles; ++_t) {")
      lines.extend(emit_call_list(ff_step_calls, "F32I", "F32O", "F64I", "F64O", "    "))
      if flip_fn_name:
        lines.append(f"    {flip_fn_name}({ARENA_ARGS});")
      lines.extend(emit_call_list(ff_feeding_comb_calls, "F32I", "F32O", "F64I", "F64O", "    "))
      lines.append("  }")

    # Materialize ALL combinational wires & observer outputs ONCE at the end
    lines.append(f"  if ({post_comb_sym}({ARENA_ARGS}) != 0) return 1;")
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
        f"// PyMTL3 C++17 Arena-Accelerated Simulation Kernel (ABI v{abi_ver})\n"
        '#include "cpp_bits_abi.h"\n'
        "#include <cstdint>\n"
        "#include <cstring>\n"
        "using namespace pymtl3_cpp;\n\n"
    )
    src = header + "\n".join(self.static_decls) + "\n\n" + "\n\n".join(self.func_defs) + "\n"

    here = os.path.dirname(os.path.abspath(__file__))
    csrc_dir = os.path.join(here, "csrc")
    py_inc = sysconfig.get_path("include")
    cxx = os.environ.get("CXX", "clang++" if platform.system() == "Darwin" else "g++")
    mach = platform.machine().lower()
    if platform.system() == "Darwin" and mach in ("arm64", "aarch64"):
      arch_flag = "-mcpu=native"
      extra_flags = [arch_flag, "-undefined", "dynamic_lookup"]
    elif platform.system() == "Darwin":
      arch_flag = "-march=native"
      extra_flags = [arch_flag, "-undefined", "dynamic_lookup"]
    else:
      arch_flag = "-march=native"
      extra_flags = [arch_flag]

    key = hashlib.sha256(
        f"abi={abi_ver}\ncxx={cxx}\narch={arch_flag}\n{src}".encode("utf-8")
    ).hexdigest()[:24]
    if cache_dir is None:
      cache_dir = os.path.join(tempfile.gettempdir(), "pymtl3_cpp_cache")
    os.makedirs(cache_dir, exist_ok=True)

    so_path = os.path.join(cache_dir, f"kernel_{key}.so")
    if os.path.exists(so_path):
      return so_path, False

    cpp_path = os.path.join(cache_dir, f"kernel_{key}.cpp")
    tmp_so = os.path.join(cache_dir, f"kernel_{key}.{os.getpid()}.tmp.so")
    with open(cpp_path, "w", encoding="utf-8") as f:
      f.write(src)

    cmd = [
        cxx,
        "-std=c++17",
        "-O3",
        "-fPIC",
        "-shared",
        f"-I{py_inc}",
        f"-I{csrc_dir}",
    ] + extra_flags + [cpp_path, "-o", tmp_so]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
      raise RuntimeError(
          f"Failed to compile generated C++ simulation kernel ({cpp_path}):\n{res.stderr}"
      )
    os.replace(tmp_so, so_path)
    return so_path, True


# =========================================================================
# Per-Block Symbolic AST -> Arena C++17 Compiler
# =========================================================================

class _Need64Bit(Exception):
  """Internal signal to retry lowering in 64-bit mode when a >32-bit operand is seen."""


class _AbortPredication(Exception):
  """Internal signal to abort branchless SSA predication and fall back to normal codegen."""


class _BlockCompiler:
  def __init__(self, builder: CppKernelBuilder, hostobj, env: dict, is_ff: bool, use_u32: bool, blk=None):
    self.builder = builder
    self.CppBitsCls = builder.CppBitsCls
    self.hostobj = hostobj
    self.env = env
    self.is_ff = is_ff
    self.use_u32 = use_u32
    self.blk = blk

    self.locals = {}
    self.const_locals = {}
    self.declared_locals = []
    self.declared_locals_set = set()
    self._tmp_counter = 0
    self._ssa_sig_env = None
    self._ssa_loc_env = None
    self._speculative_guard = False

    # Symbolic parameter tables (for Template-Guided Loop Rolling!)
    self.sig_params = []        # list of (bits_obj, nbits, is_ff_hint)
    self._sig_param_map = {}    # id(bits_obj) -> pidx
    self.const_params = []      # list of (int_val, nbits)

    self.read_ids = set()
    self.write_ids = set()
    self.has_dynamic_array = False
    self.has_wide_or_slice = False

  def _new_tmp(self):
    self._tmp_counter += 1
    return f"_t{self._tmp_counter}"

  def _intern_param(self, bits_obj):
    if self.use_u32 and bits_obj.nbits > 32:
      raise _Need64Bit()
    oid = id(bits_obj)
    pidx = self._sig_param_map.get(oid)
    if pidx is None:
      pidx = len(self.sig_params)
      is_ff_h = oid in self.builder.flip_ids
      self.sig_params.append((bits_obj, bits_obj.nbits, is_ff_h))
      self._sig_param_map[oid] = pidx
    return pidx

  def _intern_const(self, val, nbits):
    if self.use_u32 and nbits > 32:
      raise _Need64Bit()
    kidx = len(self.const_params)
    self.const_params.append((int(val), nbits))
    return kidx

  def compile_func_to_ir(self, blk, fn_def: ast.FunctionDef, code_id):
    lines = []
    uncond_ff = set()
    top_if_info = None

    stmts = [
        s for s in fn_def.body
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                and isinstance(s.value.value, str))
    ]

    # Detect single top-level `if (cond): ... else: ...` (with non-empty else,
    # e.g. `if s.reset: ... else: ...`) for loop-invariant reset hoisting!
    # Single-branch `if s.en: ...` (empty orelse, e.g. RegEn) goes to flat SSA predication.
    if len(stmts) == 1 and isinstance(stmts[0], ast.If) and self.is_ff and stmts[0].orelse:
      if_node = stmts[0]
      cond_sym = self._compile_bool_expr(if_node.test)
      cond_pidxs = [int(m.group(2)) for m in re.finditer(r"@@(R):(\d+)@@", cond_sym)]
      # Try generalized branchless SSA predication inside both reset & run branches
      # so inner `if (en):` enables vectorize 4-wide NEON and all FFs are unconditionally written!
      pred = self._try_compile_predicated_reset_ff(if_node.body, if_node.orelse)
      if pred is not None:
        then_lines, else_lines, uncond_ff = pred
      else:
        then_lines, then_u = self._compile_stmt_list(if_node.body)
        else_lines, else_u = self._compile_stmt_list(if_node.orelse) if if_node.orelse else ([], set())
        uncond_ff = (then_u & else_u) if if_node.orelse else set()
      top_if_info = (cond_sym, cond_pidxs, then_lines, else_lines)
      lines = [f"if ({cond_sym}) {{"] + ["  " + ln for ln in then_lines]
      if else_lines:
        lines.append("} else {")
        lines.extend(["  " + ln for ln in else_lines])
      lines.append("}")
    else:
      pred = self._try_compile_predicated_block(stmts)
      if pred is not None:
        lines, uncond_ff = pred
      else:
        lines, uncond_ff = self._compile_stmt_list(stmts)

    is_pure_comb = (
        (not self.is_ff)
        and bool(lines)
        and all(
            not ln.lstrip().startswith(("if (", "if(", "for (", "for(", "while (", "while(", "{", "}"))
            for ln in lines
        )
    )

    return CompiledBlockIR(
        blk=blk,
        is_ff=self.is_ff,
        code_id=code_id,
        local_decls=self.declared_locals,
        body_lines=lines,
        sig_params=self.sig_params,
        const_params=self.const_params,
        read_ids=self.read_ids,
        write_ids=self.write_ids,
        uncond_ff_write_ids=uncond_ff,
        has_dynamic_array=self.has_dynamic_array,
        has_wide_or_slice=self.has_wide_or_slice,
        all_u32=self.use_u32 and not self.has_dynamic_array and not self.has_wide_or_slice,
        top_if_info=top_if_info,
        is_pure_comb_assigns=is_pure_comb,
    )

  def _compile_stmt_list(self, stmts):
    lines = []
    uncond_ff = set()
    for s in stmts:
      sl, su = self._compile_stmt(s)
      lines.extend(sl)
      uncond_ff.update(su)
    return lines, uncond_ff

  # -----------------------------------------------------------------------
  # Resolve static Python objects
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
      if isinstance(base, (list, tuple, dict)):
        ok_idx, idx = self._try_resolve_const_int(node.slice)
        if ok_idx:
          try:
            return True, base[idx]
          except Exception:
            return False, None
      return False, None
    return False, None

  def _try_resolve_const_int(self, node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, bool)):
      return True, int(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
      ok, v = self._try_resolve_const_int(node.operand)
      return (True, -v) if ok else (False, 0)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
      return self._try_resolve_const_int(node.operand)
    if isinstance(node, ast.BinOp):
      ok_l, l = self._try_resolve_const_int(node.left)
      ok_r, r = self._try_resolve_const_int(node.right)
      if ok_l and ok_r:
        if isinstance(node.op, ast.Add): return True, l + r
        if isinstance(node.op, ast.Sub): return True, l - r
        if isinstance(node.op, ast.Mult): return True, l * r
        if isinstance(node.op, ast.FloorDiv) and r != 0: return True, l // r
        if isinstance(node.op, ast.Mod) and r != 0: return True, l % r
        if isinstance(node.op, ast.BitAnd): return True, l & r
        if isinstance(node.op, ast.BitOr): return True, l | r
        if isinstance(node.op, ast.BitXor): return True, l ^ r
        if isinstance(node.op, ast.LShift): return True, l << r
        if isinstance(node.op, ast.RShift): return True, l >> r
    ok, obj = self._try_resolve_py_obj(node)
    if ok and isinstance(obj, (int, bool)):
      return True, int(obj)
    return False, 0

  def _try_resolve_slice(self, node, parent_nbits):
    if isinstance(node, ast.Slice):
      if node.step is not None:
        raise UnsupportedRTL("slice with step")
      if node.lower is None:
        lo = 0
      else:
        ok, lo = self._try_resolve_const_int(node.lower)
        if not ok: return False, 0, 0
      if node.upper is None:
        hi = parent_nbits
      else:
        ok, hi = self._try_resolve_const_int(node.upper)
        if not ok: return False, 0, 0
      return True, lo, hi
    ok, obj = self._try_resolve_py_obj(node)
    if ok and isinstance(obj, slice):
      if obj.step is not None:
        raise UnsupportedRTL("slice with step")
      lo = 0 if obj.start is None else int(obj.start)
      hi = parent_nbits if obj.stop is None else int(obj.stop)
      return True, lo, hi
    return False, 0, 0

  def _register_signal_array(self, py_list):
    if self.use_u32:
      raise _Need64Bit()
    self.has_dynamic_array = True
    self.builder.has_unpromotable_dyn_array = True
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
        self.read_ids.add(id(elem))
        self.write_ids.add(id(elem))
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
        row_slots = []
        for lf in leaves:
          row_slots.append(self.builder.intern_signal(lf))
          self.read_ids.add(id(lf))
          self.write_ids.add(id(lf))
        rows.append("{" + ", ".join(str(s) for s in row_slots) + "}")
      decl = f"static const uint32_t {arr_name}[{len(rows)}][{n_leaves}] = {{{', '.join(rows)}}};"
      self.builder.static_decls.append(decl)
      return _StaticArray(arr_name, len(rows), True, None, leaf_nbits, decl)

    raise UnsupportedRTL(f"Unsupported array element type: {type(first)}")

  # -----------------------------------------------------------------------
  # Generalized Recursive SSA Branchless If-Conversion (Comb & FF!)
  # -----------------------------------------------------------------------

  def _snapshot_state(self):
    return (
        set(self.read_ids), set(self.write_ids),
        list(self.sig_params), dict(self._sig_param_map),
        list(self.const_params),
        dict(self.locals), list(self.declared_locals), set(self.declared_locals_set),
        self._tmp_counter, self.has_dynamic_array, self.has_wide_or_slice,
    )

  def _restore_state(self, snap):
    (self.read_ids, self.write_ids, self.sig_params, self._sig_param_map,
     self.const_params, self.locals, self.declared_locals, self.declared_locals_set,
     self._tmp_counter, self.has_dynamic_array, self.has_wide_or_slice) = snap
    self._ssa_sig_env = None
    self._ssa_loc_env = None
    self._speculative_guard = False

  def _run_predicated_region(self, stmts, ff_mode):
    """Lower `stmts` into straight-line branchless SSA C++ defs + final sig_env."""
    ctype = "uint32_t" if self.use_u32 else "uint64_t"
    defs = []
    sig_env = {}     # oid -> expr_code
    loc_env = {}     # vname -> (expr_code, nbits)
    sig_objs = {}    # oid -> Bits obj
    sig_order = []   # deterministic write order

    def _eval_and_bind_sig(obj, code_str):
      nb = obj.nbits
      if self.use_u32 and nb > 32:
        raise _Need64Bit()
      if nb > 64:
        raise _AbortPredication()
      oid = id(obj)
      if oid not in sig_objs:
        sig_objs[oid] = obj
        sig_order.append(oid)
      if (self.use_u32 and nb == 32) or (not self.use_u32 and nb == 64):
        rhs_s = code_str
      else:
        rhs_s = f"({code_str}) & {_mask_lit(nb, self.use_u32)}"
      t = self._new_tmp()
      defs.append(f"const {ctype} {t} = {rhs_s};")
      return t

    def _walk(slist, cur_sig, cur_loc):
      self._ssa_sig_env = cur_sig
      self._ssa_loc_env = cur_loc
      for st in slist:
        if isinstance(st, ast.Pass):
          continue
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
          continue
        if isinstance(st, ast.Assign):
          if len(st.targets) != 1 or not isinstance(st.targets[0], ast.Name):
            raise _AbortPredication()
          vname = st.targets[0].id
          rhs = self._compile_expr(st.value)
          if rhs.is_wide_slot or rhs.struct_leaves is not None:
            raise _AbortPredication()
          if self.use_u32 and rhs.nbits is not None and rhs.nbits > 32:
            raise _Need64Bit()
          t = self._new_tmp()
          if rhs.nbits is not None and not ((self.use_u32 and rhs.nbits == 32) or (not self.use_u32 and rhs.nbits == 64)):
            defs.append(f"const {ctype} {t} = ({rhs.code}) & {_mask_lit(rhs.nbits, self.use_u32)};")
          else:
            defs.append(f"const {ctype} {t} = {rhs.code};")
          cur_loc[vname] = (t, rhs.nbits)
          continue
        if isinstance(st, ast.AugAssign):
          is_nb = isinstance(st.op, ast.LShift)
          is_b  = isinstance(st.op, ast.MatMult)
          if (ff_mode and not is_nb) or (not ff_mode and not is_b):
            raise _AbortPredication()
          ok, tgt = self._try_resolve_py_obj(st.target)
          if not ok:
            # Handle small constant-size (1..4) Bits / BitStruct array writes
            # (e.g., 2-entry Queue RegisterFile) branchlessly in SSA!
            if isinstance(st.target, ast.Subscript):
              ok_b, base = self._try_resolve_py_obj(st.target.value)
              if ok_b and isinstance(base, list) and 1 <= len(base) <= 4:
                idx_expr = self._compile_expr(st.target.slice)
                if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
                  raise _AbortPredication()
                itmp = self._new_tmp()
                defs.append(f"const {ctype} {itmp} = {idx_expr.code};")
                if all(isinstance(x, self.CppBitsCls) and x.nbits <= 64 for x in base):
                  nb = base[0].nbits
                  if not all(x.nbits == nb for x in base):
                    raise _AbortPredication()
                  if self.use_u32 and nb > 32:
                    raise _Need64Bit()
                  rhs = self._compile_expr(st.value, expected_nbits=nb)
                  if rhs.is_wide_slot or rhs.struct_leaves is not None:
                    raise _AbortPredication()
                  vtmp = self._new_tmp()
                  defs.append(f"const {ctype} {vtmp} = {rhs.code};")
                  for k, dst_b in enumerate(base):
                    oid = id(dst_b)
                    prev = cur_sig.get(oid)
                    if prev is None:
                      pidx = self._intern_param(dst_b)
                      self.read_ids.add(oid)
                      prev = f"@@R:{pidx}@@"
                    cur_sig[oid] = _eval_and_bind_sig(
                        dst_b, f"((({itmp}) == {_int_lit(k, self.use_u32)}) ? ({vtmp}) : ({prev}))"
                    )
                  continue
                if all(is_bitstruct_inst(x) for x in base):
                  all_dst = [_flatten_bitstruct_leaves(x, self.CppBitsCls) for x in base]
                  nf = len(all_dst[0])
                  if not all(len(r) == nf for r in all_dst):
                    raise _AbortPredication()
                  if any(lf.nbits > 64 for r in all_dst for lf in r):
                    raise _AbortPredication()
                  if self.use_u32 and any(lf.nbits > 32 for r in all_dst for lf in r):
                    raise _Need64Bit()
                  rhs = self._compile_expr(st.value)
                  if rhs.struct_leaves is None or len(rhs.struct_leaves) != nf:
                    raise _AbortPredication()
                  rhs_tmps = []
                  for src_lf in rhs.struct_leaves:
                    kind = src_lf[0]
                    if kind == "param":
                      cs = f"@@R:{src_lf[1]}@@"
                    elif kind == "const_u64":
                      cs = _int_lit(src_lf[1], self.use_u32)
                    elif kind == "expr":
                      cs = src_lf[1]
                    else:
                      raise _AbortPredication()
                    vt = self._new_tmp()
                    defs.append(f"const {ctype} {vt} = {cs};")
                    rhs_tmps.append(vt)
                  for k, row in enumerate(all_dst):
                    for dst_b, vt in zip(row, rhs_tmps):
                      oid = id(dst_b)
                      prev = cur_sig.get(oid)
                      if prev is None:
                        pidx = self._intern_param(dst_b)
                        self.read_ids.add(oid)
                        prev = f"@@R:{pidx}@@"
                      cur_sig[oid] = _eval_and_bind_sig(
                          dst_b, f"((({itmp}) == {_int_lit(k, self.use_u32)}) ? ({vt}) : ({prev}))"
                      )
                  continue
            raise _AbortPredication()
          if isinstance(tgt, self.CppBitsCls):
            if tgt.nbits > 64:
              raise _AbortPredication()
            if self.use_u32 and tgt.nbits > 32:
              raise _Need64Bit()
            rhs = self._compile_expr(st.value, expected_nbits=tgt.nbits)
            if rhs.is_wide_slot or rhs.struct_leaves is not None:
              raise _AbortPredication()
            cur_sig[id(tgt)] = _eval_and_bind_sig(tgt, rhs.code)
            continue
          if is_bitstruct_inst(tgt):
            dst_leaves = _flatten_bitstruct_leaves(tgt, self.CppBitsCls)
            rhs = self._compile_expr(st.value)
            if rhs.struct_leaves is None or len(rhs.struct_leaves) != len(dst_leaves):
              raise _AbortPredication()
            for dst_b, src_lf in zip(dst_leaves, rhs.struct_leaves):
              kind = src_lf[0]
              if kind == "param":
                code_s = f"@@R:{src_lf[1]}@@"
              elif kind == "const_u64":
                code_s = _int_lit(src_lf[1], self.use_u32)
              elif kind == "expr":
                code_s = src_lf[1]
              else:
                raise _AbortPredication()
              cur_sig[id(dst_b)] = _eval_and_bind_sig(dst_b, code_s)
            continue
          raise _AbortPredication()
        if isinstance(st, ast.If):
          cond_s = self._compile_bool_expr(st.test)
          ctmp = self._new_tmp()
          defs.append(f"const bool {ctmp} = {cond_s};")
          t_sig, t_loc = dict(cur_sig), dict(cur_loc)
          e_sig, e_loc = dict(cur_sig), dict(cur_loc)
          _walk(st.body, t_sig, t_loc)
          if st.orelse:
            _walk(st.orelse, e_sig, e_loc)
          self._ssa_sig_env = cur_sig
          self._ssa_loc_env = cur_loc
          for oid in list(dict.fromkeys(list(t_sig.keys()) + list(e_sig.keys()))):
            tv = t_sig.get(oid)
            ev = e_sig.get(oid)
            if tv == ev:
              if tv is not None:
                cur_sig[oid] = tv
              continue
            obj = sig_objs[oid]
            pidx = self._intern_param(obj)
            if tv is None:
              self.read_ids.add(oid)
              tv = f"@@R:{pidx}@@"
            if ev is None:
              self.read_ids.add(oid)
              ev = f"@@R:{pidx}@@"
            mt = self._new_tmp()
            defs.append(f"const {ctype} {mt} = ({ctmp} ? ({tv}) : ({ev}));")
            cur_sig[oid] = mt
          for vname in list(dict.fromkeys(list(t_loc.keys()) + list(e_loc.keys()))):
            tv = t_loc.get(vname)
            ev = e_loc.get(vname)
            if tv == ev:
              if tv is not None:
                cur_loc[vname] = tv
              continue
            t_code = tv[0] if tv is not None else _int_lit(0, self.use_u32)
            e_code = ev[0] if ev is not None else _int_lit(0, self.use_u32)
            nb = tv[1] if (tv is not None and tv[1] is not None) else (ev[1] if ev is not None else None)
            mt = self._new_tmp()
            defs.append(f"const {ctype} {mt} = ({ctmp} ? ({t_code}) : ({e_code}));")
            cur_loc[vname] = (mt, nb)
          continue
        if isinstance(st, ast.For):
          if st.orelse or not isinstance(st.target, ast.Name):
            raise _AbortPredication()
          if not (isinstance(st.iter, ast.Call) and isinstance(st.iter.func, ast.Name)
                  and st.iter.func.id == "range" and len(st.iter.args) == 1 and not st.iter.keywords):
            raise _AbortPredication()
          ok_s, stop = self._try_resolve_const_int(st.iter.args[0])
          if not ok_s or stop < 0 or stop > 8:
            raise _AbortPredication()
          vname = st.target.id
          old_c = self.const_locals.get(vname, ("__NONE__",))
          try:
            for iv in range(stop):
              self.const_locals[vname] = iv
              _walk(st.body, cur_sig, cur_loc)
          finally:
            if old_c == ("__NONE__",):
              self.const_locals.pop(vname, None)
            else:
              self.const_locals[vname] = old_c
          continue
        raise _AbortPredication()

    self._speculative_guard = True
    try:
      _walk(stmts, sig_env, loc_env)
    finally:
      self._ssa_sig_env = None
      self._ssa_loc_env = None
      self._speculative_guard = False
    return defs, sig_env, sig_objs, sig_order

  def _try_compile_predicated_block(self, stmts):
    if not any(isinstance(s, (ast.If, ast.For)) for s in stmts):
      return None
    snap = self._snapshot_state()
    try:
      defs, sig_env, sig_objs, sig_order = self._run_predicated_region(stmts, ff_mode=self.is_ff)
    except _AbortPredication:
      self._restore_state(snap)
      return None
    except _Need64Bit:
      self._restore_state(snap)
      raise
    except UnsupportedRTL:
      self._restore_state(snap)
      return None

    tag = "N" if self.is_ff else "W"
    lines = list(defs)
    uncond_ff = set()
    for oid in sig_order:
      obj = sig_objs[oid]
      pidx = self._intern_param(obj)
      self.write_ids.add(oid)
      if self.is_ff:
        uncond_ff.add(oid)
      lines.append(f"@@{tag}:{pidx}@@ = {sig_env[oid]};")
    return lines, uncond_ff

  def _try_compile_predicated_reset_ff(self, then_stmts, else_stmts):
    has_inner_if = any(isinstance(s, ast.If) for s in then_stmts) or any(
        isinstance(s, ast.If) for s in (else_stmts or [])
    )
    snap = self._snapshot_state()
    try:
      t_defs, t_env, t_objs, t_ord = self._run_predicated_region(then_stmts, ff_mode=True)
      if else_stmts:
        e_defs, e_env, e_objs, e_ord = self._run_predicated_region(else_stmts, ff_mode=True)
      else:
        e_defs, e_env, e_objs, e_ord = [], {}, {}, []
    except _AbortPredication:
      self._restore_state(snap)
      return None
    except _Need64Bit:
      self._restore_state(snap)
      raise
    except UnsupportedRTL:
      self._restore_state(snap)
      return None

    if not has_inner_if and set(t_ord) == set(e_ord):
      self._restore_state(snap)
      return None

    all_objs = {**t_objs, **e_objs}
    all_ord = list(dict.fromkeys(t_ord + e_ord))
    t_lines = list(t_defs)
    e_lines = list(e_defs)
    uncond_ff = set()
    for oid in all_ord:
      obj = all_objs[oid]
      pidx = self._intern_param(obj)
      self.write_ids.add(oid)
      uncond_ff.add(oid)
      if oid in t_env:
        t_lines.append(f"@@N:{pidx}@@ = {t_env[oid]};")
      else:
        self.read_ids.add(oid)
        t_lines.append(f"@@N:{pidx}@@ = @@R:{pidx}@@;")
      if oid in e_env:
        e_lines.append(f"@@N:{pidx}@@ = {e_env[oid]};")
      else:
        self.read_ids.add(oid)
        e_lines.append(f"@@N:{pidx}@@ = @@R:{pidx}@@;")
    return t_lines, e_lines, uncond_ff

  def _try_compile_branchless_if(self, stmt: ast.If):
    """If `not is_ff` and both `body` and `orelse` are pure scalar `@=`
    assignments to the exact same set of <=64-bit signals, emit branchless `?:`."""
    if self.is_ff or not stmt.orelse:
      return None

    def extract_pure_assigns(slist):
      out = []
      seen = set()
      for s in slist:
        if not (isinstance(s, ast.AugAssign) and isinstance(s.op, ast.MatMult)):
          return None
        ok, py_obj = self._try_resolve_py_obj(s.target)
        if not (ok and isinstance(py_obj, self.CppBitsCls) and py_obj.nbits <= 64):
          return None
        oid = id(py_obj)
        if oid in seen:
          return None
        seen.add(oid)
        out.append((py_obj, s.value))
      return out

    t_list = extract_pure_assigns(stmt.body)
    f_list = extract_pure_assigns(stmt.orelse)
    if not t_list or not f_list or len(t_list) != len(f_list):
      return None
    f_map = {id(obj): val_node for obj, val_node in f_list}
    if any(id(obj) not in f_map for obj, _ in t_list):
      return None

    # Ensure neither condition nor any branch RHS reads a signal written by
    # another statement in the same if (prevents intra-branch RAW/WAR hazards).
    w_ids = {id(obj) for obj, _ in t_list}
    saved_reads = set(self.read_ids)
    saved_params_len = len(self.sig_params)
    saved_consts_len = len(self.const_params)

    def _compile_checked_expr(expr_node, expected_nbits, forbidden_ids):
      before = set(self.read_ids)
      self.read_ids.clear()
      res = self._compile_expr(expr_node, expected_nbits=expected_nbits)
      expr_reads = set(self.read_ids)
      self.read_ids.update(before)
      if not expr_reads.isdisjoint(forbidden_ids):
        return None
      return res

    self.read_ids.clear()
    cond_expr = self._compile_bool_expr(stmt.test)
    cond_reads = set(self.read_ids)
    self.read_ids.update(saved_reads)
    if not cond_reads.isdisjoint(w_ids):
      self.read_ids = saved_reads
      return None

    t_exprs = []
    f_exprs = []
    for obj, t_val in t_list:
      forbidden = w_ids - {id(obj)}
      te = _compile_checked_expr(t_val, obj.nbits, forbidden)
      fe = _compile_checked_expr(f_map[id(obj)], obj.nbits, forbidden)
      if te is None or fe is None or te.is_wide_slot or fe.is_wide_slot or te.struct_leaves or fe.struct_leaves:
        self.read_ids = saved_reads
        return None
      t_exprs.append((obj, te))
      f_exprs.append(fe)

    # Emit branchless ternary selects (LLVM turns these into ARM64 csel / NEON bsl.16b!)
    ctmp = self._new_tmp()
    lines = [f"const bool {ctmp} = {cond_expr};"]
    for (obj, te), fe in zip(t_exprs, f_exprs):
      pidx = self._intern_param(obj)
      self.write_ids.add(id(obj))
      nb = obj.nbits
      sel = f"({ctmp} ? ({te.code}) : ({fe.code}))"
      if self.use_u32 and nb == 32:
        lines.append(f"@@W:{pidx}@@ = {sel};")
      else:
        lines.append(f"@@W:{pidx}@@ = ({sel}) & {_mask_lit(nb, self.use_u32)};")
    return lines

  # -----------------------------------------------------------------------
  # Statements
  # -----------------------------------------------------------------------

  def _compile_stmt(self, stmt):
    if isinstance(stmt, ast.Pass):
      return [], set()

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
      if isinstance(target, ast.Name):
        rhs = self._compile_expr(stmt.value)
        if rhs.is_wide_slot or rhs.struct_leaves is not None:
          raise UnsupportedRTL("local variable of wide Bits or BitStruct")
        if self.use_u32 and rhs.nbits is not None and rhs.nbits > 32:
          raise _Need64Bit()
        vname = target.id
        cname = f"_v_{vname}"
        if vname not in self.declared_locals_set:
          self.declared_locals_set.add(vname)
          self.declared_locals.append((vname, rhs.nbits))
        self.locals[vname] = rhs.nbits
        if rhs.nbits is not None:
          if self.use_u32 and rhs.nbits == 32:
            return [f"{cname} = {rhs.code};"], set()
          return [f"{cname} = ({rhs.code}) & {_mask_lit(rhs.nbits, self.use_u32)};"], set()
        return [f"{cname} = {rhs.code};"], set()
      if isinstance(target, ast.Subscript):
        return self._compile_slice_store(target, stmt.value), set()
      raise UnsupportedRTL(f"Unsupported Assign target: {type(target).__name__}")

    if isinstance(stmt, ast.If):
      # Try branchless if-conversion for combinational muxes (zero branch mispredicts!)
      bl = self._try_compile_branchless_if(stmt)
      if bl is not None:
        return bl, set()

      test_expr = self._compile_bool_expr(stmt.test)
      then_lines, then_u = self._compile_stmt_list(stmt.body)
      lines = [f"if ({test_expr}) {{"]
      for ln in then_lines:
        lines.append("  " + ln)
      if stmt.orelse:
        else_lines, else_u = self._compile_stmt_list(stmt.orelse)
        lines.append("} else {")
        for ln in else_lines:
          lines.append("  " + ln)
        uncond_ff = then_u & else_u
      else:
        uncond_ff = set()
      lines.append("}")
      return lines, uncond_ff

    if isinstance(stmt, ast.For):
      return self._compile_for(stmt)

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
      return [], set()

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

    if trip_count <= 64:
      old_const = self.const_locals.get(vname, ("__NONE__",))
      lines = []
      uncond_ff = set()
      for iv in range(start, stop, step):
        self.const_locals[vname] = iv
        sl, su = self._compile_stmt_list(stmt.body)
        lines.extend(sl)
        uncond_ff.update(su)
      if old_const == ("__NONE__",):
        self.const_locals.pop(vname, None)
      else:
        self.const_locals[vname] = old_const
      return lines, uncond_ff

    if self.use_u32:
      raise _Need64Bit()
    cname = f"_v_{vname}"
    old_local = self.locals.get(vname, ("__NONE__",))
    self.locals[vname] = None
    cmp_op = "<" if step > 0 else ">"
    lines = [f"for (int64_t {cname} = {start}; {cname} {cmp_op} {stop}; {cname} += {step}) {{"]
    sl, _ = self._compile_stmt_list(stmt.body)
    for ln in sl:
      lines.append("  " + ln)
    lines.append("}")
    if old_local == ("__NONE__",):
      self.locals.pop(vname, None)
    else:
      self.locals[vname] = old_local
    return lines, set()

  # -----------------------------------------------------------------------
  # Signal assignments: @= (blocking) and <<= (non-blocking)
  # -----------------------------------------------------------------------

  def _compile_signal_assign(self, target, value_node, non_blocking: bool):
    ok, py_obj = self._try_resolve_py_obj(target)
    if ok:
      if isinstance(py_obj, self.CppBitsCls):
        nbits = py_obj.nbits
        if self.use_u32 and nbits > 32:
          raise _Need64Bit()
        rhs = self._compile_expr(value_node, expected_nbits=nbits)
        self.write_ids.add(id(py_obj))
        uncond = {id(py_obj)} if non_blocking else set()
        if nbits <= 64:
          if rhs.is_wide_slot or rhs.struct_leaves is not None:
            raise UnsupportedRTL("storing wide/struct into <=64-bit signal")
          pidx = self._intern_param(py_obj)
          tag = "N" if non_blocking else "W"
          if self.use_u32 and nbits == 32:
            return [f"@@{tag}:{pidx}@@ = {rhs.code};"], uncond
          return [f"@@{tag}:{pidx}@@ = ({rhs.code}) & {_mask_lit(nbits, self.use_u32)};"], uncond
        else:
          self.has_wide_or_slice = True
          slot = self.builder.intern_signal(py_obj)
          return self._emit_wide_store(f"S[{slot}]", nbits, rhs, non_blocking), uncond

      if is_bitstruct_inst(py_obj):
        dst_leaves = _flatten_bitstruct_leaves(py_obj, self.CppBitsCls)
        rhs = self._compile_expr(value_node)
        lines, uncond = self._emit_struct_store_static(dst_leaves, rhs, non_blocking)
        return lines, uncond

      raise UnsupportedRTL(f"Unsupported signal assign target type: {type(py_obj)}")

    if isinstance(target, ast.Subscript):
      ok_base, base = self._try_resolve_py_obj(target.value)
      if ok_base:
        if isinstance(base, list):
          if self._speculative_guard:
            raise _AbortPredication()
          if len(base) > 0 and all(isinstance(x, self.CppBitsCls) and x.nbits <= 32 for x in base):
            nb = base[0].nbits
            if all(x.nbits == nb for x in base):
              self.has_dynamic_array = True
              for x in base:
                self.write_ids.add(id(x))
              aid = self.builder.intern_scalar_dyn_array(
                  base, nb, self.blk, self.is_ff, is_write=True, non_blocking=non_blocking
              )
              idx_expr = self._compile_expr(target.slice)
              if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
                raise UnsupportedRTL("non-scalar array index")
              rhs = self._compile_expr(value_node, expected_nbits=nb)
              if rhs.is_wide_slot or rhs.struct_leaves is not None:
                raise UnsupportedRTL("non-scalar array store RHS")
              fn = f"_dyn_wn_{aid}" if non_blocking else f"_dyn_w_{aid}"
              return [f"{fn}(C32, S, static_cast<uint32_t>({idx_expr.code}), static_cast<uint32_t>({rhs.code}));"], set()
          arr = self._register_signal_array(base)
          idx_expr = self._compile_expr(target.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar array index")
          rhs = self._compile_expr(value_node, expected_nbits=arr.elem_nbits)
          idx_tmp = self._new_tmp()
          lines = [f"uint64_t {idx_tmp} = {idx_expr.code};"]
          if not arr.is_struct:
            store_lines = self._emit_dyn_bits_store(
                f"S[{arr.name}[{idx_tmp}]]", arr.elem_nbits, rhs, non_blocking)
          else:
            store_lines = self._emit_struct_store_indexed(arr, idx_tmp, rhs, non_blocking)
          lines.extend(store_lines)
          return lines, set()

        if isinstance(base, self.CppBitsCls):
          if non_blocking:
            raise UnsupportedRTL("non-blocking slice assignment")
          return self._compile_slice_store(target, value_node), set()

      raise UnsupportedRTL("unsupported subscript assignment target")

    raise UnsupportedRTL(f"cannot resolve assignment target: {ast.dump(target)}")

  def _compile_slice_store(self, target: ast.Subscript, value_node):
    if self.use_u32:
      raise _Need64Bit()
    self.has_wide_or_slice = True
    ok_base, base = self._try_resolve_py_obj(target.value)
    if not (ok_base and isinstance(base, self.CppBitsCls)):
      raise UnsupportedRTL("slice store on non-Bits signal")
    slot = self.builder.intern_signal(base)
    self.write_ids.add(id(base))

    ok_sl, lo, hi = self._try_resolve_slice(target.slice, base.nbits)
    if ok_sl:
      width = hi - lo
      if width > 64:
        raise UnsupportedRTL("wide >64-bit slice store")
      rhs = self._compile_expr(value_node, expected_nbits=width)
      if rhs.is_wide_slot or rhs.struct_leaves is not None:
        raise UnsupportedRTL("non-scalar slice store RHS")
      return [f"bits_set_slice_u64(S[{slot}], {lo}, {hi}, {rhs.code});"]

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

  def _emit_wide_store(self, dst_ptr_expr, nbits, rhs: _Expr, non_blocking: bool):
    if rhs.is_wide_slot:
      if non_blocking:
        return [f"bits_copy_to_next({dst_ptr_expr}, {rhs.slot_expr});"]
      return [f"bits_copy_val({dst_ptr_expr}, {rhs.slot_expr});"]
    if rhs.code is not None and rhs.nbits is None and rhs.code in ("0ULL", "0U", "0"):
      if non_blocking:
        return [f"bits_zero_next({dst_ptr_expr});"]
      return [f"bits_zero_val({dst_ptr_expr});"]
    raise UnsupportedRTL(f"unsupported wide {nbits}-bit store")

  def _emit_dyn_bits_store(self, dst_ptr_expr, nbits, rhs: _Expr, non_blocking: bool):
    if nbits <= 64:
      if rhs.is_wide_slot or rhs.struct_leaves is not None:
        raise UnsupportedRTL("storing wide/struct into <=64-bit signal")
      if non_blocking:
        return [f"bits_write_next_u64({dst_ptr_expr}, {rhs.code});"]
      return [f"bits_write_u64({dst_ptr_expr}, {rhs.code});"]
    return self._emit_wide_store(dst_ptr_expr, nbits, rhs, non_blocking)

  def _emit_struct_store_static(self, dst_leaves, rhs: _Expr, non_blocking: bool):
    if rhs.struct_leaves is None or len(rhs.struct_leaves) != len(dst_leaves):
      raise UnsupportedRTL("BitStruct assignment mismatch")
    lines = []
    uncond = set()
    for dst_b, src_leaf in zip(dst_leaves, rhs.struct_leaves):
      self.write_ids.add(id(dst_b))
      if non_blocking:
        uncond.add(id(dst_b))
      if dst_b.nbits <= 64:
        if self.use_u32 and dst_b.nbits > 32:
          raise _Need64Bit()
        pidx = self._intern_param(dst_b)
        tag = "N" if non_blocking else "W"
        kind = src_leaf[0]
        if kind == "param":
          _, spidx, _ = src_leaf
          lines.append(f"@@{tag}:{pidx}@@ = @@R:{spidx}@@;")
        elif kind == "dyn_slot":
          _, sptr, _ = src_leaf
          lines.append(f"@@{tag}:{pidx}@@ = bits_read_u64({sptr});")
        elif kind == "const_u64":
          _, val, _ = src_leaf
          lines.append(f"@@{tag}:{pidx}@@ = {_int_lit(val, self.use_u32)};")
        elif kind == "expr":
          _, ecode, _ = src_leaf
          lines.append(f"@@{tag}:{pidx}@@ = {ecode};")
        else:
          raise UnsupportedRTL(f"Unexpected struct leaf for <=64b: {kind}")
      else:
        self.has_wide_or_slice = True
        dslot = self.builder.intern_signal(dst_b)
        lines.extend(self._emit_dyn_leaf_copy(f"S[{dslot}]", dst_b.nbits, src_leaf, non_blocking))
    return lines, uncond

  def _emit_struct_store_indexed(self, arr: _StaticArray, idx_tmp: str, rhs: _Expr, non_blocking: bool):
    if rhs.struct_leaves is None or len(rhs.struct_leaves) != len(arr.leaf_nbits):
      raise UnsupportedRTL("Indexed BitStruct assignment mismatch")
    lines = []
    for fidx, (nb, src_leaf) in enumerate(zip(arr.leaf_nbits, rhs.struct_leaves)):
      lines.extend(self._emit_dyn_leaf_copy(
          f"S[{arr.name}[{idx_tmp}][{fidx}]]", nb, src_leaf, non_blocking))
    return lines

  def _emit_dyn_leaf_copy(self, dst_ptr, nb, src_leaf, non_blocking):
    kind = src_leaf[0]
    if kind == "param":
      _, spidx, _ = src_leaf
      fn = "bits_write_next_u64" if non_blocking else "bits_write_u64"
      return [f"{fn}({dst_ptr}, @@R:{spidx}@@);"]
    if kind == "dyn_slot":
      _, src_ptr, _ = src_leaf
      fn = "bits_write_next_u64" if non_blocking else "bits_write_u64"
      return [f"{fn}({dst_ptr}, bits_read_u64({src_ptr}));"]
    if kind == "expr":
      _, ecode, _ = src_leaf
      fn = "bits_write_next_u64" if non_blocking else "bits_write_u64"
      return [f"{fn}({dst_ptr}, {ecode});"]
    if kind == "wide_slot":
      _, src_ptr, _ = src_leaf
      fn = "bits_copy_to_next" if non_blocking else "bits_copy_val"
      return [f"{fn}({dst_ptr}, {src_ptr});"]
    if kind == "const_u64":
      _, val, _ = src_leaf
      fn = "bits_write_next_u64" if non_blocking else "bits_write_u64"
      return [f"{fn}({dst_ptr}, {_int_lit(val, False)});"]
    if kind == "const_zero_wide":
      fn = "bits_zero_next" if non_blocking else "bits_zero_val"
      return [f"{fn}({dst_ptr});"]
    raise UnsupportedRTL(f"Unknown struct leaf kind: {kind}")

  # -----------------------------------------------------------------------
  # Expressions
  # -----------------------------------------------------------------------

  def _compile_bool_expr(self, node):
    e = self._compile_expr(node)
    if e.is_wide_slot or e.struct_leaves is not None:
      raise UnsupportedRTL("wide/struct in boolean condition")
    zero = "0U" if self.use_u32 else "0ULL"
    return f"(({e.code}) != {zero})"

  def _compile_expr(self, node, expected_nbits=None) -> _Expr:
    u32 = self.use_u32

    if isinstance(node, ast.Constant):
      if isinstance(node.value, (int, bool)):
        v = int(node.value)
        if v < 0:
          if expected_nbits is not None and expected_nbits <= 64:
            if u32 and expected_nbits > 32:
              raise _Need64Bit()
            return _Expr(_int_lit(v & ((1 << expected_nbits) - 1), u32), None)
          raise UnsupportedRTL("negative integer constant without known width")
        if u32 and v >= (1 << 32):
          raise _Need64Bit()
        if v >= (1 << 64):
          raise UnsupportedRTL("integer constant >= 2^64")
        return _Expr(_int_lit(v, u32), None)
      raise UnsupportedRTL(f"unsupported constant: {type(node.value)}")

    if isinstance(node, ast.Name) and self._ssa_loc_env is not None and node.id in self._ssa_loc_env:
      code_s, nb = self._ssa_loc_env[node.id]
      return _Expr(code_s, nb)

    if isinstance(node, ast.Name) and node.id in self.locals:
      nb = self.locals[node.id]
      if nb is None:
        return _Expr(f"static_cast<{'uint32_t' if u32 else 'uint64_t'}>(_v_{node.id})", None)
      return _Expr(f"_v_{node.id}", nb)

    ok, py_obj = self._try_resolve_py_obj(node)
    if ok:
      if isinstance(py_obj, self.CppBitsCls):
        if id(py_obj) in self.builder._live_signal_ids or isinstance(node, (ast.Attribute, ast.Subscript)):
          if (not self.is_ff) and self._ssa_sig_env is not None and id(py_obj) in self._ssa_sig_env:
            return _Expr(self._ssa_sig_env[id(py_obj)], py_obj.nbits)
          self.read_ids.add(id(py_obj))
          if py_obj.nbits <= 64:
            pidx = self._intern_param(py_obj)
            return _Expr(f"@@R:{pidx}@@", py_obj.nbits)
          if u32:
            raise _Need64Bit()
          self.has_wide_or_slice = True
          slot = self.builder.intern_signal(py_obj)
          return _Expr(None, py_obj.nbits, is_wide_slot=True, slot_expr=f"S[{slot}]")
        else:
          # Immutable closure/global Bits constant -> parameterize so heterogeneous
          # constants (like PipeStageRTL(i)'s k) still roll into ONE SIMD loop!
          if py_obj.nbits <= 64:
            kidx = self._intern_const(py_obj.uint(), py_obj.nbits)
            return _Expr(f"@@K:{kidx}@@", py_obj.nbits)
          if u32:
            raise _Need64Bit()
          self.has_wide_or_slice = True
          slot = self.builder.intern_signal(py_obj)
          return _Expr(None, py_obj.nbits, is_wide_slot=True, slot_expr=f"S[{slot}]")

      if is_bitstruct_inst(py_obj):
        leaves = _flatten_bitstruct_leaves(py_obj, self.CppBitsCls)
        is_live = isinstance(node, (ast.Attribute, ast.Subscript)) or any(
            id(lf) in self.builder._live_signal_ids for lf in leaves)
        s_leaves = []
        for lf in leaves:
          if is_live:
            self.read_ids.add(id(lf))
            if lf.nbits <= 64:
              pidx = self._intern_param(lf)
              s_leaves.append(("param", pidx, lf.nbits))
            else:
              if u32:
                raise _Need64Bit()
              self.has_wide_or_slice = True
              slot = self.builder.intern_signal(lf)
              s_leaves.append(("wide_slot", f"S[{slot}]", lf.nbits))
          else:
            if lf.nbits <= 64:
              if u32 and lf.nbits > 32:
                raise _Need64Bit()
              s_leaves.append(("const_u64", lf.uint(), lf.nbits))
            elif lf.uint() == 0:
              if u32:
                raise _Need64Bit()
              self.has_wide_or_slice = True
              s_leaves.append(("const_zero_wide", 0, lf.nbits))
            else:
              if u32:
                raise _Need64Bit()
              self.has_wide_or_slice = True
              slot = self.builder.intern_signal(lf)
              s_leaves.append(("wide_slot", f"S[{slot}]", lf.nbits))
        return _Expr(struct_leaves=s_leaves)

      if isinstance(py_obj, (int, bool)):
        v = int(py_obj)
        if v < 0:
          if expected_nbits is not None and expected_nbits <= 64:
            if u32 and expected_nbits > 32:
              raise _Need64Bit()
            return _Expr(_int_lit(v & ((1 << expected_nbits) - 1), u32), None)
          raise UnsupportedRTL("negative constant int")
        if u32 and v >= (1 << 32):
          raise _Need64Bit()
        if v >= (1 << 64):
          raise UnsupportedRTL("constant int >= 2^64")
        return _Expr(_int_lit(v, u32), None)

      raise UnsupportedRTL(f"unsupported resolved object: {type(py_obj)}")

    if isinstance(node, ast.Subscript):
      return self._compile_subscript_expr(node)

    if isinstance(node, ast.UnaryOp):
      if isinstance(node.op, ast.Invert):
        x = self._compile_expr(node.operand)
        if x.is_wide_slot or x.struct_leaves is not None or x.nbits is None:
          raise UnsupportedRTL("invert on wide/struct/untyped")
        if u32 and x.nbits == 32:
          return _Expr(f"(~({x.code}))", 32)
        return _Expr(f"((~({x.code})) & {_mask_lit(x.nbits, u32)})", x.nbits)
      if isinstance(node.op, ast.Not):
        cond = self._compile_bool_expr(node.operand)
        return _Expr(f"((!{cond}) ? { _int_lit(1, u32) } : { _int_lit(0, u32) })", 1)
      if isinstance(node.op, ast.USub):
        ok_c, v = self._try_resolve_const_int(node)
        if ok_c and expected_nbits is not None and expected_nbits <= 64:
          if u32 and expected_nbits > 32:
            raise _Need64Bit()
          return _Expr(_int_lit(v & ((1 << expected_nbits) - 1), u32), None)
        raise UnsupportedRTL("unary minus")
      raise UnsupportedRTL(f"unsupported UnaryOp: {type(node.op).__name__}")

    if isinstance(node, ast.BinOp):
      return self._compile_binop(node)

    if isinstance(node, ast.BoolOp):
      parts = [self._compile_bool_expr(v) for v in node.values]
      joiner = " && " if isinstance(node.op, ast.And) else " || "
      return _Expr(f"(({joiner.join(parts)}) ? {_int_lit(1, u32)} : {_int_lit(0, u32)})", 1)

    if isinstance(node, ast.Compare):
      return self._compile_compare(node)

    if isinstance(node, ast.IfExp):
      cond = self._compile_bool_expr(node.test)
      t_e = self._compile_expr(node.body, expected_nbits=expected_nbits)
      f_e = self._compile_expr(node.orelse, expected_nbits=expected_nbits)
      if t_e.is_wide_slot or f_e.is_wide_slot or t_e.struct_leaves or f_e.struct_leaves:
        raise UnsupportedRTL("wide/struct in IfExp")
      nb = t_e.nbits if t_e.nbits is not None else f_e.nbits
      return _Expr(f"({cond} ? ({t_e.code}) : ({f_e.code}))", nb)

    if isinstance(node, ast.Call):
      return self._compile_call(node)

    raise UnsupportedRTL(f"Unsupported expression AST: {type(node).__name__}")

  def _compile_subscript_expr(self, node: ast.Subscript) -> _Expr:
    u32 = self.use_u32
    ok_base, base = self._try_resolve_py_obj(node.value)
    if ok_base and isinstance(base, list):
      # Lower small constant-size Bits mux reads (e.g., Mux(Bits32, 2..4)) to a
      # branchless conditional select tree instead of an indirect array lookup.
      # Avoids `has_dynamic_array` so all Mux blocks roll into SIMD loops!
      if 1 <= len(base) <= 4 and all(isinstance(x, Bits) for x in base):
        nb = base[0].nbits
        if all(x.nbits == nb for x in base) and nb <= 64:
          if u32 and nb > 32:
            raise _Need64Bit()
          idx_expr = self._compile_expr(node.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar list index")
          p_codes = []
          for x in base:
            pidx = self._intern_param(x)
            self.read_ids.add(id(x))
            p_codes.append(f"@@R:{pidx}@@")
          n_el = len(base)
          if n_el == 1:
            return _Expr(p_codes[0], nb)
          ic = idx_expr.code
          if n_el == 2:
            return _Expr(f"(({ic}) ? ({p_codes[1]}) : ({p_codes[0]}))", nb)
          if n_el == 3:
            z0 = _int_lit(0, u32)
            z1 = _int_lit(1, u32)
            return _Expr(
                f"((({ic}) == {z0}) ? ({p_codes[0]}) : ((({ic}) == {z1}) ? ({p_codes[1]}) : ({p_codes[2]})))",
                nb,
            )
          m1 = _int_lit(1, u32)
          m2 = _int_lit(2, u32)
          lo_p = f"((({ic}) & {m1}) ? ({p_codes[1]}) : ({p_codes[0]}))"
          hi_p = f"((({ic}) & {m1}) ? ({p_codes[3]}) : ({p_codes[2]}))"
          return _Expr(f"((({ic}) & {m2}) ? ({hi_p}) : ({lo_p}))", nb)
      if 1 <= len(base) <= 4 and all(is_bitstruct_inst(x) for x in base):
        all_leaves = [_flatten_bitstruct_leaves(x, self.CppBitsCls) for x in base]
        nfields = len(all_leaves[0])
        if all(len(lf) == nfields for lf in all_leaves) and all(
            lf.nbits <= 64 for row in all_leaves for lf in row
        ):
          if u32 and any(lf.nbits > 32 for row in all_leaves for lf in row):
            raise _Need64Bit()
          idx_expr = self._compile_expr(node.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar list index")
          ic = idx_expr.code
          n_el = len(base)
          s_leaves = []
          for fidx in range(nfields):
            col = [row[fidx] for row in all_leaves]
            nb = col[0].nbits
            p_codes = []
            for x in col:
              pidx = self._intern_param(x)
              self.read_ids.add(id(x))
              p_codes.append(f"@@R:{pidx}@@")
            if n_el == 1:
              ex = p_codes[0]
            elif n_el == 2:
              ex = f"(({ic}) ? ({p_codes[1]}) : ({p_codes[0]}))"
            elif n_el == 3:
              z0 = _int_lit(0, u32)
              z1 = _int_lit(1, u32)
              ex = f"((({ic}) == {z0}) ? ({p_codes[0]}) : ((({ic}) == {z1}) ? ({p_codes[1]}) : ({p_codes[2]})))"
            else:
              m1 = _int_lit(1, u32)
              m2 = _int_lit(2, u32)
              lo_p = f"((({ic}) & {m1}) ? ({p_codes[1]}) : ({p_codes[0]}))"
              hi_p = f"((({ic}) & {m1}) ? ({p_codes[3]}) : ({p_codes[2]}))"
              ex = f"((({ic}) & {m2}) ? ({hi_p}) : ({lo_p}))"
            s_leaves.append(("expr", ex, nb))
          return _Expr(struct_leaves=s_leaves)
      if self._speculative_guard:
        raise _AbortPredication()
      # Constant-driven ROM array folding (e.g., 128-word instruction ROM shared across cores!)
      if (len(base) > 4 and self.builder.const_sig_vals
          and all(isinstance(x, self.CppBitsCls) and x.nbits <= 32 and id(x) in self.builder.const_sig_vals for x in base)):
        nb = base[0].nbits
        if all(x.nbits == nb for x in base):
          idx_expr = self._compile_expr(node.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar list index")
          rom_vals = tuple(self.builder.const_sig_vals[id(x)] for x in base)
          rom_name = self.builder.intern_const_rom(rom_vals)
          n = len(base)
          ic = f"static_cast<uint32_t>({idx_expr.code})"
          idx_e = f"({ic} & {n - 1}U)" if ((n & (n - 1)) == 0) else f"({ic} < {n}U ? {ic} : 0U)"
          code_s = f"{rom_name}[{idx_e}]" if u32 else f"static_cast<uint64_t>({rom_name}[{idx_e}])"
          return _Expr(code_s, nb)
      # Deduplicated <=32b scalar dynamic array read (candidate for in-place C32 slab!)
      if len(base) > 4 and all(isinstance(x, self.CppBitsCls) and x.nbits <= 32 for x in base):
        nb = base[0].nbits
        if all(x.nbits == nb for x in base):
          self.has_dynamic_array = True
          for x in base:
            self.read_ids.add(id(x))
          aid = self.builder.intern_scalar_dyn_array(
              base, nb, self.blk, self.is_ff, is_write=False
          )
          idx_expr = self._compile_expr(node.slice)
          if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
            raise UnsupportedRTL("non-scalar list index")
          call_s = f"_dyn_r_{aid}(C32, S, static_cast<uint32_t>({idx_expr.code}))"
          return _Expr(call_s if u32 else f"static_cast<uint64_t>({call_s})", nb)
      arr = self._register_signal_array(base)
      idx_expr = self._compile_expr(node.slice)
      if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
        raise UnsupportedRTL("non-scalar list index")
      if not arr.is_struct:
        if arr.elem_nbits <= 64:
          return _Expr(f"bits_read_u64(S[{arr.name}[{idx_expr.code}]])", arr.elem_nbits)
        return _Expr(None, arr.elem_nbits, is_wide_slot=True,
                     slot_expr=f"S[{arr.name}[{idx_expr.code}]]")
      else:
        s_leaves = []
        for fidx, nb in enumerate(arr.leaf_nbits):
          ptr = f"S[{arr.name}[{idx_expr.code}][{fidx}]]"
          s_leaves.append(("dyn_slot" if nb <= 64 else "wide_slot", ptr, nb))
        return _Expr(struct_leaves=s_leaves)

    base_expr = self._compile_expr(node.value)
    if base_expr.struct_leaves is not None or base_expr.nbits is None:
      raise UnsupportedRTL("subscript on struct or untyped int")

    ok_sl, lo, hi = self._try_resolve_slice(node.slice, base_expr.nbits)
    if ok_sl:
      width = hi - lo
      if width <= 0 or width > 64 or hi > base_expr.nbits:
        raise UnsupportedRTL(f"unsupported slice [{lo}:{hi}] on Bits{base_expr.nbits}")
      if u32 and width > 32:
        raise _Need64Bit()
      if base_expr.is_wide_slot:
        return _Expr(f"bits_slice_u64({base_expr.slot_expr}, {lo}, {hi})", width)
      if lo == 0:
        if u32 and width == 32:
          return _Expr(f"({base_expr.code})", 32)
        return _Expr(f"(({base_expr.code}) & {_mask_lit(width, u32)})", width)
      if u32 and width == 32:
        return _Expr(f"(({base_expr.code}) >> {lo}U)", 32)
      return _Expr(f"((({base_expr.code}) >> {lo}{'U' if u32 else 'ULL'}) & {_mask_lit(width, u32)})", width)

    if isinstance(node.slice, ast.Slice):
      raise UnsupportedRTL("dynamic slice bounds")
    idx_expr = self._compile_expr(node.slice)
    if idx_expr.is_wide_slot or idx_expr.struct_leaves is not None:
      raise UnsupportedRTL("non-scalar bit index")
    if base_expr.is_wide_slot:
      return _Expr(
          f"bits_slice_u64({base_expr.slot_expr}, static_cast<uint32_t>({idx_expr.code}), "
          f"static_cast<uint32_t>({idx_expr.code}) + 1)", 1)
    return _Expr(f"((({base_expr.code}) >> ({idx_expr.code})) & {_int_lit(1, u32)})", 1)

  def _compile_binop(self, node: ast.BinOp) -> _Expr:
    u32 = self.use_u32
    l = self._compile_expr(node.left)
    r = self._compile_expr(node.right)
    if l.is_wide_slot or r.is_wide_slot or l.struct_leaves or r.struct_leaves:
      raise UnsupportedRTL("wide/struct binop")

    nb = l.nbits if l.nbits is not None else r.nbits
    if nb is None:
      op_map = {
          ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "/",
          ast.Mod: "%", ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^",
          ast.LShift: "<<", ast.RShift: ">>",
      }
      op_s = op_map.get(type(node.op))
      if op_s is None:
        raise UnsupportedRTL(f"unsupported int binop: {type(node.op).__name__}")
      return _Expr(f"(({l.code}) {op_s} ({r.code}))", None)

    if u32 and nb > 32:
      raise _Need64Bit()

    mask = _mask_lit(nb, u32)
    no_mask = (u32 and nb == 32) or (not u32 and nb == 64)
    op = node.op
    if isinstance(op, ast.Add):
      return _Expr(f"(({l.code}) + ({r.code}))" if no_mask else f"((({l.code}) + ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Sub):
      return _Expr(f"(({l.code}) - ({r.code}))" if no_mask else f"((({l.code}) - ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Mult):
      return _Expr(f"(({l.code}) * ({r.code}))" if no_mask else f"((({l.code}) * ({r.code})) & {mask})", nb)
    if isinstance(op, ast.FloorDiv):
      if self._speculative_guard:
        raise _AbortPredication()
      return _Expr(f"(({l.code}) / ({r.code}))" if no_mask else f"((({l.code}) / ({r.code})) & {mask})", nb)
    if isinstance(op, ast.Mod):
      if self._speculative_guard:
        raise _AbortPredication()
      return _Expr(f"(({l.code}) % ({r.code}))" if no_mask else f"((({l.code}) % ({r.code})) & {mask})", nb)
    if isinstance(op, ast.BitAnd):
      return _Expr(f"(({l.code}) & ({r.code}))", nb)
    if isinstance(op, ast.BitOr):
      return _Expr(f"(({l.code}) | ({r.code}))", nb)
    if isinstance(op, ast.BitXor):
      return _Expr(f"(({l.code}) ^ ({r.code}))", nb)
    if isinstance(op, ast.LShift):
      # Constant shift optimization: emits direct native `<< sh` (vectorizable!)
      ok_sh, sh = self._try_resolve_const_int(node.right)
      if ok_sh and sh >= 0:
        if sh >= nb:
          return _Expr(_int_lit(0, u32), nb)
        if sh == 0:
          return _Expr(f"({l.code})", nb)
        if no_mask:
          return _Expr(f"(({l.code}) << {sh}{'U' if u32 else 'ULL'})", nb)
        return _Expr(f"((({l.code}) << {sh}{'U' if u32 else 'ULL'}) & {mask})", nb)
      if u32:
        return _Expr(f"lshift_u32({l.code}, {r.code}, {nb})", nb)
      return _Expr(f"lshift_u64({l.code}, {r.code}, {nb})", nb)
    if isinstance(op, ast.RShift):
      ok_sh, sh = self._try_resolve_const_int(node.right)
      if ok_sh and sh >= 0:
        if sh >= nb:
          return _Expr(_int_lit(0, u32), nb)
        if sh == 0:
          return _Expr(f"({l.code})", nb)
        return _Expr(f"(({l.code}) >> {sh}{'U' if u32 else 'ULL'})", nb)
      if u32:
        return _Expr(f"rshift_u32({l.code}, {r.code})", nb)
      return _Expr(f"rshift_u64({l.code}, {r.code})", nb)
    raise UnsupportedRTL(f"unsupported binop: {type(op).__name__}")

  def _compile_compare(self, node: ast.Compare) -> _Expr:
    u32 = self.use_u32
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
    return _Expr(f"(({' && '.join(parts)}) ? {_int_lit(1, u32)} : {_int_lit(0, u32)})", 1)

  def _compile_call(self, node: ast.Call) -> _Expr:
    u32 = self.use_u32
    ok_fn, fn_obj = self._try_resolve_py_obj(node.func)
    if not ok_fn:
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
      if u32 and w > 32:
        raise _Need64Bit()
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
      if u32:
        if w > 32:
          raise _Need64Bit()
        if val.nbits >= w:
          return _Expr(f"({val.code})" if w == 32 else f"(({val.code}) & {_mask_lit(w, True)})", w)
        sbit = f"0x{(1 << (val.nbits - 1)):x}U"
        sex = f"((({val.code}) ^ {sbit}) - {sbit})"
        return _Expr(sex if w == 32 else f"({sex} & {_mask_lit(w, True)})", w)
      return _Expr(f"sext_u64({val.code}, {val.nbits}, {w})", w)

    if fn_obj is trunc:
      if len(node.args) != 2 or node.keywords:
        raise UnsupportedRTL("invalid trunc call")
      val = self._compile_expr(node.args[0])
      w = self._resolve_width_arg(node.args[1])
      if u32 and w > 32:
        raise _Need64Bit()
      if val.struct_leaves or w > 64:
        raise UnsupportedRTL("wide/struct trunc")
      if val.is_wide_slot:
        return _Expr(f"bits_slice_u64({val.slot_expr}, 0, {w})", w)
      if u32 and w == 32:
        return _Expr(f"({val.code})", 32)
      return _Expr(f"(({val.code}) & {_mask_lit(w, u32)})", w)

    if fn_obj is concat:
      if not node.args or node.keywords:
        raise UnsupportedRTL("empty or kwarg concat")
      elems = [self._compile_expr(a) for a in node.args]
      total_bits = 0
      for e in elems:
        if e.is_wide_slot or e.struct_leaves or e.nbits is None:
          raise UnsupportedRTL("wide/struct/untyped concat arg")
        total_bits += e.nbits
      if u32 and total_bits > 32:
        raise _Need64Bit()
      if total_bits > 64:
        raise UnsupportedRTL("concat > 64 bits")
      shift = total_bits
      terms = []
      for e in elems:
        shift -= e.nbits
        if shift == 0:
          terms.append(f"({e.code})")
        else:
          terms.append(f"(({e.code}) << {shift}{'U' if u32 else 'ULL'})")
      return _Expr(f"({' | '.join(terms)})", total_bits)

    if fn_obj is reduce_and and len(node.args) == 1:
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves or val.nbits is None:
        raise UnsupportedRTL("wide reduce_and")
      if u32:
        m = _mask_lit(val.nbits, True)
        return _Expr(f"(((({val.code}) & {m}) == {m}) ? 1U : 0U)", 1)
      return _Expr(f"reduce_and_u64({val.code}, {val.nbits})", 1)

    if fn_obj is reduce_or and len(node.args) == 1:
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves:
        raise UnsupportedRTL("wide reduce_or")
      return _Expr(f"((({val.code}) != {_int_lit(0, u32)}) ? {_int_lit(1, u32)} : {_int_lit(0, u32)})", 1)

    if fn_obj is reduce_xor and len(node.args) == 1:
      if u32:
        raise _Need64Bit()
      val = self._compile_expr(node.args[0])
      if val.is_wide_slot or val.struct_leaves or val.nbits is None:
        raise UnsupportedRTL("wide reduce_xor")
      return _Expr(f"reduce_xor_u64({val.code}, {val.nbits})", 1)

    if isinstance(fn_obj, type) and issubclass(fn_obj, Bits):
      if fn_obj is Bits or fn_obj is self.CppBitsCls:
        if len(node.args) < 1 or len(node.args) > 2:
          raise UnsupportedRTL("unsupported Bits(...) call")
        ok_w, w = self._try_resolve_const_int(node.args[0])
        if not ok_w or w > 64:
          raise UnsupportedRTL("wide or dynamic Bits(N)")
        if u32 and w > 32:
          raise _Need64Bit()
        if len(node.args) == 1:
          return _Expr(_int_lit(0, u32), w)
        val = self._compile_expr(node.args[1], expected_nbits=w)
        if val.is_wide_slot or val.struct_leaves:
          raise UnsupportedRTL("wide/struct in Bits()")
        if u32 and w == 32:
          return _Expr(f"({val.code})", 32)
        return _Expr(f"(({val.code}) & {_mask_lit(w, u32)})", w)
      else:
        w = fn_obj.nbits
        if u32 and w > 32:
          raise _Need64Bit()
        if w > 64:
          raise UnsupportedRTL("wide BitsN() call")
        if len(node.args) == 0:
          return _Expr(_int_lit(0, u32), w)
        if len(node.args) == 1:
          val = self._compile_expr(node.args[0], expected_nbits=w)
          if val.is_wide_slot or val.struct_leaves:
            raise UnsupportedRTL("wide/struct in BitsN()")
          if u32 and w == 32:
            return _Expr(f"({val.code})", 32)
          return _Expr(f"(({val.code}) & {_mask_lit(w, u32)})", w)

    raise UnsupportedRTL(f"unsupported call: {fn_obj}")

  def _resolve_width_arg(self, node):
    ok, v = self._try_resolve_const_int(node)
    if ok:
      return int(v)
    ok_o, obj = self._try_resolve_py_obj(node)
    if ok_o and isinstance(obj, type) and issubclass(obj, Bits):
      return int(obj.nbits)
    raise UnsupportedRTL("non-constant width argument")
