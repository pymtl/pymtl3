"""
==========================================================================
RustArenaOpt.py
==========================================================================
Large-scale RTL simulation compiler optimizations for PyMTL3 `sim_rust`
(Cranelift JIT backend):

  1. Split-Width Flat SoA Arena Layout (`RustArenaLayout`)
     - Co-allocates <=32-bit FFs in 64B-aligned `F32I`/`F32O` (4B/signal),
       <=32-bit comb wires in `C32`, 33..64-bit FFs in `F64I`/`F64O`,
       and 33..64-bit comb wires in `C64`.
     - Automatic 64B cache-line alignment of rolled FF output streams +
       k-prefix seed co-allocation (`k in {1,2,4,8,16,32,64}`) eliminates
       split-line SIMD store stalls and turns 1D/2D inter-stage wiring
       into pure unit-stride `Affine1` vector loads.
  2. Structural IR Parameterization & Branchless If-Conversion
     - Canonicalizes compiled `RustCodegen` IR blocks into parameterized
       32-bit templates (`RustBlockTemplate`), converting pure mux `if`
       branches into branchless `("rsel", ...)` (`csel` / NEON `bsl.16b`).
  3. Template-Guided Loop Rolling (`RolledBatch`)
     - Rolls homogeneous runs (M >= 4) of structurally identical blocks
       into ONE Cranelift `("rolled", ...)` loop (compiled to 2x-interleaved
       128-bit `types::I32X4` SIMD by `rust/jit_arena.rs`).
  4. Producer-Consumer Comb->FF Loop Fusion & Reset Predicate Hoisting
     - Fuses single-consumer rolled comb batches into paired rolled FF
       batches, keeping intermediate wires in SIMD registers and hoisting
       broadcast `if (reset)` predicates outside the vector loop.
  5. Dead Observer-Comb Elision & Sound Ping-Pong Safety Analysis
     - Backward dependency fixpoint (SCC-aware) identifies observer-only
       comb blocks to skip during inner cycles 0..N-2 of `sim_tick_n(N)`.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import re
from collections import defaultdict

# Region enum IDs matching `rust/jit_arena.rs::ArenaRegion`
REGION_FF32   = 0
REGION_COMB32 = 1
REGION_FF64   = 2
REGION_COMB64 = 3
REGION_WIDE   = 4

_NAT_RE       = re.compile( r"(\d+)" )
_IDX_STRIP_RE = re.compile( r"\[\d+\]" )


def _natural_key( text ):
  parts = _NAT_RE.split( text )
  return tuple( int( p ) if p.isdigit() else p for p in parts )


#-------------------------------------------------------------------------
# Generalized Recursive SSA Branchless If-Conversion (Comb & FF!)
#-------------------------------------------------------------------------

def _try_if_convert_stmts( stmts, is_ff ):
  """Convert arbitrarily nested pure scalar `if/elif/else` trees (including
  single-branch `if cond: x = v` and conditional `@update_ff` enables like
  `RegEnRst`/`RegEn`) into branchless SSA `("sel", cond, tv, ev)` chains.

  For `@update_ff` blocks with a top-level `if (reset): reset_body else: run_body`,
  the outer `if` is preserved for Loop-Invariant Reset Hoisting while both
  branches are flattened and padded to write the exact same FF set (enabling
  both 4-wide SIMD and sound zero-copy ping-pong!)."""
  if not stmts:
    return stmts

  # Find highest existing var_id so synthetic SSA temps never collide
  max_vid = [ -1 ]
  def _scan_vid_e( e ):
    if not isinstance( e, tuple ) or not e:
      return
    if e[0] == "v":
      if e[1] > max_vid[0]:
        max_vid[0] = e[1]
    else:
      for ch in e[1:]:
        if isinstance( ch, tuple ):
          _scan_vid_e( ch )

  def _scan_vid_s( slist ):
    for st in slist:
      t = st[0]
      if t == "vs":
        if st[1] > max_vid[0]:
          max_vid[0] = st[1]
        _scan_vid_e( st[2] )
      elif t == "ss":
        _scan_vid_e( st[4] )
      elif t == "if":
        _scan_vid_e( st[1] )
        _scan_vid_s( st[2] )
        _scan_vid_s( st[3] )
      elif t in ( "slc", "sld", "as" ):
        for ch in st[1:]:
          if isinstance( ch, tuple ):
            _scan_vid_e( ch )

  _scan_vid_s( stmts )

  def _new_vid():
    max_vid[0] += 1
    return max_vid[0]

  def _is_speculative_safe( e ):
    tag = e[0]
    if tag in ( "c", "v", "s", "slc" ):
      return True
    if tag in ( "a", "sld" ):
      return False
    if tag == "un":
      return _is_speculative_safe( e[2] )
    if tag == "bin":
      if e[1] in ( "div", "mod" ):
        return False
      return _is_speculative_safe( e[2] ) and _is_speculative_safe( e[3] )
    if tag == "sext":
      return _is_speculative_safe( e[1] )
    if tag in ( "ite", "sel" ):
      return ( _is_speculative_safe( e[1] )
               and _is_speculative_safe( e[2] )
               and _is_speculative_safe( e[3] ) )
    return False

  def _subst_expr( e, env, subst_sigs ):
    tag = e[0]
    if tag == "c":
      return e
    if tag == "v":
      key = ( "v", e[1] )
      return env[key][1] if key in env else e
    if tag == "s":
      if subst_sigs:
        key = ( "s", e[1] )
        if key in env:
          return env[key][1]
      return e
    if tag == "slc":
      # Slice of a signal written earlier in the same comb block: shift+mask SSA val
      if subst_sigs and ( "s", e[1] ) in env:
        base_e = env[( "s", e[1] )][1]
        lo, w = e[2], e[3]
        sh = base_e if lo == 0 else ( "bin", "shr", base_e, ( "c", lo ), 32 )
        return ( "bin", "and", sh, ( "c", ( 1 << w ) - 1 ), w )
      return e
    if tag == "un":
      return ( "un", e[1], _subst_expr( e[2], env, subst_sigs ), e[3] )
    if tag == "bin":
      return (
        "bin", e[1],
        _subst_expr( e[2], env, subst_sigs ),
        _subst_expr( e[3], env, subst_sigs ),
        e[4],
      )
    if tag == "sext":
      return ( "sext", _subst_expr( e[1], env, subst_sigs ), e[2], e[3] )
    if tag in ( "ite", "sel" ):
      return (
        "sel",
        _subst_expr( e[1], env, subst_sigs ),
        _subst_expr( e[2], env, subst_sigs ),
        _subst_expr( e[3], env, subst_sigs ),
      )
    return e

  def _flatten_region( slist, ff_mode ):
    """Try to flatten `slist` into pure branchless SSA `(defs, sig_map, sig_order)`.
    Returns None if any statement is non-scalar, wide, dynamic, or unsafe."""
    defs = []
    env  = {}       # key -> (meta, expr)
    sig_order = []  # deterministic order of written signal slots
    sig_meta  = {}  # slot -> nbits

    def _run( st_list, cur_env ):
      for st in st_list:
        tag = st[0]
        if tag == "vs":
          vid, raw_e = st[1], st[2]
          if not _is_speculative_safe( raw_e ):
            return False
          ex = _subst_expr( raw_e, cur_env, subst_sigs=not ff_mode )
          nv = _new_vid()
          defs.append( ( "vs", nv, ex ) )
          cur_env[( "v", vid )] = ( ( "vs", vid ), ( "v", nv ) )
        elif tag == "ss":
          slot, non_blocking, nb, raw_e = st[1], st[2], st[3], st[4]
          if bool( non_blocking ) != bool( ff_mode ) or nb > 64:
            return False
          if not _is_speculative_safe( raw_e ):
            return False
          ex = _subst_expr( raw_e, cur_env, subst_sigs=not ff_mode )
          # Mask to `nb` bits when writing a comb signal that may be read back
          if not ff_mode and nb < 64 and ex[0] != "c":
            ex = ( "bin", "and", ex, ( "c", ( 1 << nb ) - 1 ), nb )
          if ex[0] not in ( "c", "v", "s" ):
            nv = _new_vid()
            defs.append( ( "vs", nv, ex ) )
            ex = ( "v", nv )
          key = ( "s", slot )
          if slot not in sig_meta:
            sig_meta[slot] = nb
            sig_order.append( slot )
          cur_env[key] = ( ( "ss", slot, ff_mode, nb ), ex )
        elif tag == "if":
          raw_c, tb, eb = st[1], st[2], st[3]
          if not _is_speculative_safe( raw_c ):
            return False
          c_ex = _subst_expr( raw_c, cur_env, subst_sigs=not ff_mode )
          cvid = _new_vid()
          defs.append( ( "vs", cvid, c_ex ) )
          c_ref = ( "v", cvid )

          t_env = dict( cur_env )
          if not _run( tb, t_env ):
            return False
          e_env = dict( cur_env )
          if eb and not _run( eb, e_env ):
            return False

          all_keys = list( dict.fromkeys( list( t_env.keys() ) + list( e_env.keys() ) ) )
          for k in all_keys:
            tv = t_env.get( k )
            ev = e_env.get( k )
            if tv == ev:
              continue
            if k[0] == "s":
              slot = k[1]
              nb = sig_meta[slot]
              t_ex = tv[1] if tv is not None else ( "s", slot )
              e_ex = ev[1] if ev is not None else ( "s", slot )
              if t_ex == e_ex:
                cur_env[k] = ( ( "ss", slot, ff_mode, nb ), t_ex )
              else:
                mv = _new_vid()
                defs.append( ( "vs", mv, ( "sel", c_ref, t_ex, e_ex ) ) )
                cur_env[k] = ( ( "ss", slot, ff_mode, nb ), ( "v", mv ) )
            else:
              t_ex = tv[1] if tv is not None else ( "c", 0 )
              e_ex = ev[1] if ev is not None else ( "c", 0 )
              mv = _new_vid()
              defs.append( ( "vs", mv, ( "sel", c_ref, t_ex, e_ex ) ) )
              cur_env[k] = ( ( "vs", k[1] ), ( "v", mv ) )
        else:
          return False
      return True

    if not _run( slist, env ):
      return None
    return defs, env, sig_order, sig_meta

  def _has_if( slist ):
    return any( st[0] == "if" for st in slist )

  # For `@update_ff` with a single top-level `if (reset): ... else: ...`,
  # keep the outer `if` for Loop-Invariant Reset Hoisting, flatten both inner
  # branches into pure branchless selects, and pad untouched FFs in either
  # branch with identity `F32O[q] = F32I[q]` so all FFs are unconditionally
  # written (enabling sound zero-copy ping-pong!).
  if is_ff and len( stmts ) == 1 and stmts[0][0] == "if" and stmts[0][3]:
    _, cond_e, tb, eb = stmts[0]
    if _is_speculative_safe( cond_e ):
      ft = _flatten_region( tb, ff_mode=True ) if tb else ( [], {}, [], {} )
      fe = _flatten_region( eb, ff_mode=True ) if eb else ( [], {}, [], {} )
      if ft is not None and fe is not None:
        t_defs, t_env, t_ord, t_meta = ft
        e_defs, e_env, e_ord, e_meta = fe
        all_slots = list( dict.fromkeys( t_ord + e_ord ) )
        all_meta  = { **t_meta, **e_meta }
        # Only rewrite if inner branches actually had `if`s or mismatched FF sets
        if _has_if( tb ) or _has_if( eb ) or set( t_ord ) != set( e_ord ):
          new_tb = list( t_defs )
          for sl in all_slots:
            ex = t_env[( "s", sl )][1] if ( "s", sl ) in t_env else ( "s", sl )
            new_tb.append( ( "ss", sl, True, all_meta[sl], ex ) )
          new_eb = list( e_defs )
          for sl in all_slots:
            ex = e_env[( "s", sl )][1] if ( "s", sl ) in e_env else ( "s", sl )
            new_eb.append( ( "ss", sl, True, all_meta[sl], ex ) )
          return [ ( "if", cond_e, new_tb, new_eb ) ]
    return stmts

  # Flat combinational or non-reset `@update_ff` block (e.g. RegEn, comb_D, ALU, ImmGen)
  if _has_if( stmts ) or any(
      st[0] in ( "vs", "ss" ) and "ite" in str( st ) for st in stmts
  ):
    res = _flatten_region( stmts, ff_mode=is_ff )
    if res is not None:
      defs, env, sig_order, sig_meta = res
      out = list( defs )
      for sl in sig_order:
        out.append( ( "ss", sl, is_ff, sig_meta[sl], env[( "s", sl )][1] ) )
      return out

  return stmts


def _collect_ir_rw( stmts, signal_list, tables=None ):
  """Analyze standard `RustCodegen` IR statements to collect:
  (read_ids, write_ids, uncond_ff_write_ids, has_dyn_arr, has_wide)."""
  read_ids = set()
  write_ids = set()
  has_dyn_arr = False
  has_wide = False

  def _add_table_ids( tid, dst_set ):
    if tables is not None and 0 <= tid < len( tables ):
      for sl in tables[tid]:
        if 0 <= sl < len( signal_list ):
          dst_set.add( id( signal_list[sl] ) )

  def _walk_e( e ):
    nonlocal has_dyn_arr, has_wide
    tag = e[0]
    if tag == "s":
      obj = signal_list[ e[1] ]
      read_ids.add( id( obj ) )
      if obj.nbits > 64:
        has_wide = True
    elif tag == "slc":
      obj = signal_list[ e[1] ]
      read_ids.add( id( obj ) )
      if obj.nbits > 64:
        has_wide = True
    elif tag == "sld":
      obj = signal_list[ e[1] ]
      read_ids.add( id( obj ) )
      if obj.nbits > 64:
        has_wide = True
      _walk_e( e[2] )
    elif tag == "a":
      has_dyn_arr = True
      _add_table_ids( e[1], read_ids )
      _walk_e( e[3] )
    elif tag == "rom":
      _walk_e( e[3] )
    elif tag == "c32r":
      _walk_e( e[3] )
    elif tag == "un":
      _walk_e( e[2] )
    elif tag == "bin":
      _walk_e( e[2] )
      _walk_e( e[3] )
    elif tag == "sext":
      _walk_e( e[1] )
    elif tag in ( "ite", "sel" ):
      _walk_e( e[1] )
      _walk_e( e[2] )
      _walk_e( e[3] )

  def _walk_s( slist ):
    nonlocal has_dyn_arr, has_wide
    uncond = set()
    for st in slist:
      tag = st[0]
      if tag == "vs":
        _walk_e( st[2] )
      elif tag == "ss":
        obj = signal_list[ st[1] ]
        write_ids.add( id( obj ) )
        if st[2]:
          uncond.add( id( obj ) )
        if obj.nbits > 64:
          has_wide = True
        _walk_e( st[4] )
      elif tag == "as":
        has_dyn_arr = True
        _add_table_ids( st[1], write_ids )
        _walk_e( st[3] )
        _walk_e( st[6] )
      elif tag == "c32w":
        _walk_e( st[4] )
        _walk_e( st[5] )
      elif tag == "slc":
        obj = signal_list[ st[1] ]
        write_ids.add( id( obj ) )
        if obj.nbits > 64:
          has_wide = True
        _walk_e( st[4] )
      elif tag == "sld":
        obj = signal_list[ st[1] ]
        write_ids.add( id( obj ) )
        if obj.nbits > 64:
          has_wide = True
        _walk_e( st[2] )
        _walk_e( st[4] )
      elif tag in ( "wc", "wz" ):
        has_wide = True
        dobj = signal_list[ st[1] ]
        write_ids.add( id( dobj ) )
        if tag == "wc":
          read_ids.add( id( signal_list[ st[2] ] ) )
          if st[3]:
            uncond.add( id( dobj ) )
        else:
          if st[2]:
            uncond.add( id( dobj ) )
      elif tag in ( "wcar", "wcaw", "wza" ):
        has_dyn_arr = True
        has_wide = True
        if tag == "wcar":
          _add_table_ids( st[2], read_ids )
          if 0 <= st[1] < len( signal_list ):
            write_ids.add( id( signal_list[st[1]] ) )
        elif tag == "wcaw":
          _add_table_ids( st[1], write_ids )
          if 0 <= st[2] < len( signal_list ):
            read_ids.add( id( signal_list[st[2]] ) )
        else:
          _add_table_ids( st[1], write_ids )
      elif tag == "ncs":
        dobj = signal_list[ st[1] ]
        sobj = signal_list[ st[3] ]
        write_ids.add( id( dobj ) )
        read_ids.add( id( sobj ) )
        if dobj.nbits > 64 or sobj.nbits > 64:
          has_wide = True
      elif tag == "ncw":
        dobj = signal_list[ st[1] ]
        write_ids.add( id( dobj ) )
        if dobj.nbits > 64:
          has_wide = True
      elif tag == "if":
        _walk_e( st[1] )
        tu = _walk_s( st[2] )
        eu = _walk_s( st[3] ) if st[3] else set()
        if st[3]:
          uncond.update( tu & eu )
      elif tag == "scc":
        for ws in st[1]:
          read_ids.add( id( signal_list[ws] ) )
        _walk_s( st[2] )
    return uncond

  uncond_ff = _walk_s( stmts )
  return read_ids, write_ids, uncond_ff, has_dyn_arr, has_wide


#-------------------------------------------------------------------------
# Structural Parameterization for Rolled Loops (`RustBlockIR`)
#-------------------------------------------------------------------------

class RustBlockIR:
  """Analyzed + optionally rollable representation of one compiled block."""
  __slots__ = (
    "blk", "is_ff", "raw_stmts", "stmts", "read_ids", "write_ids", "uncond_ff_write_ids",
    "has_dynamic_array", "has_wide", "rollable", "template_sig",
    "rolled_stmts", "sig_params", "const_params", "top_if_info",
    "is_pure_comb_assigns", "pure_comb_writes",
  )

  def __init__( s, blk, is_ff, stmts, signal_list, flip_ids, tables=None, split_tag=None ):
    s.blk       = blk
    s.is_ff     = is_ff
    s.raw_stmts = stmts if split_tag is None else None
    s.stmts     = _try_if_convert_stmts( stmts, is_ff )

    (
      s.read_ids, s.write_ids, s.uncond_ff_write_ids,
      s.has_dynamic_array, s.has_wide
    ) = _collect_ir_rw( s.stmts, signal_list, tables=tables )

    s.rollable             = False
    s.template_sig         = None
    s.rolled_stmts         = None
    s.sig_params           = []  # list of (bits_obj, nbits, is_ff_slot)
    s.const_params         = []  # list of int (u32)
    s.top_if_info          = None
    s.is_pure_comb_assigns = False
    s.pure_comb_writes     = []  # list of pidx written by comb block

    if not s.has_dynamic_array and not s.has_wide:
      s._try_parameterize( signal_list, flip_ids, split_tag=split_tag )

  def _try_parameterize( s, signal_list, flip_ids, split_tag=None ):
    sig_params   = []
    sig_map      = {}
    const_params = []
    var_map      = {}
    next_var     = [ 0 ]

    def _get_var( orig_vid ):
      nv = var_map.get( orig_vid )
      if nv is None:
        nv = next_var[0]
        next_var[0] += 1
        var_map[orig_vid] = nv
      return nv

    def _intern_sig( slot ):
      obj = signal_list[slot]
      if obj.nbits > 32:
        raise ValueError( ">32b" )
      oid = id( obj )
      pidx = sig_map.get( oid )
      if pidx is None:
        pidx = len( sig_params )
        sig_params.append( ( obj, obj.nbits, oid in flip_ids ) )
        sig_map[oid] = pidx
      return pidx

    def _intern_const( val ):
      if val < 0 or val > 0xffffffff:
        raise ValueError( ">32b const" )
      cidx = len( const_params )
      const_params.append( int( val ) )
      return cidx

    def _pe( e ):
      tag = e[0]
      if tag == "c":
        val = e[1]
        # Keep tiny common constants (0, 1) inline only if trivial, OR
        # parameterize all constants? Keep 0 and 1 inline when used in
        # masks/resets, parameterize >= 2 (or ALL non-shift constants) so
        # `pipeline_512` `k_i` and `add 1` both match cleanly!
        if val <= 1:
          return ( "rc", int( val ) )
        cidx = _intern_const( val )
        return ( "rp_c", cidx )
      if tag == "v":
        return ( "rv", _get_var( e[1] ) )
      if tag == "s":
        return ( "rp", _intern_sig( e[1] ) )
      if tag == "slc":
        pidx = _intern_sig( e[1] )
        return ( "rsl", ( "rp", pidx ), e[2], e[3] )
      if tag == "un":
        if e[3] > 32:
          raise ValueError( ">32b" )
        return ( "ru", e[1], _pe( e[2] ), e[3] )
      if tag == "bin":
        op, lhs, rhs, nb = e[1], e[2], e[3], e[4]
        if nb > 32:
          raise ValueError( ">32b" )
        # Keep constant shift amounts inline as `("rc", sh)` for SIMD!
        if op in ( "shl", "shr" ) and rhs[0] == "c":
          return ( "rb", op, _pe( lhs ), ( "rc", int( rhs[1] ) ), nb )
        return ( "rb", op, _pe( lhs ), _pe( rhs ), nb )
      if tag in ( "sel", "ite" ):
        return ( "rsel", _pe( e[1] ), _pe( e[2] ), _pe( e[3] ) )
      if tag == "sext":
        src_e, from_nb, to_nb = e[1], e[2], e[3]
        if to_nb > 32 or from_nb <= 0:
          raise ValueError( ">32b sext" )
        psrc = _pe( src_e )
        if from_nb >= to_nb:
          if to_nb == 32:
            return psrc
          return ( "rb", "and", psrc, _pe( ( "c", ( 1 << to_nb ) - 1 ) ), to_nb )
        sbit_c = _pe( ( "c", 1 << ( from_nb - 1 ) ) )
        return ( "rb", "sub", ( "rb", "xor", psrc, sbit_c, to_nb ), sbit_c, to_nb )
      raise ValueError( f"unsupported expr {tag}" )

    def _ps( slist ):
      out = []
      for st in slist:
        tag = st[0]
        if tag == "vs":
          ex = _pe( st[2] )
          out.append( ( "rvs", _get_var( st[1] ), ex ) )
        elif tag == "ss":
          slot, nb, width, ex = st[1], st[2], st[3], st[4]
          if width > 32:
            raise ValueError( ">32b" )
          pidx = _intern_sig( slot )
          out.append( ( "rps", pidx, nb, width, _pe( ex ) ) )
        elif tag == "if":
          c = _pe( st[1] )
          tb = _ps( st[2] )
          eb = _ps( st[3] )
          out.append( ( "rif", c, tb, eb ) )
        else:
          raise ValueError( f"unsupported stmt {tag}" )
      return out

    try:
      rstmts = _ps( s.stmts )
    except ValueError:
      return

    # Recursively convert lists to tuples for a hashable structural key
    def _freeze( x ):
      if isinstance( x, list ):
        return tuple( _freeze( i ) for i in x )
      if isinstance( x, tuple ):
        return tuple( _freeze( i ) for i in x )
      return x

    bname = getattr( s.blk, "__name__", "" )
    if bname.startswith( "_lambda__" ):
      code_id = ( "_lambda__", re.sub( r"_\d+(?=_)", "_*", bname ) )
    else:
      code_obj = getattr( s.blk, "__code__", None )
      code_id = (
        ( code_obj.co_filename, code_obj.co_firstlineno, bname )
        if code_obj is not None else bname
      )

    if split_tag is not None:
      code_id = ( code_id, split_tag )

    s.rollable     = True
    s.rolled_stmts = rstmts
    s.sig_params   = sig_params
    s.const_params = const_params
    s.template_sig = (
      code_id,
      s.is_ff,
      _freeze( rstmts ),
      tuple( ( nb, is_f ) for ( _, nb, is_f ) in sig_params ),
      len( const_params ),
    )

    # Check if top-level is a single `if (cond): then else: else` (for reset hoisting!)
    if len( rstmts ) == 1 and rstmts[0][0] == "rif":
      _, cond_e, tb, eb = rstmts[0]
      cond_pidxs = set()
      def _find_p( e ):
        if e[0] == "rp":
          cond_pidxs.add( e[1] )
        elif e[0] == "rsl":
          _find_p( e[1] )
        elif e[0] == "ru":
          _find_p( e[2] )
        elif e[0] == "rb":
          _find_p( e[2] )
          _find_p( e[3] )
        elif e[0] == "rsel":
          _find_p( e[1] )
          _find_p( e[2] )
          _find_p( e[3] )
      _find_p( cond_e )
      s.top_if_info = ( cond_e, cond_pidxs, tb, eb )

    # Check if pure straight-line comb block (candidate for Comb->FF fusion!)
    if not s.is_ff and all( st[0] in ( "rvs", "rps" ) for st in rstmts ):
      w_pidxs = [ st[1] for st in rstmts if st[0] == "rps" and not st[2] ]
      if w_pidxs and len( w_pidxs ) == len( set( w_pidxs ) ):
        s.is_pure_comb_assigns = True
        s.pure_comb_writes     = w_pidxs


#-------------------------------------------------------------------------
# RolledBatch & Batch Discovery
#-------------------------------------------------------------------------

class RolledBatch:
  __slots__ = (
    "blocks", "is_ff", "read_ids", "write_ids", "uncond_ff_write_ids",
    "batch_id",
  )

  def __init__( s, blocks, is_ff, batch_id ):
    s.blocks              = blocks
    s.is_ff               = is_ff
    s.batch_id            = batch_id
    s.read_ids            = set()
    s.write_ids           = set()
    s.uncond_ff_write_ids = set()
    for b in blocks:
      s.read_ids.update( b.read_ids )
      s.write_ids.update( b.write_ids )
      s.uncond_ff_write_ids.update( b.uncond_ff_write_ids )


def _split_straight_line_rust_block( bir, signal_list, flip_ids ):
  """Split a pure straight-line combinational `RustBlockIR` (only `vs` + `ss`)
  writing >= 2 distinct signals into per-output atomic `RustBlockIR` slices
  for leaf-signal/statement-level SCC de-cycling."""
  if bir.is_ff or bir.has_dynamic_array or bir.has_wide:
    return [ bir ]
  if not all( st[0] in ( "vs", "ss" ) for st in bir.stmts ):
    return [ bir ]
  ss_stmts = [ st for st in bir.stmts if st[0] == "ss" and not st[2] ]
  if len( ss_stmts ) < 2:
    return [ bir ]
  # Require distinct written slots & no intra-block read of a written slot
  w_slots = [ st[1] for st in ss_stmts ]
  if len( w_slots ) != len( set( w_slots ) ):
    return [ bir ]
  w_set = set( w_slots )
  vs_map = {}
  vs_order = []
  for st in bir.stmts:
    if st[0] == "vs":
      if st[1] in vs_map:
        return [ bir ]
      vs_map[st[1]] = st
      vs_order.append( st[1] )

  def _expr_refs( e ):
    vids, slots = set(), set()
    stack = [ e ]
    while stack:
      nd = stack.pop()
      if not isinstance( nd, tuple ) or not nd:
        continue
      if nd[0] == "v":
        vids.add( nd[1] )
      elif nd[0] in ( "s", "slc" ):
        slots.add( nd[1] )
      else:
        for ch in nd[1:]:
          if isinstance( ch, tuple ):
            stack.append( ch )
    return vids, slots

  # Ensure no expression reads a slot written in the same block (already SSA-substituted)
  for st in bir.stmts:
    ex = st[2] if st[0] == "vs" else st[4]
    _, sls = _expr_refs( ex )
    if not sls.isdisjoint( w_set ):
      return [ bir ]

  pieces = []
  for sidx, sst in enumerate( ss_stmts ):
    needed_v, _ = _expr_refs( sst[4] )
    work = list( needed_v )
    while work:
      vid = work.pop()
      vst = vs_map.get( vid )
      if vst is not None:
        nv, _ = _expr_refs( vst[2] )
        for x in nv:
          if x not in needed_v:
            needed_v.add( x )
            work.append( x )
    sub_stmts = [ vs_map[v] for v in vs_order if v in needed_v ]
    sub_stmts.append( sst )
    pieces.append(
      RustBlockIR( bir.blk, False, sub_stmts, signal_list, flip_ids, split_tag=sidx )
    )
  return pieces


def decycle_and_group_sccs( up_p1, signal_list, flip_ids, top=None ):
  """Dissolve false module/BitStruct-level `native_scc` tokens that are
  acyclic at the leaf-signal/statement level, then template-group consecutive
  dissolved SCCs via Kahn's algorithm so replicated cores' blocks roll into
  SIMD loops. Also coalesces consecutive `net` tokens."""
  def _tok_rw( tok ):
    if tok[0] == "block_ir":
      return tok[1].read_ids, tok[1].write_ids
    # net
    r = { id( e[0] ) for e in tok[1] if e[0] is not None }
    w = { id( e[2] ) for e in tok[1] }
    return r, w

  def _try_decycle_one( sub_p1 ):
    tasks = []
    for st in sub_p1:
      if st[0] == "block_ir":
        for piece in _split_straight_line_rust_block( st[1], signal_list, flip_ids ):
          tasks.append( ( "block_ir", piece ) )
      elif st[0] == "net":
        for entry in st[1]:
          tasks.append( ( "net", [ entry ] ) )
      else:
        return None
    n = len( tasks )
    rws = [ _tok_rw( t ) for t in tasks ]
    adj = [ set() for _ in range( n ) ]
    indeg = [ 0 ] * n
    for i in range( n ):
      ri, wi = rws[i]
      for j in range( n ):
        if i == j:
          continue
        rj, wj = rws[j]
        # True RAW dependency i -> j
        if not wi.isdisjoint( rj ):
          if j not in adj[i]:
            adj[i].add( j )
            indeg[j] += 1
        # Preserve original order for WAW
        elif i < j and not wi.isdisjoint( wj ):
          if j not in adj[i]:
            adj[i].add( j )
            indeg[j] += 1
    q = [ i for i in range( n ) if indeg[i] == 0 ]
    order = []
    while q:
      u = q.pop( 0 )
      order.append( tasks[u] )
      for v in sorted( adj[u] ):
        indeg[v] -= 1
        if indeg[v] == 0:
          q.append( v )
    if len( order ) == n:
      return order
    return None

  def _group_dissolved_run( tasks ):
    n = len( tasks )
    if n <= 1:
      return tasks
    rws = [ _tok_rw( t ) for t in tasks ]
    writers_of = defaultdict( list )
    for idx, ( _r, w ) in enumerate( rws ):
      for oid in w:
        writers_of[oid].append( idx )
    adj = [ set() for _ in range( n ) ]
    indeg = [ 0 ] * n
    # Build exact DAG over dissolved tasks (RAW + WAR/WAW order preservation)
    for idx, ( r, w ) in enumerate( rws ):
      for oid in r:
        for u in writers_of.get( oid, () ):
          if u != idx:
            if idx not in adj[u]:
              adj[u].add( idx )
              indeg[idx] += 1
      for oid in w:
        for u in writers_of.get( oid, () ):
          if u < idx:
            if idx not in adj[u]:
              adj[u].add( idx )
              indeg[idx] += 1

    def _bucket_key( t ):
      if t[0] == "net":
        return ( 0, "net", "" )
      ir = t[1]
      rpath = ""
      if top is not None:
        try:
          rpath = _IDX_STRIP_RE.sub( "[*]", repr( top.get_update_block_host_component( ir.blk ) ) )
        except Exception:
          pass
      return ( 1, ir.template_sig if ir.rollable else id( ir ), rpath )

    def _nat( t ):
      if t[0] == "net":
        return ()
      ir = t[1]
      bname = getattr( ir.blk, "__name__", "" )
      if top is not None:
        try:
          return ( _natural_key( repr( top.get_update_block_host_component( ir.blk ) ) ), _natural_key( bname ) )
        except Exception:
          pass
      return ( (), _natural_key( bname ) )

    bkeys = [ _bucket_key( t ) for t in tasks ]
    nats  = [ _nat( t ) for t in tasks ]
    buckets = {}
    for i in range( n ):
      if indeg[i] == 0:
        buckets.setdefault( bkeys[i], [] ).append( i )
    net_k = ( 0, "net", "" )
    out = []
    while buckets:
      if net_k in buckets:
        ck = net_k
      else:
        ck = max( buckets.keys(), key=lambda k: ( len( buckets[k] ), -buckets[k][0] ) )
      idxs = buckets.pop( ck )
      idxs.sort( key=lambda i: nats[i] )
      for u in idxs:
        out.append( tasks[u] )
        for v in adj[u]:
          indeg[v] -= 1
          if indeg[v] == 0:
            buckets.setdefault( bkeys[v], [] ).append( v )
    return out if len( out ) == n else tasks

  # Pass 1: dissolve acyclic SCCs and template-group consecutive dissolved runs
  raw_out = []
  dissolved_buf = []
  def _flush_dissolved():
    if dissolved_buf:
      raw_out.extend( _group_dissolved_run( dissolved_buf ) )
      dissolved_buf.clear()

  for tok in up_p1:
    if tok[0] == "native_scc":
      dec = _try_decycle_one( tok[1] )
      if dec is not None:
        dissolved_buf.extend( dec )
        continue
    _flush_dissolved()
    raw_out.append( tok )
  _flush_dissolved()

  # Pass 2: coalesce consecutive `net` tokens into single merged `net` tokens
  merged = []
  for tok in raw_out:
    if tok[0] == "net" and merged and merged[-1][0] == "net":
      merged[-1] = ( "net", merged[-1][1] + tok[1] )
    else:
      merged.append( tok )
  return merged


def discover_rolled_batches( token_list, is_ff, batch_counter_start=0,
                             min_batch=4, top=None ):
  """Group consecutive homogeneous `('block_ir', RustBlockIR)` tokens into
  `('rolled', RolledBatch)` when M >= min_batch with no inter-block hazards."""
  out = []
  batches = []
  bid = batch_counter_start
  n = len( token_list )
  i = 0

  def _inst_key( ir ):
    bname = getattr( ir.blk, "__name__", "" )
    if top is not None:
      try:
        return (
          _natural_key( repr( top.get_update_block_host_component( ir.blk ) ) ),
          _natural_key( bname ),
        )
      except Exception:
        pass
    return ( (), _natural_key( bname ) )

  def _role_key( ir ):
    if top is not None:
      try:
        return _IDX_STRIP_RE.sub( "[*]", repr( top.get_update_block_host_component( ir.blk ) ) )
      except Exception:
        pass
    return ""

  while i < n:
    tok = token_list[i]
    if tok[0] != "block_ir" or not tok[1].rollable:
      out.append( tok )
      i += 1
      continue

    sig0 = tok[1].template_sig
    role0 = _role_key( tok[1] )
    run = [ tok[1] ]
    run_reads = set( tok[1].read_ids )
    run_writes = set( tok[1].write_ids )
    j = i + 1
    while j < n:
      ntok = token_list[j]
      if ntok[0] != "block_ir" or not ntok[1].rollable:
        break
      nir = ntok[1]
      if nir.template_sig != sig0 or _role_key( nir ) != role0:
        break
      if not is_ff:
        # Combinational blocks in one rolled loop must be independent
        if not run_writes.isdisjoint( nir.read_ids ):
          break
        if not run_writes.isdisjoint( nir.write_ids ):
          break
        if not run_reads.isdisjoint( nir.write_ids ):
          break
      else:
        # FF blocks must write disjoint target registers
        if not run_writes.isdisjoint( nir.write_ids ):
          break
      run.append( nir )
      run_reads.update( nir.read_ids )
      run_writes.update( nir.write_ids )
      j += 1

    if len( run ) >= min_batch:
      # Canonicalize to natural instance order so paired comb/FF batches
      # align 1-to-1 and chain/mesh neighbors are unit-stride!
      run.sort( key=_inst_key )
      batch = RolledBatch( run, is_ff, bid )
      bid += 1
      batches.append( batch )
      out.append( ( "rolled", batch ) )
    else:
      for b in run:
        out.append( ( "block_ir", b ) )
    i = j

  return out, batches, bid


#-------------------------------------------------------------------------
# Producer-Consumer Comb -> FF Loop Fusion
#-------------------------------------------------------------------------

def find_fusable_comb_ff_pairs( up_tokens, ff_tokens, protected_ids=None ):
  """Find rolled comb batches whose outputs are consumed solely by a paired
  rolled FF batch (1-to-1) and never read elsewhere or exposed as top ports."""
  comb_batches = [ (idx, t[1]) for idx, t in enumerate( up_tokens ) if t[0] == "rolled" ]
  ff_batches   = [ t[1] for t in ff_tokens if t[0] == "rolled" ]
  if not comb_batches or not ff_batches:
    return []

  # Compute suffix write sets across up_tokens so fusion only defers a comb
  # batch C into posedge FF execution when no input read by C is overwritten
  # later in the combinational schedule.
  token_writes = []
  for tok in up_tokens:
    k = tok[0]
    wset = set()
    if k == "block_ir":
      wset.update( tok[1].write_ids )
    elif k == "rolled":
      for blk in tok[1].blocks:
        wset.update( blk.write_ids )
    elif k == "net":
      for _src_obj, _slo, dst, _dlo, _w, _cv in tok[1]:
        if dst is not None:
          wset.add( id( dst ) )
    elif k == "native_scc":
      for st in tok[1]:
        if st[0] == "block_ir":
          wset.update( st[1].write_ids )
        elif st[0] == "net":
          for _src_obj, _slo, dst, _dlo, _w, _cv in st[1]:
            if dst is not None:
              wset.add( id( dst ) )
      for wb in tok[2]:
        wset.add( id( wb ) )
    token_writes.append( wset )

  writes_after = [ set() for _ in range( len( up_tokens ) ) ]
  running_w = set()
  for idx in range( len( up_tokens ) - 1, -1, -1 ):
    writes_after[idx] = set( running_w )
    running_w.update( token_writes[idx] )

  reader_counts = defaultdict( int )
  for tok in up_tokens:
    k = tok[0]
    if k == "block_ir":
      for oid in tok[1].read_ids:
        reader_counts[oid] += 1
    elif k == "rolled":
      for blk in tok[1].blocks:
        for oid in blk.read_ids:
          reader_counts[oid] += 1
    elif k == "net":
      for src_obj, _slo, _dst, _dlo, _w, _cv in tok[1]:
        if src_obj is not None:
          reader_counts[ id( src_obj ) ] += 1
    elif k == "native_scc":
      for st in tok[1]:
        if st[0] == "block_ir":
          for oid in st[1].read_ids:
            reader_counts[oid] += 1
        elif st[0] == "net":
          for src_obj, _slo, _dst, _dlo, _w, _cv in st[1]:
            if src_obj is not None:
              reader_counts[ id( src_obj ) ] += 1
      for wb in tok[2]:
        reader_counts[ id( wb ) ] += 1

  for tok in ff_tokens:
    k = tok[0]
    if k == "block_ir":
      for oid in tok[1].read_ids:
        reader_counts[oid] += 1
    elif k == "rolled":
      for blk in tok[1].blocks:
        for oid in blk.read_ids:
          reader_counts[oid] += 1

  if protected_ids:
    for oid in protected_ids:
      reader_counts[oid] += 2

  fused = []
  used_ff = set()
  for cb_idx, cb in comb_batches:
    ir0 = cb.blocks[0]
    if not ir0.is_pure_comb_assigns:
      continue
    # Soundness: no input read by C may be overwritten later in up_tokens
    if any( oid in writes_after[cb_idx] for oid in cb.read_ids ):
      continue
    M = len( cb.blocks )
    comb_out_seqs = {}
    for cpidx in ir0.pure_comb_writes:
      seq = tuple( id( blk.sig_params[cpidx][0] ) for blk in cb.blocks )
      if len( set( seq ) ) != M:
        comb_out_seqs = None
        break
      if any( reader_counts[oid] != 1 for oid in seq ):
        comb_out_seqs = None
        break
      if any( oid in cb.read_ids for oid in seq ):
        comb_out_seqs = None
        break
      comb_out_seqs[cpidx] = seq
    if not comb_out_seqs:
      continue

    for fb in ff_batches:
      if fb.batch_id in used_ff or len( fb.blocks ) != M:
        continue
      fir0 = fb.blocks[0]
      ff_in_seqs = {}
      for fpidx in range( len( fir0.sig_params ) ):
        seq = tuple( id( blk.sig_params[fpidx][0] ) for blk in fb.blocks )
        ff_in_seqs[seq] = fpidx
      mapping = {}
      ok = True
      for cpidx, seq in comb_out_seqs.items():
        if seq in ff_in_seqs:
          mapping[cpidx] = ff_in_seqs[seq]
        else:
          ok = False
          break
      if ok:
        # Ensure comb batch does NOT read any comb wire written AFTER fb
        # (it only reads FFs or comb wires written before cb, which are
        # valid at posedge since cb is in update_tokens)
        fused.append( ( cb, fb, mapping ) )
        used_ff.add( fb.batch_id )
        break

  return fused


#-------------------------------------------------------------------------
# Split-Width Flat SoA Arena Layout (with 64B Cache-Line Output Alignment)
#-------------------------------------------------------------------------

class RustArenaLayout:
  """Assigns every live `RsBits` signal to a Split-Width SoA Arena slot."""

  def __init__( s, flip_bits, align64=True ):
    s.flip_ids    = { id( b ) for b in flip_bits }
    s.align64     = align64
    s.ff32_objs   = []
    s.comb32_objs = []
    s.ff64_objs   = []
    s.comb64_objs = []
    s.wide_objs   = []
    s.loc         = {}  # id(b) -> (region_u8, idx, nbits)

  def _place( s, b ):
    oid = id( b )
    if oid in s.loc:
      return s.loc[oid]
    nb = b.nbits
    is_ff = oid in s.flip_ids
    if nb <= 32:
      if is_ff:
        idx = len( s.ff32_objs )
        s.ff32_objs.append( b )
        entry = ( REGION_FF32, idx, nb )
      else:
        idx = len( s.comb32_objs )
        s.comb32_objs.append( b )
        entry = ( REGION_COMB32, idx, nb )
    elif nb <= 64:
      if is_ff:
        idx = len( s.ff64_objs )
        s.ff64_objs.append( b )
        entry = ( REGION_FF64, idx, nb )
      else:
        idx = len( s.comb64_objs )
        s.comb64_objs.append( b )
        entry = ( REGION_COMB64, idx, nb )
    else:
      idx = len( s.wide_objs )
      s.wide_objs.append( b )
      entry = ( REGION_WIDE, idx, nb )
    s.loc[oid] = entry
    return entry

  def _pad_ff32_for_aligned_out( s, prefix_len ):
    if not s.align64:
      return
    cur = len( s.ff32_objs )
    rem = ( cur + prefix_len ) & 15
    if rem != 0:
      for _ in range( 16 - rem ):
        s.ff32_objs.append( None )

  def _pad_comb32_to_cacheline( s ):
    if not s.align64:
      return
    rem = len( s.comb32_objs ) & 15
    if rem != 0:
      for _ in range( 16 - rem ):
        s.comb32_objs.append( None )

  def plan_from_batches( s, ff_batches, comb_batches, fused_pairs,
                         all_signals, flip_bits ):
    ff_to_comb = { fb.batch_id: cb for cb, fb, _m in fused_pairs }

    # 1. Co-allocate FF batch outputs on 64B cache-line boundaries with
    #    k-prefix seed co-allocation (k in {1,2,4,8,16,32,64})!
    for fb in ff_batches:
      M = len( fb.blocks )
      n_params = len( fb.blocks[0].sig_params )
      out_param_lists = []
      in_param_lists  = []
      for p in range( n_params ):
        objs = [ blk.sig_params[p][0] for blk in fb.blocks ]
        ids  = [ id( o ) for o in objs ]
        if ( len( set( ids ) ) == M
             and all( oid in s.flip_ids for oid in ids )
             and objs[0].nbits <= 32 ):
          if ids[0] in fb.blocks[0].write_ids:
            out_param_lists.append( objs )
          else:
            in_param_lists.append( objs )

      cb = ff_to_comb.get( fb.batch_id )
      if cb is not None:
        for p in range( len( cb.blocks[0].sig_params ) ):
          objs = [ blk.sig_params[p][0] for blk in cb.blocks ]
          ids  = [ id( o ) for o in objs ]
          if ( all( oid in s.flip_ids for oid in ids )
               and objs[0].nbits <= 32 ):
            if id( objs[0] ) not in cb.blocks[0].write_ids:
              in_param_lists.append( objs )

      for out_objs in out_param_lists:
        out_ids = [ id( o ) for o in out_objs ]
        if any( oid in s.loc for oid in out_ids ):
          continue
        prefix_seeds = None
        for in_objs in in_param_lists:
          in_ids = [ id( o ) for o in in_objs ]
          for k in ( 1, 2, 4, 8, 16, 32, 64 ):
            if M > k and in_ids[k:] == out_ids[:-k]:
              seeds = in_objs[:k]
              if all( id( sd ) in s.flip_ids
                      and id( sd ) not in s.loc
                      and sd.nbits <= 32 for sd in seeds ):
                prefix_seeds = seeds
                break
          if prefix_seeds is not None:
            break
        if prefix_seeds is not None:
          s._pad_ff32_for_aligned_out( len( prefix_seeds ) )
          for sd in prefix_seeds:
            s._place( sd )
        else:
          s._pad_ff32_for_aligned_out( 0 )
        for o in out_objs:
          s._place( o )

    # 2. Co-allocate rolled comb batch outputs contiguously on 64B boundaries
    for cb in comb_batches:
      M = len( cb.blocks )
      for p in range( len( cb.blocks[0].sig_params ) ):
        objs = [ blk.sig_params[p][0] for blk in cb.blocks ]
        ids  = [ id( o ) for o in objs ]
        if len( set( ids ) ) == M and ids[0] in cb.blocks[0].write_ids:
          if objs[0].nbits <= 32 and not any( oid in s.loc for oid in ids ):
            s._pad_comb32_to_cacheline()
          for o in objs:
            s._place( o )

    # 3. Place all remaining flip_bits and signals
    for b in flip_bits:
      s._place( b )
    for b in all_signals:
      s._place( b )

  def place_contiguous_comb32_slab( s, objs ):
    """Allocate `objs` (all <=32-bit, NOT in flip_ids) contiguously inside C32
    starting on a 64B cache-line boundary, returning the base index."""
    s._pad_comb32_to_cacheline()
    base = len( s.comb32_objs )
    for o in objs:
      oid = id( o )
      assert oid not in s.loc and oid not in s.flip_ids and o.nbits <= 32
      idx = len( s.comb32_objs )
      s.comb32_objs.append( o )
      s.loc[oid] = ( REGION_COMB32, idx, o.nbits )
    return base

  def get_loc( s, b ):
    return s._place( b )


#-------------------------------------------------------------------------
# Lowering RolledBatch (+ Optional Fused Comb) -> Cranelift `("rolled", ...)`
#-------------------------------------------------------------------------

def lower_rolled_batch_ir( batch, arena, builder,
                           fused_comb=None, comb_to_ff_map=None ):
  """Lower a `RolledBatch` (and optional fused comb producer batch) into a
  single Cranelift `("rolled", trip_count, params, hoist_cond, then_b, else_b)`
  statement."""
  M = len( batch.blocks )
  ir0 = batch.blocks[0]

  params = []  # list of RolledParam tuples for rust/jit_arena.rs

  def _add_sig_param( objs ):
    locs = [ arena.get_loc( o ) for o in objs ]
    reg0 = locs[0][0]
    idxs = [ loc[1] for loc in locs ]
    if all( loc[0] == reg0 and loc[1] == idxs[0] for loc in locs ):
      p = ( "bcast", reg0, idxs[0] )
    elif all( loc[0] == reg0 and loc[1] == idxs[0] + k
              for k, loc in enumerate( locs ) ):
      p = ( "aff1", reg0, idxs[0] )
    elif all( loc[0] == reg0 for loc in locs ):
      tid = builder.intern_u32_table( idxs )
      p = ( "gath", reg0, tid )
    else:
      return None
    pidx = len( params )
    params.append( p )
    return pidx

  def _add_const_param( vals ):
    if all( v == vals[0] for v in vals ):
      p = ( "cbcast", int( vals[0] ) )
    else:
      tid = builder.intern_u32_table( [ int( v ) for v in vals ] )
      p = ( "ctbl", tid )
    pidx = len( params )
    params.append( p )
    return pidx

  # Register FF batch signal params & const params
  ff_sig_pidxs = []
  for p in range( len( ir0.sig_params ) ):
    objs = [ blk.sig_params[p][0] for blk in batch.blocks ]
    rp = _add_sig_param( objs )
    if rp is None:
      return None  # mixed regions fallback
    ff_sig_pidxs.append( rp )

  ff_const_pidxs = []
  for c in range( len( ir0.const_params ) ):
    vals = [ blk.const_params[c] for blk in batch.blocks ]
    ff_const_pidxs.append( _add_const_param( vals ) )

  # Remap a template expression's param/const/var references
  def _remap_expr( e, sig_map, const_map, var_off, fused_var_for_sig=None ):
    tag = e[0]
    if tag == "rc":
      return e
    if tag == "rv":
      return ( "rv", e[1] + var_off )
    if tag == "rp":
      if fused_var_for_sig is not None and e[1] in fused_var_for_sig:
        return ( "rv", fused_var_for_sig[ e[1] ] )
      return ( "rp", sig_map[ e[1] ] )
    if tag == "rp_c":
      return ( "rp", const_map[ e[1] ] )
    if tag == "rsl":
      return ( "rsl", _remap_expr( e[1], sig_map, const_map, var_off,
                                   fused_var_for_sig ), e[2], e[3] )
    if tag == "ru":
      return ( "ru", e[1], _remap_expr( e[2], sig_map, const_map, var_off,
                                        fused_var_for_sig ), e[3] )
    if tag == "rb":
      return ( "rb", e[1],
               _remap_expr( e[2], sig_map, const_map, var_off, fused_var_for_sig ),
               _remap_expr( e[3], sig_map, const_map, var_off, fused_var_for_sig ),
               e[4] )
    if tag == "rsel":
      return ( "rsel",
               _remap_expr( e[1], sig_map, const_map, var_off, fused_var_for_sig ),
               _remap_expr( e[2], sig_map, const_map, var_off, fused_var_for_sig ),
               _remap_expr( e[3], sig_map, const_map, var_off, fused_var_for_sig ) )
    raise ValueError( f"Unknown rolled expr tag: {tag}" )

  def _remap_stmts( slist, sig_map, const_map, var_off, fused_var_for_sig=None ):
    out = []
    for st in slist:
      tag = st[0]
      if tag == "rvs":
        out.append( ( "rvs", st[1] + var_off,
                      _remap_expr( st[2], sig_map, const_map, var_off,
                                   fused_var_for_sig ) ) )
      elif tag == "rps":
        out.append( ( "rps", sig_map[ st[1] ], st[2], st[3],
                      _remap_expr( st[4], sig_map, const_map, var_off,
                                   fused_var_for_sig ) ) )
      elif tag == "rif":
        out.append( (
          "rif",
          _remap_expr( st[1], sig_map, const_map, var_off, fused_var_for_sig ),
          _remap_stmts( st[2], sig_map, const_map, var_off, fused_var_for_sig ),
          _remap_stmts( st[3], sig_map, const_map, var_off, fused_var_for_sig ),
        ) )
    return out

  # Optional fused comb producer preamble (kept in SIMD registers!)
  comb_preamble = []
  fused_var_for_ff_pidx = {}
  if fused_comb is not None and comb_to_ff_map:
    cir0 = fused_comb.blocks[0]
    comb_sig_pidxs = {}
    comb_var_for_cpidx = {}
    next_fvar = 10000  # disjoint from FF locals 0..9999
    for cp in range( len( cir0.sig_params ) ):
      if cp in comb_to_ff_map:
        ff_q = comb_to_ff_map[cp]
        comb_var_for_cpidx[cp] = next_fvar
        fused_var_for_ff_pidx[ff_q] = next_fvar
        next_fvar += 1
      else:
        objs = [ blk.sig_params[cp][0] for blk in fused_comb.blocks ]
        rp = _add_sig_param( objs )
        if rp is None:
          return None
        comb_sig_pidxs[cp] = rp

    comb_const_pidxs = []
    for cc in range( len( cir0.const_params ) ):
      vals = [ blk.const_params[cc] for blk in fused_comb.blocks ]
      comb_const_pidxs.append( _add_const_param( vals ) )

    c_var_off = 20000
    for cst in cir0.rolled_stmts:
      if cst[0] == "rvs":
        comb_preamble.append( (
          "rvs", cst[1] + c_var_off,
          _remap_expr( cst[2], comb_sig_pidxs, comb_const_pidxs, c_var_off )
        ) )
      elif cst[0] == "rps":
        cp = cst[1]
        ex = _remap_expr( cst[4], comb_sig_pidxs, comb_const_pidxs, c_var_off )
        if cp in comb_var_for_cpidx:
          # Mask if width < 32 and store directly into register var!
          w = cst[3]
          if w < 32:
            ex = ( "rb", "and", ex, ( "rc", ( 1 << w ) - 1 ), w )
          comb_preamble.append( ( "rvs", comb_var_for_cpidx[cp], ex ) )
        else:
          comb_preamble.append( ( "rps", comb_sig_pidxs[cp], cst[2], cst[3], ex ) )

  # Check if top-level `if (reset)` can be hoisted outside the vector loop!
  def _body_uses_any_pidx( slist, target_pidxs ):
    def _eu( e ):
      t = e[0]
      if t == "rp":
        return e[1] in target_pidxs
      if t == "rsl":
        return _eu( e[1] )
      if t == "ru":
        return _eu( e[2] )
      if t == "rb":
        return _eu( e[2] ) or _eu( e[3] )
      if t == "rsel":
        return _eu( e[1] ) or _eu( e[2] ) or _eu( e[3] )
      return False
    for st in slist:
      if st[0] == "rvs" and _eu( st[2] ):
        return True
      if st[0] == "rps" and _eu( st[4] ):
        return True
      if st[0] == "rif" and ( _eu( st[1] )
                              or _body_uses_any_pidx( st[2], target_pidxs )
                              or _body_uses_any_pidx( st[3], target_pidxs ) ):
        return True
    return False

  if ir0.top_if_info is not None:
    cond_e, cond_pidxs, tb, eb = ir0.top_if_info
    if all( params[ ff_sig_pidxs[p] ][0] == "bcast" for p in cond_pidxs ):
      hc = _remap_expr( cond_e, ff_sig_pidxs, ff_const_pidxs, 0 )
      fused_ff_set = set( fused_var_for_ff_pidx.keys() )
      t_body = []
      if comb_preamble and _body_uses_any_pidx( tb, fused_ff_set ):
        t_body.extend( comb_preamble )
      t_body.extend( _remap_stmts( tb, ff_sig_pidxs, ff_const_pidxs, 0,
                                   fused_var_for_ff_pidx ) )
      e_body = []
      if comb_preamble and _body_uses_any_pidx( eb, fused_ff_set ):
        e_body.extend( comb_preamble )
      e_body.extend( _remap_stmts( eb, ff_sig_pidxs, ff_const_pidxs, 0,
                                   fused_var_for_ff_pidx ) )
      return ( "rolled", M, params, hc, t_body, e_body )

  full_body = list( comb_preamble )
  full_body.extend( _remap_stmts( ir0.rolled_stmts, ff_sig_pidxs,
                                  ff_const_pidxs, 0, fused_var_for_ff_pidx ) )
  return ( "rolled", M, params, None, full_body, [] )


#-------------------------------------------------------------------------
# Dead Observer-Comb Elision (SCC-Aware Backward Fixpoint)
#-------------------------------------------------------------------------

def compute_observer_comb_indices( up_tokens, ff_tokens ):
  """Identify indices in `up_tokens` outside the backward dependency slice
  of all FF blocks and SCC loops (e.g., output digests). Safely skipped on
  inner cycles 0..N-2 of `sim_tick_n(N)` and materialized once at the end."""
  live_needed = set()
  for tok in ff_tokens:
    k = tok[0]
    if k in ( "block_ir", "rolled" ):
      live_needed.update( tok[1].read_ids )
    else:
      return set()

  def _collect_rw( tok ):
    k = tok[0]
    if k in ( "block_ir", "rolled" ):
      return tok[1].read_ids, tok[1].write_ids, False, True
    if k == "net":
      r = { id( src ) for src, _slo, _dst, _dlo, _w, _cv in tok[1]
            if src is not None }
      w = { id( dst ) for _src, _slo, dst, _dlo, _w, _cv in tok[1] }
      return r, w, False, True
    if k == "native_scc":
      r_all, w_all = set(), set()
      for st in tok[1]:
        sr, sw, _sm, sok = _collect_rw( st )
        if not sok:
          return set(), set(), True, False
        r_all.update( sr )
        w_all.update( sw )
      for wb in tok[2]:
        r_all.add( id( wb ) )
      return r_all, w_all, True, True
    return set(), set(), True, False

  token_rw = []
  for tok in up_tokens:
    r, w, must_keep, ok = _collect_rw( tok )
    if not ok:
      return set()
    token_rw.append( ( r, w, must_keep ) )

  needed_idxs = set()
  changed = True
  while changed:
    changed = False
    for idx in range( len( up_tokens ) - 1, -1, -1 ):
      if idx in needed_idxs:
        continue
      r, w, must_keep = token_rw[idx]
      if must_keep or ( not w.isdisjoint( live_needed ) ):
        needed_idxs.add( idx )
        live_needed.update( r )
        changed = True

  return { i for i in range( len( up_tokens ) ) if i not in needed_idxs }
