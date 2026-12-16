"""
==========================================================================
RustCodegen.py
==========================================================================
Hybrid Python-AST -> Cranelift JIT IR lowering pass and fused segment
builder for `RustCompiledPassGroup`.

Compiles eligible pure-RTL `@update` and `@update_ff` blocks — together
with native `NetCopy`, `FlipAll`, and `SccLoop` steps — into compact IR
tuples compiled in-process by `rust/jit.rs` (Cranelift) operating
zero-copy in place on the live `pymtl3._rust.Bits` signal storage.

Any block using non-RTL Python features (method ports, greenlets,
arbitrary Python objects, unsupported wide arithmetic) raises
`UnsupportedRTL` and seamlessly stays a `PyCallable` step sharing the
exact same live `Bits` memory with zero marshaling.

Author : Yanghui Ou, Moyang Wang
  Date : Dec 11, 2026; Dec 15, 2026
"""
import ast
import builtins

from pymtl3 import _rust
from pymtl3.datatypes import (
  Bits,
  concat,
  is_bitstruct_class,
  is_bitstruct_inst,
  reduce_and,
  reduce_or,
  reduce_xor,
  sext,
  trunc,
  zext,
)

RsBits = _rust.Bits

#-------------------------------------------------------------------------
# Exceptions & Helpers
#-------------------------------------------------------------------------

class UnsupportedRTL( Exception ):
  pass

def _mask64( nbits ):
  if nbits >= 64:
    return 0xffffffffffffffff
  return ( 1 << nbits ) - 1

# Flatten a BitStruct (or nested list) into leaf `RsBits` in field order.
def _flatten_leaves( obj ):
  if isinstance( obj, RsBits ):
    return [ obj ]
  if isinstance( obj, list ):
    out = []
    for item in obj:
      out.extend( _flatten_leaves( item ) )
    return out
  if is_bitstruct_inst( obj ):
    out = []
    for fname in type( obj ).__bitstruct_fields__:
      out.extend( _flatten_leaves( getattr( obj, fname ) ) )
    return out
  raise UnsupportedRTL( f"Non-Bits leaf in BitStruct: {type( obj )}" )

#-------------------------------------------------------------------------
# Lowered Expression Descriptor
#-------------------------------------------------------------------------
# Represents either:
# - scalar <= 64-bit value: `ir` is a Rust `JitExpr` tuple, `nbits` is
#   int width (or None for untyped Python int literal)
# - wide > 64-bit signal: `wide_slot` is int slot index, `nbits` > 64
# - wide > 64-bit dynamic array read: `wide_arr` is `(tid, len, idx_ir)`
# - BitStruct: `struct_leaves` is list of descriptors:
#     ("sig", slot, nb) | ("wsig", slot, nb)
#     | ("arr", tid, len, idx_var, nb) | ("warr", tid, len, idx_var, nb)
#     | ("expr", ir, nb) | ("wzero", nb)

class _Expr:
  __slots__ = ( "ir", "nbits", "wide_slot", "wide_arr", "struct_leaves" )

  def __init__( s, ir=None, nbits=None, wide_slot=None,
                wide_arr=None, struct_leaves=None ):
    s.ir            = ir
    s.nbits         = nbits
    s.wide_slot     = wide_slot
    s.wide_arr      = wide_arr
    s.struct_leaves = struct_leaves

  def is_scalar( s ):
    return (
      s.ir is not None
      and s.wide_slot is None
      and s.wide_arr is None
      and s.struct_leaves is None
    )

#-------------------------------------------------------------------------
# RustJitBuilder
#-------------------------------------------------------------------------
# Holds the global live-signal table, dynamic array slot tables, and
# per-block compiled IR cache for one simulation model.

class RustJitBuilder:

  def __init__( s, top, sig_map, const_sig_vals=None ):
    s.top            = top
    s.sig_map        = sig_map
    s.const_sig_vals = const_sig_vals or {}

    s.signal_list   = []
    s._sig_to_slot  = {}
    s.tables        = []
    s.table_is_u32  = []
    s._table_cache  = {}

    s._live_ids = set()
    for _sig, ( _cur, _idx, _is_list, val ) in sig_map.items():
      if isinstance( val, RsBits ):
        s._live_ids.add( id( val ) )
      elif is_bitstruct_inst( val ):
        try:
          for lf in _flatten_leaves( val ):
            s._live_ids.add( id( lf ) )
        except UnsupportedRTL:
          pass

    s.compiled_blks = {}  # blk -> list of IR stmts
    s.failed_blks   = {}  # blk -> reason string
    s._var_counter  = 0

  def new_var_id( s ):
    vid = s._var_counter
    s._var_counter += 1
    return vid

  def intern_signal( s, bits_obj ):
    if not isinstance( bits_obj, RsBits ):
      raise UnsupportedRTL( f"Expected Rust Bits, got {type( bits_obj )}" )
    oid  = id( bits_obj )
    slot = s._sig_to_slot.get( oid )
    if slot is None:
      slot = len( s.signal_list )
      s.signal_list.append( bits_obj )
      s._sig_to_slot[oid] = slot
    return slot

  def intern_table( s, slot_list ):
    has_u32 = any( s.signal_list[sl].nbits <= 32 for sl in slot_list )
    has_u64 = any( 32 < s.signal_list[sl].nbits <= 64 for sl in slot_list )
    if has_u32 and has_u64:
      raise UnsupportedRTL( "Heterogeneous <=32b and 33..64b dynamic signal array" )
    key = ( "arr", tuple( slot_list ) )
    tid = s._table_cache.get( key )
    if tid is None:
      tid = len( s.tables )
      s.tables.append( list( slot_list ) )
      is_u32 = all( s.signal_list[sl].nbits <= 32 for sl in slot_list )
      s.table_is_u32.append( is_u32 )
      s._table_cache[key] = tid
    return tid

  def intern_u32_table( s, u32_list ):
    key = ( "u32", tuple( u32_list ) )
    tid = s._table_cache.get( key )
    if tid is None:
      tid = len( s.tables )
      s.tables.append( list( u32_list ) )
      s.table_is_u32.append( True )
      s._table_cache[key] = tid
    return tid

  # Try to lower one `@update` or `@update_ff` block into IR statements.
  # Returns list of IR stmts on success, or None (triggering PyCallable).
  def try_compile_block( s, blk, is_ff=False ):
    if blk in s.compiled_blks:
      return s.compiled_blks[blk]
    if blk in s.failed_blks:
      return None

    greenlet_map = getattr( s.top._dag, "blk_greenlet_mapping", {} )
    if blk in greenlet_map or blk in greenlet_map.values():
      s.failed_blks[blk] = "greenlet"
      return None

    try:
      hostobj = s.top.get_update_block_host_component( blk )
    except Exception as e:
      s.failed_blks[blk] = f"no hostobj: {e}"
      return None

    info = hostobj.get_update_block_info( blk )
    if info is None:
      s.failed_blks[blk] = "no update_block_info"
      return None

    _is_lambda, _src, _lineno, _filename, ast_mod = info
    if not isinstance( ast_mod, ast.Module ) or len( ast_mod.body ) != 1:
      s.failed_blks[blk] = "unexpected AST root"
      return None
    fn_node = ast_mod.body[0]
    if not isinstance( fn_node, ast.FunctionDef ):
      s.failed_blks[blk] = "not FunctionDef"
      return None

    # Build static name environment from builtins + globals + closure
    env = dict( vars( builtins ) )
    env.update( getattr( blk, "__globals__", {} ) )
    code = getattr( blk, "__code__", None )
    clos = getattr( blk, "__closure__", None )
    if code is not None and clos is not None:
      for name, cell in zip( code.co_freevars, clos ):
        try:
          env[name] = cell.cell_contents
        except ValueError:
          pass
    if "s" not in env:
      env["s"] = hostobj

    try:
      compiler = _BlockCompiler( s, hostobj, env, is_ff )
      stmts    = compiler.compile_stmts( fn_node.body )
    except UnsupportedRTL as e:
      s.failed_blks[blk] = str( e )
      return None
    except Exception as e:
      s.failed_blks[blk] = f"error: {type( e ).__name__}: {e}"
      return None

    s.compiled_blks[blk] = stmts
    return stmts

#-------------------------------------------------------------------------
# _BlockCompiler
#-------------------------------------------------------------------------
# Lowers one Python `ast.FunctionDef` body into Rust JIT IR statements.

_BINOP_MAP = {
  ast.Add      : "add",
  ast.Sub      : "sub",
  ast.Mult     : "mul",
  ast.FloorDiv : "div",
  ast.Mod      : "mod",
  ast.BitAnd   : "and",
  ast.BitOr    : "or",
  ast.BitXor   : "xor",
  ast.LShift   : "shl",
  ast.RShift   : "shr",
}

_CMPOP_MAP = {
  ast.Eq    : "eq",
  ast.NotEq : "ne",
  ast.Lt    : "lt",
  ast.LtE   : "le",
  ast.Gt    : "gt",
  ast.GtE   : "ge",
}

class _BlockCompiler:

  def __init__( s, builder, hostobj, env, is_ff ):
    s.builder   = builder
    s.hostobj   = hostobj
    s.env       = env
    s.is_ff     = is_ff
    s.locals    = {}  # name -> (var_id, nbits_or_None)
    s.loop_vars = {}  # name -> int (compile-time unrolled loop index)

  #-----------------------------------------------------------------------
  # Static Python Object Resolution
  #-----------------------------------------------------------------------

  def _try_resolve_py( s, node ):
    if isinstance( node, ast.Constant ):
      return True, node.value

    if isinstance( node, ast.Name ):
      if node.id in s.loop_vars:
        return True, s.loop_vars[node.id]
      if node.id in s.locals:
        return False, None
      if node.id in s.env:
        return True, s.env[node.id]
      return False, None

    if isinstance( node, ast.Attribute ):
      ok, base = s._try_resolve_py( node.value )
      if not ok:
        return False, None
      if hasattr( base, node.attr ):
        return True, getattr( base, node.attr )
      return False, None

    if isinstance( node, ast.Subscript ):
      ok_b, base = s._try_resolve_py( node.value )
      if not ok_b:
        return False, None
      if isinstance( base, ( list, tuple ) ):
        sl_node = node.slice
        if isinstance( sl_node, ast.Index ):  # Python < 3.9 compat
          sl_node = sl_node.value
        if isinstance( sl_node, ast.Slice ):
          return False, None
        ok_i, idx = s._try_resolve_py( sl_node )
        if ok_i and isinstance( idx, int ) and not isinstance( idx, bool ):
          try:
            return True, base[idx]
          except Exception:
            return False, None
      return False, None

    # Allow compile-time arithmetic on loop variables / int constants
    if isinstance( node, ast.BinOp ):
      ok_l, lv = s._try_resolve_py( node.left )
      ok_r, rv = s._try_resolve_py( node.right )
      if ( ok_l and ok_r
           and isinstance( lv, int ) and not isinstance( lv, bool )
           and isinstance( rv, int ) and not isinstance( rv, bool ) ):
        op = node.op
        if isinstance( op, ast.Add ):
          return True, lv + rv
        if isinstance( op, ast.Sub ):
          return True, lv - rv
        if isinstance( op, ast.Mult ):
          return True, lv * rv
        if isinstance( op, ast.FloorDiv ) and rv != 0:
          return True, lv // rv
        if isinstance( op, ast.Mod ) and rv != 0:
          return True, lv % rv
        if isinstance( op, ast.LShift ) and rv >= 0:
          return True, lv << rv
        if isinstance( op, ast.RShift ) and rv >= 0:
          return True, lv >> rv
        if isinstance( op, ast.BitAnd ):
          return True, lv & rv
        if isinstance( op, ast.BitOr ):
          return True, lv | rv
        if isinstance( op, ast.BitXor ):
          return True, lv ^ rv
      return False, None

    if isinstance( node, ast.UnaryOp ):
      ok_v, v = s._try_resolve_py( node.operand )
      if ok_v and isinstance( v, int ) and not isinstance( v, bool ):
        if isinstance( node.op, ast.USub ):
          return True, -v
        if isinstance( node.op, ast.UAdd ):
          return True, +v
        if isinstance( node.op, ast.Invert ):
          return True, ~v
      return False, None

    if isinstance( node, ast.Call ):
      ok_fn, fn = s._try_resolve_py( node.func )
      if ok_fn and fn is len and len( node.args ) == 1 and not node.keywords:
        ok_a, a = s._try_resolve_py( node.args[0] )
        if ok_a and isinstance( a, ( list, tuple ) ):
          return True, len( a )
      return False, None

    return False, None

  def _try_resolve_slice( s, sl_node, total_nbits ):
    if isinstance( sl_node, ast.Index ):
      sl_node = sl_node.value
    if isinstance( sl_node, ast.Slice ):
      if sl_node.step is not None:
        return False, 0, 0
      lo = 0
      hi = total_nbits
      if sl_node.lower is not None:
        ok, v = s._try_resolve_py( sl_node.lower )
        if not ok or not isinstance( v, int ):
          return False, 0, 0
        lo = v if v >= 0 else total_nbits + v
      if sl_node.upper is not None:
        ok, v = s._try_resolve_py( sl_node.upper )
        if not ok or not isinstance( v, int ):
          return False, 0, 0
        hi = v if v >= 0 else total_nbits + v
      if 0 <= lo < hi <= total_nbits:
        return True, lo, hi
      return False, 0, 0

    # Named slice object (e.g. `s.inst[OPCODE]`)
    ok, v = s._try_resolve_py( sl_node )
    if ok and isinstance( v, slice ) and v.step is None:
      lo = 0 if v.start is None else v.start
      hi = total_nbits if v.stop is None else v.stop
      if lo < 0:
        lo += total_nbits
      if hi < 0:
        hi += total_nbits
      if 0 <= lo < hi <= total_nbits:
        return True, lo, hi
    return False, 0, 0

  #-----------------------------------------------------------------------
  # Statement Lowering
  #-----------------------------------------------------------------------

  def compile_stmts( s, body ):
    out = []
    for stmt in body:
      out.extend( s._compile_stmt( stmt ) )
    return out

  def _compile_stmt( s, stmt ):
    if isinstance( stmt, ast.Pass ):
      return []

    if isinstance( stmt, ast.If ):
      return s._compile_if( stmt )

    if isinstance( stmt, ast.For ):
      return s._compile_for( stmt )

    if isinstance( stmt, ast.AugAssign ):
      if isinstance( stmt.op, ast.MatMult ):
        return s._compile_signal_write( stmt.target, stmt.value, False )
      if isinstance( stmt.op, ast.LShift ):
        # Distinguish `s.reg <<= val` (non-blocking) vs `local <<= n`
        if isinstance( stmt.target, ast.Name ) and stmt.target.id in s.locals:
          return s._compile_local_aug( stmt )
        return s._compile_signal_write( stmt.target, stmt.value, True )
      return s._compile_local_aug( stmt )

    if isinstance( stmt, ast.Assign ):
      if len( stmt.targets ) != 1:
        raise UnsupportedRTL( "multi-target assign" )
      tgt = stmt.targets[0]
      if isinstance( tgt, ast.Name ):
        return s._compile_local_assign( tgt.id, stmt.value )
      if isinstance( tgt, ast.Subscript ):
        return s._compile_slice_write( tgt, stmt.value )
      raise UnsupportedRTL( f"unsupported assign target {type( tgt )}" )

    if isinstance( stmt, ast.Expr ) and isinstance( stmt.value, ast.Constant ):
      return []  # docstring

    raise UnsupportedRTL( f"unsupported stmt {type( stmt ).__name__}" )

  def _compile_if( s, stmt ):
    # Fold compile-time constant conditions (e.g. `if nports == 1:`)
    ok, cval = s._try_resolve_py( stmt.test )
    if ( ok and isinstance( cval, ( int, bool ) )
         and not isinstance( cval, RsBits ) ):
      return s.compile_stmts( stmt.body if cval else stmt.orelse )

    pre  = []
    cond = s._compile_expr( stmt.test, pre )
    if not cond.is_scalar():
      raise UnsupportedRTL( "non-scalar if condition" )

    # Snapshot locals before branches so new locals introduced inside a
    # branch stay well-typed across joins.
    saved_locals = dict( s.locals )
    then_stmts   = s.compile_stmts( stmt.body )
    then_locals  = dict( s.locals )

    s.locals    = dict( saved_locals )
    else_stmts  = s.compile_stmts( stmt.orelse )
    else_locals = dict( s.locals )

    # Merge any local assigned in both branches (prefer known nbits)
    merged = dict( saved_locals )
    for name, ( vid, nb ) in then_locals.items():
      if name not in merged:
        if name in else_locals:
          e_vid, e_nb = else_locals[name]
          if e_vid != vid:
            # Copy else's var into then's var so post-if reads one var_id
            else_stmts.append( ( "vs", vid, ( "v", e_vid ) ) )
          merged[name] = ( vid, nb if nb is not None else e_nb )
        else:
          merged[name] = ( vid, nb )
    for name, ( vid, nb ) in else_locals.items():
      if name not in merged:
        merged[name] = ( vid, nb )
    s.locals = merged

    pre.append( ( "if", cond.ir, then_stmts, else_stmts ) )
    return pre

  def _compile_for( s, stmt ):
    if stmt.orelse:
      raise UnsupportedRTL( "for-else not supported" )
    if not isinstance( stmt.target, ast.Name ):
      raise UnsupportedRTL( "non-Name for target" )
    if not isinstance( stmt.iter, ast.Call ):
      raise UnsupportedRTL( "for iter must be range(...)" )
    ok_fn, fn = s._try_resolve_py( stmt.iter.func )
    if not ok_fn or fn is not range or stmt.iter.keywords:
      raise UnsupportedRTL( "for iter must be static range(...)" )

    rargs = []
    for a in stmt.iter.args:
      ok_a, av = s._try_resolve_py( a )
      if not ok_a or not isinstance( av, int ):
        raise UnsupportedRTL( "non-static range bound" )
      rargs.append( av )

    rng = range( *rargs )
    if len( rng ) > 256:
      raise UnsupportedRTL( f"loop unroll too large ({len( rng )})" )

    vname    = stmt.target.id
    had_prev = vname in s.loop_vars
    prev_val = s.loop_vars.get( vname )
    out      = []
    try:
      for i in rng:
        s.loop_vars[vname] = i
        out.extend( s.compile_stmts( stmt.body ) )
    finally:
      if had_prev:
        s.loop_vars[vname] = prev_val
      else:
        s.loop_vars.pop( vname, None )
    return out

  def _compile_local_assign( s, name, val_node ):
    pre = []
    rhs = s._compile_expr( val_node, pre )
    if not rhs.is_scalar():
      raise UnsupportedRTL( f"non-scalar local variable '{name}'" )
    if name in s.locals:
      vid, _ = s.locals[name]
    else:
      vid = s.builder.new_var_id()
    s.locals[name] = ( vid, rhs.nbits )
    pre.append( ( "vs", vid, rhs.ir ) )
    return pre

  def _compile_local_aug( s, stmt ):
    if ( not isinstance( stmt.target, ast.Name )
         or stmt.target.id not in s.locals ):
      raise UnsupportedRTL( "augassign on non-local" )
    op_name = _BINOP_MAP.get( type( stmt.op ) )
    if op_name is None:
      raise UnsupportedRTL( f"unsupported augop {type( stmt.op )}" )
    pre      = []
    vid, nb  = s.locals[stmt.target.id]
    rhs      = s._compile_expr( stmt.value, pre, expected_nbits=nb )
    if not rhs.is_scalar():
      raise UnsupportedRTL( "non-scalar augassign RHS" )
    if nb is not None:
      res_nb = nb
    else:
      res_nb = rhs.nbits if rhs.nbits is not None else 64
    if op_name in ( "shl", "shr" ) and nb is not None:
      res_nb = nb
    expr_ir = ( "bin", op_name, ( "v", vid ), rhs.ir, res_nb )
    pre.append( ( "vs", vid, expr_ir ) )
    s.locals[stmt.target.id] = ( vid, res_nb )
    return pre

  #-----------------------------------------------------------------------
  # Signal, Dynamic Array, BitStruct, and Slice Writes
  #-----------------------------------------------------------------------

  def _compile_signal_write( s, target, value_node, non_blocking ):
    # 1. Statically resolved target (Bits or BitStruct)
    ok, py_tgt = s._try_resolve_py( target )
    if ok:
      if isinstance( py_tgt, RsBits ):
        slot = s.builder.intern_signal( py_tgt )
        pre  = []
        rhs  = s._compile_expr( value_node, pre, expected_nbits=py_tgt.nbits )
        pre.extend(
          s._emit_bits_store( slot, py_tgt.nbits, rhs, non_blocking )
        )
        return pre
      if is_bitstruct_inst( py_tgt ):
        leaves = _flatten_leaves( py_tgt )
        pre    = []
        rhs    = s._compile_expr(
          value_node, pre, expected_nbits=py_tgt.nbits
        )
        pre.extend(
          s._emit_struct_store_static( leaves, rhs, non_blocking )
        )
        return pre
      raise UnsupportedRTL( f"write to non-signal {type( py_tgt )}" )

    # 2. Subscript target: dynamic array `arr[idx]` or slice `sig[lo:hi]`
    if isinstance( target, ast.Subscript ):
      ok_b, base = s._try_resolve_py( target.value )
      if ok_b and isinstance( base, list ) and len( base ) > 0:
        return s._compile_dyn_arr_write(
          base, target.slice, value_node, non_blocking
        )
      if not non_blocking:
        return s._compile_slice_write( target, value_node )

    # 3. Attribute on dynamic array element: `s.regs[waddr].field @= val`
    if ( isinstance( target, ast.Attribute )
         and isinstance( target.value, ast.Subscript ) ):
      ok_b, base = s._try_resolve_py( target.value.value )
      if ok_b and isinstance( base, list ) and len( base ) > 0:
        if all( hasattr( elem, target.attr ) for elem in base ):
          proj = [ getattr( elem, target.attr ) for elem in base ]
          return s._compile_dyn_arr_write(
            proj, target.value.slice, value_node, non_blocking
          )

    raise UnsupportedRTL( f"unresolved write target {ast.dump( target )}" )

  def _compile_dyn_arr_write(
    s, base_list, slice_node, value_node, non_blocking
  ):
    if isinstance( slice_node, ast.Index ):
      slice_node = slice_node.value
    if isinstance( slice_node, ast.Slice ):
      raise UnsupportedRTL( "slice write on list" )

    pre      = []
    idx_expr = s._compile_expr( slice_node, pre )
    if not idx_expr.is_scalar():
      raise UnsupportedRTL( "non-scalar array index" )

    if all( isinstance( x, RsBits ) for x in base_list ):
      nb = base_list[0].nbits
      if not all( x.nbits == nb for x in base_list ):
        raise UnsupportedRTL( "heterogeneous Bits array" )
      n_elems = len( base_list )
      if nb <= 64 and 1 <= n_elems <= 4:
        # Lower small constant-size Bits array writes (e.g., 2-entry Queue RF)
        # to inline branchless `ite` selects so they roll into SIMD loops!
        idx_vid = s.builder.new_var_id()
        pre.append( ( "vs", idx_vid, idx_expr.ir ) )
        rhs = s._compile_expr( value_node, pre, expected_nbits=nb )
        if not rhs.is_scalar():
          raise UnsupportedRTL( "non-scalar store to <=64b array" )
        val_vid = s.builder.new_var_id()
        pre.append( ( "vs", val_vid, rhs.ir ) )
        for k, dst_b in enumerate( base_list ):
          sl = s.builder.intern_signal( dst_b )
          cond = ( "bin", "eq", ( "v", idx_vid ), ( "c", k ), 1 )
          pre.append( ( "ss", sl, non_blocking, nb, ( "ite", cond, ( "v", val_vid ), ( "s", sl ) ) ) )
        return pre
      tid = s.builder.intern_table(
        [ s.builder.intern_signal( x ) for x in base_list ]
      )
      rhs = s._compile_expr( value_node, pre, expected_nbits=nb )
      if nb <= 64:
        if not rhs.is_scalar():
          raise UnsupportedRTL( "non-scalar store to <=64b array" )
        pre.append( (
          "as", tid, len( base_list ), idx_expr.ir, non_blocking, nb, rhs.ir
        ) )
        return pre
      # Wide > 64-bit dynamic array element store
      if rhs.wide_slot is not None:
        pre.append( (
          "wcaw", tid, len( base_list ), idx_expr.ir, rhs.wide_slot, non_blocking
        ) )
        return pre
      if rhs.is_scalar() and rhs.ir == ( "c", 0 ):
        pre.append( (
          "wza", tid, len( base_list ), idx_expr.ir, non_blocking
        ) )
        return pre
      raise UnsupportedRTL( "unsupported wide dynamic array store" )

    if all( is_bitstruct_inst( x ) for x in base_list ):
      all_leaves = [ _flatten_leaves( x ) for x in base_list ]
      nfields    = len( all_leaves[0] )
      if not all( len( lf ) == nfields for lf in all_leaves ):
        raise UnsupportedRTL( "heterogeneous BitStruct array" )
      n_elems = len( base_list )
      idx_vid = s.builder.new_var_id()
      pre.append( ( "vs", idx_vid, idx_expr.ir ) )
      rhs = s._compile_expr(
        value_node, pre, expected_nbits=base_list[0].nbits
      )

      if ( 1 <= n_elems <= 4
           and all( lf.nbits <= 64 for row in all_leaves for lf in row )
           and rhs.struct_leaves is not None and len( rhs.struct_leaves ) == nfields ):
        # Lower small constant-size BitStruct array writes (e.g., 2-entry Queue RF)
        # to inline branchless `ite` selects per field so they roll into SIMD loops!
        rhs_vids = []
        ok_scalar = True
        for fidx in range( nfields ):
          lf = rhs.struct_leaves[fidx]
          if lf[0] == "sig":
            rv_ir = ( "s", lf[1] )
          elif lf[0] == "expr":
            rv_ir = lf[1]
          else:
            ok_scalar = False
            break
          vid = s.builder.new_var_id()
          pre.append( ( "vs", vid, rv_ir ) )
          rhs_vids.append( vid )
        if ok_scalar:
          for k, row in enumerate( all_leaves ):
            cond = ( "bin", "eq", ( "v", idx_vid ), ( "c", k ), 1 )
            for fidx, dst_b in enumerate( row ):
              sl = s.builder.intern_signal( dst_b )
              pre.append( (
                "ss", sl, non_blocking, dst_b.nbits,
                ( "ite", cond, ( "v", rhs_vids[fidx] ), ( "s", sl ) )
              ) )
          return pre

      if rhs.struct_leaves is not None and len( rhs.struct_leaves ) == nfields:
        for fidx in range( nfields ):
          col = [ lf[fidx] for lf in all_leaves ]
          nb  = col[0].nbits
          tid = s.builder.intern_table(
            [ s.builder.intern_signal( x ) for x in col ]
          )
          pre.extend( s._emit_leaf_to_arr(
            tid, len( col ), ( "v", idx_vid ), nb,
            rhs.struct_leaves[fidx], non_blocking,
          ) )
        return pre

      if rhs.is_scalar() and rhs.ir == ( "c", 0 ):
        for fidx in range( nfields ):
          col = [ lf[fidx] for lf in all_leaves ]
          nb  = col[0].nbits
          tid = s.builder.intern_table(
            [ s.builder.intern_signal( x ) for x in col ]
          )
          if nb <= 64:
            pre.append( (
              "as", tid, len( col ), ( "v", idx_vid ),
              non_blocking, nb, ( "c", 0 ),
            ) )
          else:
            pre.append( (
              "wza", tid, len( col ), ( "v", idx_vid ), non_blocking
            ) )
        return pre

    raise UnsupportedRTL( "unsupported dynamic array element type" )

  def _compile_slice_write( s, target, value_node ):
    ok_b, base = s._try_resolve_py( target.value )
    if not ok_b or not isinstance( base, RsBits ):
      raise UnsupportedRTL( "slice write on non-Bits" )
    slot = s.builder.intern_signal( base )

    ok_sl, lo, hi = s._try_resolve_slice( target.slice, base.nbits )
    if ok_sl:
      w = hi - lo
      if w > 64:
        raise UnsupportedRTL( "wide >64b slice store" )
      pre = []
      rhs = s._compile_expr( value_node, pre, expected_nbits=w )
      if not rhs.is_scalar():
        raise UnsupportedRTL( "non-scalar slice store" )
      pre.append( ( "slc", slot, lo, w, rhs.ir ) )
      return pre

    sl_node = target.slice
    if isinstance( sl_node, ast.Index ):
      sl_node = sl_node.value
    pre = []
    idx = s._compile_expr( sl_node, pre )
    rhs = s._compile_expr( value_node, pre, expected_nbits=1 )
    if not idx.is_scalar() or not rhs.is_scalar():
      raise UnsupportedRTL( "non-scalar dynamic bit store" )
    pre.append( ( "sld", slot, idx.ir, 1, rhs.ir ) )
    return pre

  def _emit_bits_store( s, slot, nbits, rhs, non_blocking ):
    if nbits <= 64:
      if not rhs.is_scalar():
        raise UnsupportedRTL( "storing wide/struct into <=64b signal" )
      return [ ( "ss", slot, non_blocking, nbits, rhs.ir ) ]

    if rhs.wide_slot is not None:
      return [ ( "wc", slot, rhs.wide_slot, non_blocking ) ]
    if rhs.wide_arr is not None:
      tid, length, idx_ir = rhs.wide_arr
      return [ ( "wcar", slot, tid, length, idx_ir, non_blocking ) ]
    if rhs.is_scalar() and rhs.ir == ( "c", 0 ):
      return [ ( "wz", slot, non_blocking ) ]
    raise UnsupportedRTL( f"unsupported wide {nbits}-bit store" )

  def _emit_struct_store_static( s, dst_leaves, rhs, non_blocking ):
    out = []
    if ( rhs.struct_leaves is not None
         and len( rhs.struct_leaves ) == len( dst_leaves ) ):
      for dst_b, src_lf in zip( dst_leaves, rhs.struct_leaves ):
        dslot = s.builder.intern_signal( dst_b )
        out.extend(
          s._emit_leaf_to_slot( dslot, dst_b.nbits, src_lf, non_blocking )
        )
      return out
    if rhs.is_scalar() and rhs.ir == ( "c", 0 ):
      for dst_b in dst_leaves:
        dslot = s.builder.intern_signal( dst_b )
        if dst_b.nbits <= 64:
          out.append( ( "ss", dslot, non_blocking, dst_b.nbits, ( "c", 0 ) ) )
        else:
          out.append( ( "wz", dslot, non_blocking ) )
      return out
    raise UnsupportedRTL( "BitStruct store mismatch" )

  def _emit_leaf_to_slot( s, dslot, nb, src_lf, non_blocking ):
    kind = src_lf[0]
    if kind == "sig":
      return [ ( "ss", dslot, non_blocking, nb, ( "s", src_lf[1] ) ) ]
    if kind == "wsig":
      return [ ( "wc", dslot, src_lf[1], non_blocking ) ]
    if kind == "arr":
      _, tid, length, idx_vid, _ = src_lf
      arr_ir = ( "a", tid, length, ( "v", idx_vid ) )
      return [ ( "ss", dslot, non_blocking, nb, arr_ir ) ]
    if kind == "warr":
      _, tid, length, idx_vid, _ = src_lf
      return [ ( "wcar", dslot, tid, length, ( "v", idx_vid ), non_blocking ) ]
    if kind == "expr":
      return [ ( "ss", dslot, non_blocking, nb, src_lf[1] ) ]
    if kind == "wzero":
      return [ ( "wz", dslot, non_blocking ) ]
    raise UnsupportedRTL( f"bad struct leaf kind {kind}" )

  def _emit_leaf_to_arr( s, tid, length, idx_ir, nb, src_lf, non_blocking ):
    kind = src_lf[0]
    if kind == "sig":
      return [ (
        "as", tid, length, idx_ir, non_blocking, nb, ( "s", src_lf[1] )
      ) ]
    if kind == "wsig":
      return [ ( "wcaw", tid, length, idx_ir, src_lf[1], non_blocking ) ]
    if kind == "arr":
      _, stid, slen, sidx_vid, _ = src_lf
      return [ ( "as", tid, length, idx_ir, non_blocking, nb,
                 ( "a", stid, slen, ( "v", sidx_vid ) ) ) ]
    if kind == "expr":
      return [ ( "as", tid, length, idx_ir, non_blocking, nb, src_lf[1] ) ]
    if kind == "wzero":
      return [ ( "wza", tid, length, idx_ir, non_blocking ) ]
    raise UnsupportedRTL( f"bad struct leaf kind for array {kind}" )

  #-----------------------------------------------------------------------
  # Expression Lowering
  #-----------------------------------------------------------------------

  def _compile_expr( s, node, pre, expected_nbits=None ):
    # 1. Integer / bool literal
    if isinstance( node, ast.Constant ):
      if isinstance( node.value, ( int, bool ) ):
        v = int( node.value )
        if v < 0:
          if expected_nbits is not None and expected_nbits <= 64:
            return _Expr( ( "c", v & _mask64( expected_nbits ) ), None )
          raise UnsupportedRTL( "negative constant without width" )
        if v >= ( 1 << 64 ):
          raise UnsupportedRTL( "constant >= 2^64" )
        return _Expr( ( "c", v ), None )
      raise UnsupportedRTL( f"unsupported constant {type( node.value )}" )

    # 2. Local variable
    if isinstance( node, ast.Name ) and node.id in s.locals:
      vid, nb = s.locals[node.id]
      return _Expr( ( "v", vid ), nb )

    # 3. Statically resolved Python object
    ok, py_obj = s._try_resolve_py( node )
    if ok:
      if isinstance( py_obj, RsBits ):
        is_live = (
          id( py_obj ) in s.builder._live_ids
          or isinstance( node, ( ast.Attribute, ast.Subscript ) )
        )
        if is_live:
          slot = s.builder.intern_signal( py_obj )
          if py_obj.nbits <= 64:
            return _Expr( ( "s", slot ), py_obj.nbits )
          return _Expr( nbits=py_obj.nbits, wide_slot=slot )
        # Immutable constant Bits from closure/global
        if py_obj.nbits <= 64:
          return _Expr( ( "c", py_obj.uint() ), py_obj.nbits )
        slot = s.builder.intern_signal( py_obj )
        return _Expr( nbits=py_obj.nbits, wide_slot=slot )

      if is_bitstruct_inst( py_obj ):
        leaves  = _flatten_leaves( py_obj )
        is_live = (
          isinstance( node, ( ast.Attribute, ast.Subscript ) )
          or any( id( lf ) in s.builder._live_ids for lf in leaves )
        )
        s_leaves = []
        for lf in leaves:
          if is_live:
            slot = s.builder.intern_signal( lf )
            tag  = "sig" if lf.nbits <= 64 else "wsig"
            s_leaves.append( ( tag, slot, lf.nbits ) )
          else:
            if lf.nbits <= 64:
              s_leaves.append( ( "expr", ( "c", lf.uint() ), lf.nbits ) )
            elif lf.uint() == 0:
              s_leaves.append( ( "wzero", lf.nbits ) )
            else:
              slot = s.builder.intern_signal( lf )
              s_leaves.append( ( "wsig", slot, lf.nbits ) )
        return _Expr( nbits=py_obj.nbits, struct_leaves=s_leaves )

      if isinstance( py_obj, ( int, bool ) ):
        v = int( py_obj )
        if v < 0:
          if expected_nbits is not None and expected_nbits <= 64:
            return _Expr( ( "c", v & _mask64( expected_nbits ) ), None )
          raise UnsupportedRTL( "negative int without width" )
        if v >= ( 1 << 64 ):
          raise UnsupportedRTL( "int >= 2^64" )
        return _Expr( ( "c", v ), None )

    # 4. Unary ops
    if isinstance( node, ast.UnaryOp ):
      op = node.op
      if isinstance( op, ast.UAdd ):
        return s._compile_expr( node.operand, pre, expected_nbits )
      sub = s._compile_expr( node.operand, pre, expected_nbits )
      if not sub.is_scalar():
        raise UnsupportedRTL( "unary op on non-scalar" )
      if isinstance( op, ast.Not ):
        return _Expr( ( "un", "lnot", sub.ir, 1 ), 1 )
      nb = sub.nbits if sub.nbits is not None else (
        expected_nbits if expected_nbits is not None else 64
      )
      if isinstance( op, ast.Invert ):
        return _Expr( ( "un", "not", sub.ir, nb ), nb )
      if isinstance( op, ast.USub ):
        return _Expr( ( "un", "neg", sub.ir, nb ), nb )
      raise UnsupportedRTL( f"unsupported unary op {type( op )}" )

    # 5. Binary ops
    if isinstance( node, ast.BinOp ):
      op_name = _BINOP_MAP.get( type( node.op ) )
      if op_name is None:
        raise UnsupportedRTL( f"unsupported binop {type( node.op )}" )
      lhs = s._compile_expr( node.left, pre, expected_nbits )
      rhs = s._compile_expr(
        node.right, pre,
        expected_nbits=( None if op_name in ( "shl", "shr" ) else lhs.nbits )
      )
      if not lhs.is_scalar() or not rhs.is_scalar():
        raise UnsupportedRTL( f"non-scalar binop {op_name}" )
      if op_name in ( "shl", "shr" ):
        nb = lhs.nbits if lhs.nbits is not None else (
          expected_nbits if expected_nbits is not None else 64
        )
      else:
        nb = lhs.nbits if lhs.nbits is not None else (
          rhs.nbits if rhs.nbits is not None else (
            expected_nbits if expected_nbits is not None else 64
          )
        )
      return _Expr( ( "bin", op_name, lhs.ir, rhs.ir, nb ), nb )

    # 6. Boolean ops (`and`, `or`)
    if isinstance( node, ast.BoolOp ):
      is_and = isinstance( node.op, ast.And )
      acc    = s._compile_expr( node.values[0], pre )
      if not acc.is_scalar():
        raise UnsupportedRTL( "non-scalar BoolOp" )
      for val_node in node.values[1:]:
        nxt = s._compile_expr( val_node, pre )
        if not nxt.is_scalar():
          raise UnsupportedRTL( "non-scalar BoolOp" )
        if is_and:
          acc = _Expr( ( "ite", acc.ir, nxt.ir, ( "c", 0 ) ), 1 )
        else:
          vid = s.builder.new_var_id()
          pre.append( ( "vs", vid, acc.ir ) )
          acc = _Expr( ( "ite", ( "v", vid ), ( "v", vid ), nxt.ir ), 1 )
      return _Expr( ( "un", "bool", acc.ir, 1 ), 1 )

    # 7. Comparisons (chained `a < b < c` and BitStruct `==` / `!=`)
    if isinstance( node, ast.Compare ):
      lhs = s._compile_expr( node.left, pre )
      acc = None
      for op, comp_node in zip( node.ops, node.comparators ):
        op_name = _CMPOP_MAP.get( type( op ) )
        if op_name is None:
          raise UnsupportedRTL( f"unsupported cmpop {type( op )}" )
        rhs = s._compile_expr( comp_node, pre, expected_nbits=lhs.nbits )
        if lhs.struct_leaves is not None and rhs.struct_leaves is not None:
          if op_name not in ( "eq", "ne" ):
            raise UnsupportedRTL( "ordered cmp on BitStruct" )
          if len( lhs.struct_leaves ) != len( rhs.struct_leaves ):
            raise UnsupportedRTL( "BitStruct cmp mismatch" )
          c_ir = None
          for ll, rl in zip( lhs.struct_leaves, rhs.struct_leaves ):
            if ( ll[0] not in ( "sig", "expr" )
                 or rl[0] not in ( "sig", "expr" ) ):
              raise UnsupportedRTL( "wide/arr leaf in BitStruct cmp" )
            li   = ( "s", ll[1] ) if ll[0] == "sig" else ll[1]
            ri   = ( "s", rl[1] ) if rl[0] == "sig" else rl[1]
            eq   = ( "bin", "eq", li, ri, 1 )
            c_ir = eq if c_ir is None else ( "bin", "and", c_ir, eq, 1 )
          if op_name == "ne":
            c_ir = ( "un", "lnot", c_ir, 1 )
        elif lhs.is_scalar() and rhs.is_scalar():
          c_ir = ( "bin", op_name, lhs.ir, rhs.ir, 1 )
        else:
          raise UnsupportedRTL( "non-scalar comparison" )
        acc = c_ir if acc is None else ( "bin", "and", acc, c_ir, 1 )
        lhs = rhs
      return _Expr( acc, 1 )

    # 8. Ternary `a if cond else b`
    if isinstance( node, ast.IfExp ):
      cond   = s._compile_expr( node.test, pre )
      t_pre  = []
      e_pre  = []
      then_e = s._compile_expr( node.body, t_pre, expected_nbits )
      else_e = s._compile_expr( node.orelse, e_pre, expected_nbits )
      if t_pre or e_pre:
        raise UnsupportedRTL( "side-effect inside IfExp" )
      if not ( cond.is_scalar() and then_e.is_scalar()
               and else_e.is_scalar() ):
        raise UnsupportedRTL( "non-scalar IfExp" )
      nb = then_e.nbits if then_e.nbits is not None else else_e.nbits
      return _Expr( ( "ite", cond.ir, then_e.ir, else_e.ir ), nb )

    # 9. Subscript: dynamic list index OR bit slice
    if isinstance( node, ast.Subscript ):
      return s._compile_subscript_expr( node, pre )

    # 10. Attribute on dynamic array element: `s.regs[s.raddr].field`
    if ( isinstance( node, ast.Attribute )
         and isinstance( node.value, ast.Subscript ) ):
      ok_b, base = s._try_resolve_py( node.value.value )
      if ok_b and isinstance( base, list ) and len( base ) > 0:
        if all( hasattr( elem, node.attr ) for elem in base ):
          proj = [ getattr( elem, node.attr ) for elem in base ]
          return s._compile_dyn_arr_read( proj, node.value.slice, pre )

    # 11. Builtin / helper calls
    if isinstance( node, ast.Call ):
      return s._compile_call( node, pre, expected_nbits )

    raise UnsupportedRTL( f"unsupported expr {type( node ).__name__}" )

  def _compile_subscript_expr( s, node, pre ):
    # Case A: dynamic array read `s.regs[s.raddr]`
    ok_b, base = s._try_resolve_py( node.value )
    if ok_b and isinstance( base, list ) and len( base ) > 0:
      return s._compile_dyn_arr_read( base, node.slice, pre )

    # Case B: bit slice / bit index on a live signal (narrow or wide!)
    if ok_b and isinstance( base, RsBits ):
      slot = s.builder.intern_signal( base )
      ok_sl, lo, hi = s._try_resolve_slice( node.slice, base.nbits )
      if ok_sl:
        w = hi - lo
        if w > 64:
          raise UnsupportedRTL( "wide >64b slice read" )
        return _Expr( ( "slc", slot, lo, w ), w )
      sl_node = node.slice
      if isinstance( sl_node, ast.Index ):
        sl_node = sl_node.value
      idx = s._compile_expr( sl_node, pre )
      if not idx.is_scalar():
        raise UnsupportedRTL( "non-scalar bit index" )
      return _Expr( ( "sld", slot, idx.ir, 1 ), 1 )

    # Case C: bit slice / index on a scalar expression or local variable
    sub = s._compile_expr( node.value, pre )
    if not sub.is_scalar() or sub.nbits is None:
      raise UnsupportedRTL( "slice on untyped/non-scalar expr" )
    ok_sl, lo, hi = s._try_resolve_slice( node.slice, sub.nbits )
    if ok_sl:
      w  = hi - lo
      sh = (
        sub.ir if lo == 0
        else ( "bin", "shr", sub.ir, ( "c", lo ), sub.nbits )
      )
      return _Expr( ( "bin", "and", sh, ( "c", _mask64( w ) ), w ), w )
    sl_node = node.slice
    if isinstance( sl_node, ast.Index ):
      sl_node = sl_node.value
    idx = s._compile_expr( sl_node, pre )
    if not idx.is_scalar():
      raise UnsupportedRTL( "non-scalar expr bit index" )
    sh = ( "bin", "shr", sub.ir, idx.ir, sub.nbits )
    return _Expr( ( "bin", "and", sh, ( "c", 1 ), 1 ), 1 )

  def _compile_dyn_arr_read( s, base_list, slice_node, pre ):
    if isinstance( slice_node, ast.Index ):
      slice_node = slice_node.value
    if isinstance( slice_node, ast.Slice ):
      raise UnsupportedRTL( "slice read on list" )
    idx_expr = s._compile_expr( slice_node, pre )
    if not idx_expr.is_scalar():
      raise UnsupportedRTL( "non-scalar array read index" )

    if all( isinstance( x, RsBits ) for x in base_list ):
      nb = base_list[0].nbits
      if not all( x.nbits == nb for x in base_list ):
        raise UnsupportedRTL( "heterogeneous Bits array read" )
      n_elems = len( base_list )
      if nb <= 64 and 1 <= n_elems <= 4:
        # Lower small constant-size mux reads (e.g., Mux(Bits32, 2..4)) to a
        # branchless `ite` select tree instead of an indirect dynamic table.
        # This avoids `has_dynamic_array` so all Mux blocks roll into SIMD loops.
        slots = [ ( "s", s.builder.intern_signal( x ) ) for x in base_list ]
        if n_elems == 1:
          return _Expr( slots[0], nb )
        idx_ir = idx_expr.ir
        if n_elems > 2 and idx_ir[0] not in ( "s", "v", "c" ):
          idx_vid = s.builder.new_var_id()
          pre.append( ( "vs", idx_vid, idx_ir ) )
          idx_ir = ( "v", idx_vid )
        if n_elems == 2:
          return _Expr( ( "ite", idx_ir, slots[1], slots[0] ), nb )
        if n_elems == 3:
          c0 = ( "bin", "eq", idx_ir, ( "c", 0 ), 1 )
          c1 = ( "bin", "eq", idx_ir, ( "c", 1 ), 1 )
          return _Expr(
            ( "ite", c0, slots[0], ( "ite", c1, slots[1], slots[2] ) ), nb
          )
        b0 = ( "bin", "and", idx_ir, ( "c", 1 ), 1 )
        b1 = ( "bin", "and", idx_ir, ( "c", 2 ), 2 )
        lo_pair = ( "ite", b0, slots[1], slots[0] )
        hi_pair = ( "ite", b0, slots[3], slots[2] )
        return _Expr( ( "ite", b1, hi_pair, lo_pair ), nb )
      # Constant-driven ROM array folding (e.g. 128-word instruction ROM shared across cores!)
      if ( nb <= 32 and s.builder.const_sig_vals
           and all( id( x ) in s.builder.const_sig_vals for x in base_list ) ):
        rom_vals = [ s.builder.const_sig_vals[ id( x ) ] for x in base_list ]
        tid = s.builder.intern_u32_table( rom_vals )
        return _Expr( ( "rom", tid, n_elems, idx_expr.ir ), nb )
      tid = s.builder.intern_table(
        [ s.builder.intern_signal( x ) for x in base_list ]
      )
      if nb <= 64:
        return _Expr( ( "a", tid, len( base_list ), idx_expr.ir ), nb )
      return _Expr( nbits=nb, wide_arr=( tid, len( base_list ), idx_expr.ir ) )

    if all( is_bitstruct_inst( x ) for x in base_list ):
      all_leaves = [ _flatten_leaves( x ) for x in base_list ]
      nfields    = len( all_leaves[0] )
      if not all( len( lf ) == nfields for lf in all_leaves ):
        raise UnsupportedRTL( "heterogeneous BitStruct array read" )
      n_elems = len( base_list )
      idx_vid = s.builder.new_var_id()
      pre.append( ( "vs", idx_vid, idx_expr.ir ) )
      idx_v = ( "v", idx_vid )
      s_leaves = []
      for fidx in range( nfields ):
        col = [ lf[fidx] for lf in all_leaves ]
        nb  = col[0].nbits
        if nb <= 64 and 1 <= n_elems <= 4:
          # Lower small constant-size BitStruct muxes (e.g., Mux(MemReqMsg, 2),
          # 2-entry Queue RegisterFile) to branchless `ite` trees per field so
          # they avoid `has_dynamic_array` and roll into SIMD loops!
          slots = [ ( "s", s.builder.intern_signal( x ) ) for x in col ]
          if n_elems == 1:
            ex = slots[0]
          elif n_elems == 2:
            ex = ( "ite", idx_v, slots[1], slots[0] )
          elif n_elems == 3:
            c0 = ( "bin", "eq", idx_v, ( "c", 0 ), 1 )
            c1 = ( "bin", "eq", idx_v, ( "c", 1 ), 1 )
            ex = ( "ite", c0, slots[0], ( "ite", c1, slots[1], slots[2] ) )
          else:
            b0 = ( "bin", "and", idx_v, ( "c", 1 ), 1 )
            b1 = ( "bin", "and", idx_v, ( "c", 2 ), 2 )
            ex = ( "ite", b1, ( "ite", b0, slots[3], slots[2] ),
                              ( "ite", b0, slots[1], slots[0] ) )
          s_leaves.append( ( "expr", ex, nb ) )
        else:
          tid = s.builder.intern_table(
            [ s.builder.intern_signal( x ) for x in col ]
          )
          tag = "arr" if nb <= 64 else "warr"
          s_leaves.append( ( tag, tid, len( col ), idx_vid, nb ) )
      return _Expr( nbits=base_list[0].nbits, struct_leaves=s_leaves )

    raise UnsupportedRTL( "unsupported dynamic array read element type" )

  def _compile_call( s, node, pre, expected_nbits ):
    if node.keywords:
      # Allow `BitsN(x, trunc_int=True)` only if simple
      if not ( len( node.keywords ) == 1
               and node.keywords[0].arg == "trunc_int" ):
        raise UnsupportedRTL( "call with kwargs" )

    # Method calls like `x.uint()`, `x.to_bits()`
    if isinstance( node.func, ast.Attribute ):
      mname = node.func.attr
      if mname == "uint" and len( node.args ) == 0:
        sub = s._compile_expr( node.func.value, pre )
        if not sub.is_scalar():
          raise UnsupportedRTL( "non-scalar .uint()" )
        return _Expr( sub.ir, None )
      if mname == "to_bits" and len( node.args ) == 0:
        sub = s._compile_expr( node.func.value, pre )
        if sub.is_scalar():
          return sub
        if sub.struct_leaves is not None and sub.nbits <= 64:
          return s._pack_struct_to_u64( sub )
        raise UnsupportedRTL( "unsupported .to_bits()" )

    ok_fn, fn = s._try_resolve_py( node.func )
    if not ok_fn:
      raise UnsupportedRTL( f"unresolved call {ast.dump( node.func )}" )

    # `BitsN(x)` / `mk_bits(N)(x)` constructor
    if isinstance( fn, type ) and issubclass( fn, Bits ):
      nb = fn.nbits
      if nb > 64:
        if len( node.args ) == 0:
          return _Expr( ( "c", 0 ), None )
        if len( node.args ) == 1:
          ok_a, av = s._try_resolve_py( node.args[0] )
          if ok_a and isinstance( av, int ) and av == 0:
            return _Expr( ( "c", 0 ), None )
        raise UnsupportedRTL( f"wide Bits{nb}() constructor" )
      if len( node.args ) == 0:
        return _Expr( ( "c", 0 ), nb )
      if len( node.args ) == 1:
        arg = s._compile_expr( node.args[0], pre, expected_nbits=nb )
        if not arg.is_scalar():
          raise UnsupportedRTL( "non-scalar BitsN() arg" )
        masked = ( "bin", "and", arg.ir, ( "c", _mask64( nb ) ), nb )
        return _Expr( masked, nb )
      raise UnsupportedRTL( "BitsN() arg count" )

    # `int(x)` / `bool(x)`
    if fn is int and len( node.args ) == 1:
      arg = s._compile_expr( node.args[0], pre )
      if not arg.is_scalar():
        raise UnsupportedRTL( "int() on non-scalar" )
      return _Expr( arg.ir, None )
    if fn is bool and len( node.args ) == 1:
      arg = s._compile_expr( node.args[0], pre )
      if not arg.is_scalar():
        raise UnsupportedRTL( "bool() on non-scalar" )
      return _Expr( ( "un", "bool", arg.ir, 1 ), 1 )

    # `zext(x, n)` / `trunc(x, n)` / `sext(x, n)`
    if fn in ( zext, trunc, sext ) and len( node.args ) == 2:
      ok_n, n_val = s._try_resolve_py( node.args[1] )
      if not ok_n:
        raise UnsupportedRTL( "dynamic width in zext/trunc/sext" )
      if isinstance( n_val, type ) and issubclass( n_val, Bits ):
        n = n_val.nbits
      elif isinstance( n_val, int ):
        n = n_val
      else:
        raise UnsupportedRTL( "invalid width in zext/trunc/sext" )
      if n > 64:
        raise UnsupportedRTL( f"wide {n}-bit zext/trunc/sext" )
      arg = s._compile_expr( node.args[0], pre )
      if not arg.is_scalar():
        raise UnsupportedRTL( "non-scalar zext/trunc/sext arg" )
      if fn is zext:
        return _Expr( arg.ir, n )
      if fn is trunc:
        return _Expr( ( "bin", "and", arg.ir, ( "c", _mask64( n ) ), n ), n )
      if arg.nbits is None:
        raise UnsupportedRTL( "sext requires known input bitwidth" )
      return _Expr( ( "sext", arg.ir, arg.nbits, n ), n )

    # `concat(a, b, ...)` (MSB-first)
    if fn is concat and len( node.args ) >= 1:
      parts = []
      total = 0
      for a in node.args:
        e = s._compile_expr( a, pre )
        if not e.is_scalar() or e.nbits is None:
          raise UnsupportedRTL( "concat requires sized <=64b args" )
        parts.append( e )
        total += e.nbits
      if total > 64:
        raise UnsupportedRTL( f"wide {total}-bit concat" )
      acc   = None
      shift = total
      for p in parts:
        shift -= p.nbits
        term = (
          p.ir if shift == 0
          else ( "bin", "shl", p.ir, ( "c", shift ), total )
        )
        acc = term if acc is None else ( "bin", "or", acc, term, total )
      return _Expr( acc, total )

    # `reduce_and`, `reduce_or`, `reduce_xor`
    if fn in ( reduce_and, reduce_or, reduce_xor ) and len( node.args ) == 1:
      arg = s._compile_expr( node.args[0], pre )
      if not arg.is_scalar() or arg.nbits is None:
        raise UnsupportedRTL( "reduce_* requires sized <=64b arg" )
      op_s = (
        "red_and" if fn is reduce_and
        else ( "red_or" if fn is reduce_or else "red_xor" )
      )
      return _Expr( ( "un", op_s, arg.ir, arg.nbits ), 1 )

    # BitStruct constructor call `MyPkt(f1, f2, ...)`
    if isinstance( fn, type ) and is_bitstruct_class( fn ):
      fields = list( fn.__bitstruct_fields__.items() )
      if len( node.args ) == 0:
        inst     = fn()
        s_leaves = []
        for lf in _flatten_leaves( inst ):
          if lf.nbits <= 64:
            s_leaves.append( ( "expr", ( "c", lf.uint() ), lf.nbits ) )
          else:
            s_leaves.append( ( "wzero", lf.nbits ) )
        return _Expr( nbits=fn.nbits, struct_leaves=s_leaves )
      if len( node.args ) == len( fields ):
        s_leaves = []
        for a, ( _fname, ftype ) in zip( node.args, fields ):
          if isinstance( ftype, type ) and issubclass( ftype, Bits ):
            e = s._compile_expr( a, pre, expected_nbits=ftype.nbits )
            if ftype.nbits <= 64 and e.is_scalar():
              nb     = ftype.nbits
              masked = ( "bin", "and", e.ir, ( "c", _mask64( nb ) ), nb )
              s_leaves.append( ( "expr", masked, nb ) )
            elif ftype.nbits > 64 and e.wide_slot is not None:
              s_leaves.append( ( "wsig", e.wide_slot, ftype.nbits ) )
            else:
              raise UnsupportedRTL( "unsupported BitStruct ctor field" )
          elif is_bitstruct_class( ftype ):
            e = s._compile_expr( a, pre, expected_nbits=ftype.nbits )
            if e.struct_leaves is None:
              raise UnsupportedRTL( "nested BitStruct ctor mismatch" )
            s_leaves.extend( e.struct_leaves )
          else:
            raise UnsupportedRTL( "list field in BitStruct ctor" )
        return _Expr( nbits=fn.nbits, struct_leaves=s_leaves )

    raise UnsupportedRTL( f"unsupported call {fn!r}" )

  def _pack_struct_to_u64( s, expr ):
    total = expr.nbits
    acc   = None
    shift = total
    for lf in expr.struct_leaves:
      kind = lf[0]
      if kind == "sig":
        ir, nb = ( "s", lf[1] ), lf[2]
      elif kind == "arr":
        _, tid, length, idx_vid, nb = lf
        ir = ( "a", tid, length, ( "v", idx_vid ) )
      elif kind == "expr":
        ir, nb = lf[1], lf[2]
      else:
        raise UnsupportedRTL( "wide leaf in <=64b struct pack" )
      shift -= nb
      term = ir if shift == 0 else ( "bin", "shl", ir, ( "c", shift ), total )
      acc  = term if acc is None else ( "bin", "or", acc, term, total )
    return _Expr( acc, total )
