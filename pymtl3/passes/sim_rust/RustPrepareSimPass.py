"""
==========================================================================
RustPrepareSimPass.py
==========================================================================
Lowers PyMTL3's scheduled DAG, wire nets, flip-flops, SCC fixed-point
loops, top-level InPort checks, and tracing hooks into `RustSimEngine`
(`pymtl3._rust.RustSimEngine`).

Operates in place on the exact same live `Bits` and `BitStruct` objects
seen by Python `@update`, `@update_ff`, `@update_once`, greenlets,
`VcdGenerationPass`, and `line_trace()`.

Author : Yanghui Ou, Moyang Wang
  Date : Dec 15, 2026
"""
from copy import deepcopy
import re

from pymtl3 import _rust
from pymtl3.datatypes import Bits, b1, is_bitstruct_class, is_bitstruct_inst
from pymtl3.dsl.Connectable import Const, MethodPort
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.passes.backends.verilog import VerilogTBGenPass
from pymtl3.passes.BasePass import PassMetadata
from pymtl3.passes.errors import PassOrderError
from pymtl3.passes.sim.PrepareSimPass import PrepareSimPass
from pymtl3.passes.tracing.CLLineTracePass import CLLineTracePass
from pymtl3.passes.tracing.PrintTextWavePass import PrintTextWavePass
from pymtl3.passes.tracing.VcdGenerationPass import VcdGenerationPass

from .RustArenaOpt import (
  RustArenaLayout,
  RustBlockIR,
  compute_observer_comb_indices,
  discover_rolled_batches,
  find_fusable_comb_ff_pairs,
  lower_rolled_batch_ir,
)
from .RustCodegen import RustJitBuilder
from .RustSchedulePass import _NetBlkPlaceholder

RsBits      = _rust.Bits
_RE_SUBPATH = re.compile( r"\.([A-Za-z_]\w*)|\[(\d+)\]" )

#-------------------------------------------------------------------------
# Live Object & BitStruct Flattening Helpers
#-------------------------------------------------------------------------

# Return `(live_obj, lo, width_or_None)` for a DSL Signal after lock.
def _resolve_live_signal( sig, sig_map ):
  if sig.is_sliced_signal():
    parent_obj, _, _ = _resolve_live_signal( sig.get_parent_object(), sig_map )
    sl = sig._dsl.slice
    return parent_obj, sl.start, sl.stop - sl.start

  top_sig = sig.get_top_level_signal()
  obj     = sig_map[top_sig][-1]
  if sig is top_sig:
    return obj, 0, None

  # Walk `.field` / `[idx]` suffix from `top_sig` down to `sig`
  suffix = repr( sig )[ len( repr( top_sig ) ) : ]
  for attr, idx in _RE_SUBPATH.findall( suffix ):
    if attr:
      obj = getattr( obj, attr )
    else:
      obj = obj[ int( idx ) ]
  return obj, 0, None

# Return `(host, attr_or_None, list_idx, live_obj)` for a watched Signal.
def _resolve_watch_target( sig, sig_map ):
  top_sig = sig.get_top_level_signal()
  container, key, is_list, live = sig_map[top_sig]
  if sig is top_sig:
    if is_list:
      return container, None, key, live
    return container, key, 0, live

  suffix = repr( sig )[ len( repr( top_sig ) ) : ]
  tokens = _RE_SUBPATH.findall( suffix )
  obj    = live
  for attr, idx in tokens[:-1]:
    obj = getattr( obj, attr ) if attr else obj[ int( idx ) ]
  last_attr, last_idx = tokens[-1]
  if last_attr:
    return obj, last_attr, 0, getattr( obj, last_attr )
  i = int( last_idx )
  return obj, None, i, obj[i]

# Return list of `(leaf_obj, bit_offset_lsb, leaf_nbits)` in struct order.
# Matches `bitstructs.py` `to_bits()` packing: fields declared first are
# MSB; inside list fields, index 0 is LSB and index -1 is MSB.
def _flatten_bitstruct_with_offsets( obj ):
  if isinstance( obj, RsBits ):
    return [ ( obj, 0, obj.nbits ) ]
  if not is_bitstruct_inst( obj ):
    return None

  leaves_msb = []

  def _walk( val, ftype ):
    if isinstance( ftype, list ):
      for i in reversed( range( len( ftype ) ) ):
        _walk( val[i], ftype[0] )
    elif is_bitstruct_class( ftype ):
      for fname, sub_t in ftype.__bitstruct_fields__.items():
        _walk( getattr( val, fname ), sub_t )
    else:
      if not isinstance( val, RsBits ):
        raise TypeError( "Non-RustBits leaf" )
      leaves_msb.append( val )

  try:
    for fname, ftype in type( obj ).__bitstruct_fields__.items():
      _walk( getattr( obj, fname ), ftype )
  except TypeError:
    return None

  # Compute LSB-based bit offsets from MSB-ordered leaf list
  total   = sum( b.nbits for b in leaves_msb )
  bit_pos = total
  result  = []
  for b in leaves_msb:
    bit_pos -= b.nbits
    result.append( ( b, bit_pos, b.nbits ) )
  return result

def _collect_flip_leaves( obj, bits_out, py_out, seen_ids ):
  if isinstance( obj, RsBits ):
    oid = id( obj )
    if oid not in seen_ids:
      seen_ids.add( oid )
      bits_out.append( obj )
  elif isinstance( obj, list ):
    for item in obj:
      _collect_flip_leaves( item, bits_out, py_out, seen_ids )
  elif is_bitstruct_inst( obj ):
    for fname in type( obj ).__bitstruct_fields__:
      _collect_flip_leaves( getattr( obj, fname ), bits_out, py_out, seen_ids )
  else:
    oid = id( obj )
    if oid not in seen_ids:
      seen_ids.add( oid )
      py_out.append( obj )

# Collect all leaf `RsBits` in `obj`; returns False if non-Bits found.
def _collect_watch_bits( obj, bits_out, seen_ids ):
  if isinstance( obj, RsBits ):
    oid = id( obj )
    if oid not in seen_ids:
      seen_ids.add( oid )
      bits_out.append( obj )
    return True
  if isinstance( obj, list ):
    for item in obj:
      if not _collect_watch_bits( item, bits_out, seen_ids ):
        return False
    return True
  if is_bitstruct_inst( obj ):
    for fname in type( obj ).__bitstruct_fields__:
      if not _collect_watch_bits( getattr( obj, fname ), bits_out, seen_ids ):
        return False
    return True
  return False

#-------------------------------------------------------------------------
# Net Copy Lowering
#-------------------------------------------------------------------------

# Lower `(writer, readers)` to Rust NetCopy 6-tuples, or None on fallback.
def _lower_net_to_entries( writer, readers, sig_map ):
  if not readers:
    return []

  entries = []

  if isinstance( writer, Const ):
    cval = writer._dsl.const
    for r in readers:
      dst_obj, dst_lo, dst_w = _resolve_live_signal( r, sig_map )
      if isinstance( dst_obj, RsBits ):
        width = dst_w if dst_w is not None else dst_obj.nbits
        if isinstance( cval, ( int, Bits ) ):
          entries.append( ( None, 0, dst_obj, dst_lo, width, int( cval ) ) )
        elif is_bitstruct_inst( cval ):
          val = int( cval.to_bits() )
          entries.append( ( None, 0, dst_obj, dst_lo, width, val ) )
        else:
          return None
      elif is_bitstruct_inst( dst_obj ) and dst_w is None:
        dst_leaves = _flatten_bitstruct_with_offsets( dst_obj )
        if dst_leaves is None:
          return None
        if isinstance( cval, ( int, Bits ) ):
          cint = int( cval )
          for leaf, off, w in dst_leaves:
            v = ( cint >> off ) & ( ( 1 << w ) - 1 )
            entries.append( ( None, 0, leaf, 0, w, v ) )
        elif is_bitstruct_inst( cval ):
          cint = int( cval.to_bits() )
          for leaf, off, w in dst_leaves:
            v = ( cint >> off ) & ( ( 1 << w ) - 1 )
            entries.append( ( None, 0, leaf, 0, w, v ) )
        else:
          return None
      else:
        return None
    return entries

  # Signal writer
  src_obj, src_lo, src_w = _resolve_live_signal( writer, sig_map )

  if isinstance( src_obj, RsBits ):
    src_width = src_w if src_w is not None else src_obj.nbits
    for r in readers:
      dst_obj, dst_lo, dst_w = _resolve_live_signal( r, sig_map )
      if isinstance( dst_obj, RsBits ):
        width = dst_w if dst_w is not None else dst_obj.nbits
        if width != src_width:
          return None
        entries.append( ( src_obj, src_lo, dst_obj, dst_lo, width, None ) )
      elif is_bitstruct_inst( dst_obj ) and dst_w is None:
        dst_leaves = _flatten_bitstruct_with_offsets( dst_obj )
        if dst_leaves is None or dst_obj.nbits != src_width:
          return None
        for leaf, off, w in dst_leaves:
          entries.append( ( src_obj, src_lo + off, leaf, 0, w, None ) )
      else:
        return None
    return entries

  if is_bitstruct_inst( src_obj ) and src_w is None:
    src_leaves = _flatten_bitstruct_with_offsets( src_obj )
    if src_leaves is None:
      return None
    for r in readers:
      dst_obj, dst_lo, dst_w = _resolve_live_signal( r, sig_map )
      if isinstance( dst_obj, RsBits ):
        width = dst_w if dst_w is not None else dst_obj.nbits
        if width != src_obj.nbits:
          return None
        for leaf, off, w in src_leaves:
          entries.append( ( leaf, 0, dst_obj, dst_lo + off, w, None ) )
      elif is_bitstruct_inst( dst_obj ) and dst_w is None:
        dst_leaves = _flatten_bitstruct_with_offsets( dst_obj )
        if dst_leaves is None or dst_obj.nbits != src_obj.nbits:
          return None
        if ( len( src_leaves ) == len( dst_leaves )
             and all( sl[2] == dl[2]
                      for sl, dl in zip( src_leaves, dst_leaves ) ) ):
          for ( s_leaf, _, w ), ( d_leaf, _, _ ) in zip(
            src_leaves, dst_leaves
          ):
            entries.append( ( s_leaf, 0, d_leaf, 0, w, None ) )
        else:
          return None
      else:
        return None
    return entries

  return None

# Python fallback closure for nets carrying arbitrary non-Bits objects.
def _make_py_net_fallback( writer, readers, sig_map ):
  if isinstance( writer, Const ):
    cval    = writer._dsl.const
    targets = [ _resolve_live_signal( r, sig_map ) for r in readers ]

    def _const_net():
      for dst_obj, dst_lo, dst_w in targets:
        if dst_w is not None:
          dst_obj[ dst_lo : dst_lo + dst_w ] = cval
        else:
          dst_obj @= cval

    return _const_net

  src_obj, src_lo, src_w = _resolve_live_signal( writer, sig_map )
  targets = [ _resolve_live_signal( r, sig_map ) for r in readers ]

  def _sig_net():
    val = src_obj[ src_lo : src_lo + src_w ] if src_w is not None else src_obj
    for dst_obj, dst_lo, dst_w in targets:
      if dst_w is not None:
        dst_obj[ dst_lo : dst_lo + dst_w ] = val
      else:
        dst_obj @= val

  return _sig_net

#-------------------------------------------------------------------------
# RustPrepareSimPass
#-------------------------------------------------------------------------

class RustPrepareSimPass( PrepareSimPass ):

  def __init__( s, print_line_trace=True, reset_active_high=True,
                   compile_rtl=False, arena_opt=True,
                   enable_rolling=True, enable_fusion=True,
                   enable_observer_elision=True, enable_ping_pong=True,
                   enable_align64=True ):
    super().__init__(
      print_line_trace  = print_line_trace,
      reset_active_high = reset_active_high,
    )
    s.compile_rtl             = compile_rtl and _rust.has_jit()
    s.arena_opt               = arena_opt
    s.enable_rolling          = enable_rolling
    s.enable_fusion           = enable_fusion
    s.enable_observer_elision = enable_observer_elision
    s.enable_ping_pong        = enable_ping_pong
    s.enable_align64          = enable_align64

  def __call__( s, top ):
    if hasattr( top, "sim_reset" ):
      raise AttributeError( "Please rename the attribute top.sim_reset" )
    if hasattr( top, "print_line_trace" ):
      raise AttributeError(
        "Please modify the attribute top.print_line_trace"
      )
    if not hasattr( top, "_sched" ):
      raise PassOrderError( "_sched" )
    if not hasattr( top._sched, "rust_schedule_items" ):
      raise PassOrderError( "rust_schedule_items" )

    top._sim = PassMetadata()

    engine = _rust.RustSimEngine( UpblkCyclicError, deepcopy )
    top._sim.rust_engine      = engine
    top._sim.simulated_cycles = 0

    s._create_rust_cycle_and_trace( top, engine )
    s.create_lock_unlock_simulation( top )
    top.lock_in_simulation()

    if s.compile_rtl:
      if s.arena_opt:
        s._build_arena_compiled_schedules( top, engine )
      else:
        s._build_compiled_schedules( top, engine )
    else:
      s._build_engine_schedules( top, engine )
    s._bind_sim_methods( top, engine )

  def _create_rust_cycle_and_trace( s, top, engine ):
    def sim_cycle_count():
      return engine.cycle_count()
    top.sim_cycle_count = sim_cycle_count

    if s.print_line_trace and hasattr( top, "line_trace" ):
      def print_line_trace():
        print( f"{engine.cycle_count():3}: {top.line_trace()}" )
      top.print_line_trace = print_line_trace

  # Lower a list of blocks/nets, coalescing adjacent native NetCopy steps.
  def _lower_block_list( s, engine, blks, net_specs, sig_map ):
    steps       = []
    pending_net = []

    def _flush_nets():
      if pending_net:
        steps.append( engine.make_net_copy_step( pending_net ) )
        pending_net.clear()

    for blk in blks:
      if isinstance( blk, _NetBlkPlaceholder ):
        writer, readers = net_specs[blk]
        if not readers:
          continue
        entries = _lower_net_to_entries( writer, readers, sig_map )
        if entries is not None:
          pending_net.extend( entries )
        else:
          _flush_nets()
          steps.append( engine.make_py_step(
            _make_py_net_fallback( writer, readers, sig_map )
          ) )
      else:
        _flush_nets()
        steps.append( engine.make_py_step( blk ) )

    _flush_nets()
    return steps

  def _build_engine_schedules( s, top, engine ):
    sig_map   = top._sim.signal_object_mapping
    net_specs = top._dag.rust_net_specs

    #---------------------------------------------------------------------
    # 1. Intra-cycle combinational / update schedule (with SCC loops)
    #---------------------------------------------------------------------

    update_steps = []
    pending_net  = []

    def _flush_top_nets():
      if pending_net:
        update_steps.append( engine.make_net_copy_step( pending_net ) )
        pending_net.clear()

    for item in top._sched.rust_schedule_items:
      kind = item[0]
      if kind == "blk":
        blk = item[1]
        if isinstance( blk, _NetBlkPlaceholder ):
          writer, readers = net_specs[blk]
          if not readers:
            continue
          entries = _lower_net_to_entries( writer, readers, sig_map )
          if entries is not None:
            pending_net.extend( entries )
          else:
            _flush_top_nets()
            update_steps.append( engine.make_py_step(
              _make_py_net_fallback( writer, readers, sig_map )
            ) )
        else:
          _flush_top_nets()
          update_steps.append( engine.make_py_step( blk ) )
      else:
        _flush_top_nets()
        _, scc_blks, watch_vars, err_msg = item
        scc_steps = s._lower_block_list( engine, scc_blks, net_specs, sig_map )

        watch_bits = []
        watch_py   = []
        seen_ids   = set()
        for var in watch_vars:
          host, attr, lidx, live = _resolve_watch_target( var, sig_map )
          if not _collect_watch_bits( live, watch_bits, seen_ids ):
            has_clone = (
              issubclass( var._dsl.Type, Bits )
              or is_bitstruct_class( var._dsl.Type )
            )
            watch_py.append( ( host, attr, lidx, has_clone ) )

        update_steps.append(
          engine.make_scc_step( scc_steps, watch_bits, watch_py, err_msg )
        )

    _flush_top_nets()

    #---------------------------------------------------------------------
    # 2. Posedge FF + FlipAll + Tracing + AdvanceCycle schedule
    #---------------------------------------------------------------------

    ff_steps = []

    if top.has_metadata( VcdGenerationPass.vcd_func ):
      ff_steps.append( engine.make_py_step(
        top.get_metadata( VcdGenerationPass.vcd_func )
      ) )

    if top.has_metadata( PrintTextWavePass.textwave_func ):
      ff_steps.append( engine.make_py_step(
        top.get_metadata( PrintTextWavePass.textwave_func )
      ) )

    if top.has_metadata( VerilogTBGenPass.vtbgen_hooks ):
      for hook in top.get_metadata( VerilogTBGenPass.vtbgen_hooks ):
        ff_steps.append( engine.make_py_step( hook ) )

    for ff_blk in top._sched.schedule_ff:
      ff_steps.append( engine.make_py_step( ff_blk ) )

    flip_bits = []
    flip_py   = []
    seen_flip = set()
    for sig in top._sched.rust_flip_signals:
      live, _, _ = _resolve_live_signal( sig, sig_map )
      _collect_flip_leaves( live, flip_bits, flip_py, seen_flip )

    if flip_bits or flip_py:
      ff_steps.append( engine.make_flip_step( flip_bits, flip_py ) )

    ff_steps.append( engine.make_advance_cycle_step() )

    method_ports = top.get_all_object_filter(
      lambda x: isinstance( x, MethodPort )
    )
    is_pure_rtl  = (
      len( method_ports ) == 0 and len( top.get_all_update_once() ) == 0
    )

    if ( method_ports
         and top.has_metadata( CLLineTracePass.clear_cl_trace_func ) ):
      ff_steps.append( engine.make_py_step(
        top.get_metadata( CLLineTracePass.clear_cl_trace_func )
      ) )

    #---------------------------------------------------------------------
    # 3. Top-level InPort identity check (native Rust step)
    #---------------------------------------------------------------------

    inport_entries = []
    for x in top._dsl.all_signals:
      if ( x.is_input_value_port()
           and x.is_top_level_signal()
           and x.get_host_component() is top ):
        container, key, is_list, expected = sig_map[x]
        msg = f"Please use @= to assign top level InPort top.{repr( x )[2:]}"
        if is_list:
          inport_entries.append( ( container, None, key, expected, msg ) )
        else:
          inport_entries.append( ( container, key, 0, expected, msg ) )

    inport_step = (
      engine.make_inport_check_step( inport_entries )
      if inport_entries else None
    )

    #---------------------------------------------------------------------
    # 4. Assemble tick and eval_combinational schedules
    #---------------------------------------------------------------------

    tick_steps = []
    if is_pure_rtl:
      tick_steps.extend( update_steps )
    if s.print_line_trace and hasattr( top, "line_trace" ):
      tick_steps.append( engine.make_py_step( top.print_line_trace ) )
    tick_steps.extend( ff_steps )
    tick_steps.extend( update_steps )
    if inport_step is not None:
      tick_steps.append( inport_step )

    eval_comb_steps = []
    if inport_step is not None:
      eval_comb_steps.append( inport_step )
    eval_comb_steps.extend( update_steps )

    engine.set_schedules( tick_steps, eval_comb_steps, update_steps, ff_steps )
    top._sim.is_pure_rtl  = is_pure_rtl
    top._sim.method_ports = method_ports

  #-----------------------------------------------------------------------
  # Tier 2: Cranelift JIT Compiled + Fused Schedules
  #-----------------------------------------------------------------------

  def _lower_net_to_ir( s, writer, readers, sig_map, builder ):
    entries = _lower_net_to_entries( writer, readers, sig_map )
    if entries is None:
      return None
    stmts = []
    for src_obj, src_lo, dst_obj, dst_lo, width, cval in entries:
      dslot = builder.intern_signal( dst_obj )
      if src_obj is None:
        if width <= 64:
          v = int( cval ) & ( ( 1 << width ) - 1 )
          if dst_lo == 0 and width == dst_obj.nbits and dst_obj.nbits <= 64:
            stmts.append( ( "ss", dslot, False, width, ( "c", v ) ) )
          else:
            stmts.append( ( "slc", dslot, dst_lo, width, ( "c", v ) ) )
        else:
          val   = int( cval ) & ( ( 1 << width ) - 1 )
          nw    = ( width + 63 ) // 64
          words = [
            ( val >> ( 64 * i ) ) & 0xffffffffffffffff
            for i in range( nw )
          ]
          stmts.append( ( "ncw", dslot, dst_lo, width, words ) )
      else:
        sslot = builder.intern_signal( src_obj )
        stmts.append( ( "ncs", dslot, dst_lo, sslot, src_lo, width ) )
    return stmts

  def _build_compiled_schedules( s, top, engine ):
    sig_map   = top._sim.signal_object_mapping
    net_specs = top._dag.rust_net_specs
    builder   = RustJitBuilder( top, sig_map )

    # Lower a list of blocks/nets to abstract tokens:
    #   ("ir", stmt_list, err_msg) | ("step", step_id) | ("hybrid_scc", ...)
    def _lower_blks_to_tokens( blks ):
      tokens = []
      for blk in blks:
        if isinstance( blk, _NetBlkPlaceholder ):
          writer, readers = net_specs[blk]
          if not readers:
            continue
          ir = s._lower_net_to_ir( writer, readers, sig_map, builder )
          if ir is not None:
            if ir:
              tokens.append( ( "ir", ir, "" ) )
          else:
            py_fn = _make_py_net_fallback( writer, readers, sig_map )
            tokens.append( ( "step", engine.make_py_step( py_fn ) ) )
        else:
          ir = builder.try_compile_block( blk, is_ff=False )
          if ir is not None:
            tokens.append( ( "ir", ir, "" ) )
          else:
            tokens.append( ( "step", engine.make_py_step( blk ) ) )
      return tokens

    # 1. Update schedule tokens
    update_tokens = []
    for item in top._sched.rust_schedule_items:
      if item[0] == "blk":
        update_tokens.extend( _lower_blks_to_tokens( [ item[1] ] ) )
      else:
        _, scc_blks, watch_vars, err_msg = item
        sub_tokens = _lower_blks_to_tokens( scc_blks )

        watch_bits = []
        watch_py   = []
        seen_ids   = set()
        for var in watch_vars:
          host, attr, lidx, live = _resolve_watch_target( var, sig_map )
          if not _collect_watch_bits( live, watch_bits, seen_ids ):
            has_clone = (
              issubclass( var._dsl.Type, Bits )
              or is_bitstruct_class( var._dsl.Type )
            )
            watch_py.append( ( host, attr, lidx, has_clone ) )

        if not watch_py and all( t[0] == "ir" for t in sub_tokens ):
          body_ir = []
          for t in sub_tokens:
            body_ir.extend( t[1] )
          w_slots = [ builder.intern_signal( b ) for b in watch_bits ]
          scc_ir  = [ ( "scc", w_slots, body_ir ) ]
          update_tokens.append( ( "ir", scc_ir, err_msg ) )
        else:
          update_tokens.append(
            ( "hybrid_scc", sub_tokens, watch_bits, watch_py, err_msg )
          )

    # 2. FF + FlipAll + Tracing tokens
    pre_ff_tokens = []
    if top.has_metadata( VcdGenerationPass.vcd_func ):
      pre_ff_tokens.append( (
        "step", engine.make_py_step( top.get_metadata( VcdGenerationPass.vcd_func ) )
      ) )
    if top.has_metadata( PrintTextWavePass.textwave_func ):
      tw_fn = top.get_metadata( PrintTextWavePass.textwave_func )
      pre_ff_tokens.append( ( "step", engine.make_py_step( tw_fn ) ) )
    if top.has_metadata( VerilogTBGenPass.vtbgen_hooks ):
      for hook in top.get_metadata( VerilogTBGenPass.vtbgen_hooks ):
        pre_ff_tokens.append( ( "step", engine.make_py_step( hook ) ) )

    ff_core_tokens = []
    for ff_blk in top._sched.schedule_ff:
      ir = builder.try_compile_block( ff_blk, is_ff=True )
      if ir is not None:
        ff_core_tokens.append( ( "ir", ir, "" ) )
      else:
        ff_core_tokens.append( ( "step", engine.make_py_step( ff_blk ) ) )

    flip_bits = []
    flip_py   = []
    seen_flip = set()
    for sig in top._sched.rust_flip_signals:
      live, _, _ = _resolve_live_signal( sig, sig_map )
      _collect_flip_leaves( live, flip_bits, flip_py, seen_flip )

    if flip_bits and not flip_py:
      flip_slots = [ builder.intern_signal( b ) for b in flip_bits ]
      ff_core_tokens.append( ( "ir", [ ( "flip", flip_slots ) ], "" ) )
    elif flip_bits or flip_py:
      ff_core_tokens.append(
        ( "step", engine.make_flip_step( flip_bits, flip_py ) )
      )

    method_ports = top.get_all_object_filter(
      lambda x: isinstance( x, MethodPort )
    )
    is_pure_rtl  = (
      len( method_ports ) == 0 and len( top.get_all_update_once() ) == 0
    )

    adv_step       = engine.make_advance_cycle_step()
    post_ff_tokens = []
    if ( method_ports
         and top.has_metadata( CLLineTracePass.clear_cl_trace_func ) ):
      cl_fn = top.get_metadata( CLLineTracePass.clear_cl_trace_func )
      post_ff_tokens.append( ( "step", engine.make_py_step( cl_fn ) ) )

    ff_tokens = (
      pre_ff_tokens
      + ff_core_tokens
      + [ ( "step", adv_step ) ]
      + post_ff_tokens
    )

    # 3. Top-level InPort identity check
    inport_entries = []
    for x in top._dsl.all_signals:
      if ( x.is_input_value_port()
           and x.is_top_level_signal()
           and x.get_host_component() is top ):
        container, key, is_list, expected = sig_map[x]
        msg = f"Please use @= to assign top level InPort top.{repr( x )[2:]}"
        if is_list:
          inport_entries.append( ( container, None, key, expected, msg ) )
        else:
          inport_entries.append( ( container, key, 0, expected, msg ) )

    inport_step = (
      engine.make_inport_check_step( inport_entries )
      if inport_entries else None
    )

    # 4. Assemble token streams & fuse maximal contiguous native runs
    has_trace = (
      ( s.print_line_trace and hasattr( top, "line_trace" ) )
      or bool( pre_ff_tokens )
      or bool( post_ff_tokens )
    )

    tick_tokens = []
    if is_pure_rtl:
      tick_tokens.extend( update_tokens )
    if s.print_line_trace and hasattr( top, "line_trace" ):
      lt_step = engine.make_py_step( top.print_line_trace )
      tick_tokens.append( ( "step", lt_step ) )
    if is_pure_rtl and not has_trace:
      # Defer `AdvanceCycle` to end of tick so `update + ff + flip +
      # update` fuse into one contiguous Cranelift kernel.
      tick_tokens.extend( ff_core_tokens )
      tick_tokens.extend( update_tokens )
      tick_tokens.append( ( "step", adv_step ) )
    else:
      tick_tokens.extend( ff_tokens )
      tick_tokens.extend( update_tokens )
    if inport_step is not None:
      tick_tokens.append( ( "step", inport_step ) )

    eval_tokens = []
    if inport_step is not None:
      eval_tokens.append( ( "step", inport_step ) )
    eval_tokens.extend( update_tokens )

    # Collect fused native segments across all 4 schedules for 1 compile
    seg_irs  = []
    seg_errs = []

    def _plan_stream( tokens ):
      plan    = []
      run_ir  = []
      run_err = ""

      def _flush():
        nonlocal run_ir, run_err
        if run_ir:
          sid = len( seg_irs )
          seg_irs.append( run_ir )
          seg_errs.append( run_err )
          plan.append( ( "seg", sid ) )
          run_ir  = []
          run_err = ""

      for tok in tokens:
        if tok[0] == "ir":
          # Flush at block boundary before exceeding 384 statements so
          # Cranelift stays linear-time without ever splitting a block's
          # local variables across two functions.
          if run_ir and len( run_ir ) + len( tok[1] ) > 384:
            _flush()
          run_ir.extend( tok[1] )
          if not run_err and tok[2]:
            run_err = tok[2]
        elif tok[0] == "step":
          _flush()
          plan.append( tok )
        elif tok[0] == "hybrid_scc":
          _flush()
          _, sub_toks, w_bits, w_py, em = tok
          sub_plan = _plan_stream( sub_toks )
          plan.append( ( "hybrid_scc", sub_plan, w_bits, w_py, em ) )
      _flush()
      return plan

    tick_plan = _plan_stream( tick_tokens )
    eval_plan = _plan_stream( eval_tokens )
    up_plan   = _plan_stream( update_tokens )
    ff_plan   = _plan_stream( ff_tokens )

    seg_step_ids = []
    if seg_irs:
      engine.set_signal_table( builder.signal_list )
      seg_step_ids = engine.compile_native_steps(
        seg_irs, builder.tables, seg_errs
      )

    def _materialize( plan ):
      out = []
      for item in plan:
        if item[0] == "seg":
          out.append( seg_step_ids[ item[1] ] )
        elif item[0] == "step":
          out.append( item[1] )
        elif item[0] == "hybrid_scc":
          _, sub_plan, w_bits, w_py, em = item
          sub_steps = _materialize( sub_plan )
          out.append( engine.make_scc_step( sub_steps, w_bits, w_py, em ) )
      return out

    tick_steps = _materialize( tick_plan )
    eval_steps = _materialize( eval_plan )
    up_steps   = _materialize( up_plan )
    ff_steps   = _materialize( ff_plan )

    engine.set_schedules( tick_steps, eval_steps, up_steps, ff_steps )
    top._sim.is_pure_rtl  = is_pure_rtl
    top._sim.method_ports = method_ports
    top._sim.rust_stats   = {
      "mode"            : "jit",
      "compiled_blocks" : len( builder.compiled_blks ),
      "python_blocks"   : len( builder.failed_blks ),
      "failed_reasons"  : {
        k.__name__: v for k, v in builder.failed_blks.items()
      },
      "signal_slots"    : len( builder.signal_list ),
      "tick_segments"   : len( tick_steps ),
      "jit_code_bytes"  : engine.jit_code_bytes(),
    }

  #-----------------------------------------------------------------------
  # Tier 2+: Split-Width SoA Arena + 128-bit SIMD Cranelift JIT Schedules
  #-----------------------------------------------------------------------

  def _entries_to_ir( s, entries, builder ):
    stmts = []
    for src_obj, src_lo, dst_obj, dst_lo, width, cval in entries:
      dslot = builder.intern_signal( dst_obj )
      if src_obj is None:
        if width <= 64:
          v = int( cval ) & ( ( 1 << width ) - 1 )
          if dst_lo == 0 and width == dst_obj.nbits and dst_obj.nbits <= 64:
            stmts.append( ( "ss", dslot, False, width, ( "c", v ) ) )
          else:
            stmts.append( ( "slc", dslot, dst_lo, width, ( "c", v ) ) )
        else:
          val   = int( cval ) & ( ( 1 << width ) - 1 )
          nw    = ( width + 63 ) // 64
          words = [
            ( val >> ( 64 * i ) ) & 0xffffffffffffffff
            for i in range( nw )
          ]
          stmts.append( ( "ncw", dslot, dst_lo, width, words ) )
      else:
        sslot = builder.intern_signal( src_obj )
        stmts.append( ( "ncs", dslot, dst_lo, sslot, src_lo, width ) )
    return stmts

  def _build_arena_compiled_schedules( s, top, engine ):
    sig_map   = top._sim.signal_object_mapping
    net_specs = top._dag.rust_net_specs
    builder   = RustJitBuilder( top, sig_map )

    # Collect flip leaves first so RustBlockIR knows FF signals
    flip_bits = []
    flip_py   = []
    seen_flip = set()
    for sig in top._sched.rust_flip_signals:
      live, _, _ = _resolve_live_signal( sig, sig_map )
      _collect_flip_leaves( live, flip_bits, flip_py, seen_flip )
    flip_ids = { id( b ) for b in flip_bits }

    has_py_blocks = False

    def _lower_blks_p1( blks ):
      nonlocal has_py_blocks
      toks = []
      for blk in blks:
        if isinstance( blk, _NetBlkPlaceholder ):
          writer, readers = net_specs[blk]
          if not readers:
            continue
          entries = _lower_net_to_entries( writer, readers, sig_map )
          if entries is not None:
            if entries:
              # Intern signals eagerly so ArenaLayout sees them
              for src_obj, _slo, dst_obj, _dlo, _w, _cv in entries:
                builder.intern_signal( dst_obj )
                if src_obj is not None:
                  builder.intern_signal( src_obj )
              toks.append( ( "net", entries ) )
          else:
            has_py_blocks = True
            py_fn = _make_py_net_fallback( writer, readers, sig_map )
            toks.append( ( "step", engine.make_py_step( py_fn ) ) )
        else:
          ir = builder.try_compile_block( blk, is_ff=False )
          if ir is not None:
            bir = RustBlockIR( blk, False, ir, builder.signal_list, flip_ids, tables=builder.tables )
            toks.append( ( "block_ir", bir ) )
          else:
            has_py_blocks = True
            toks.append( ( "step", engine.make_py_step( blk ) ) )
      return toks

    # 1. Phase 1: Compile update & FF blocks into RustBlockIR
    up_p1 = []
    for item in top._sched.rust_schedule_items:
      if item[0] == "blk":
        up_p1.extend( _lower_blks_p1( [ item[1] ] ) )
      else:
        _, scc_blks, watch_vars, err_msg = item
        sub_p1 = _lower_blks_p1( scc_blks )
        watch_bits = []
        watch_py   = []
        seen_ids   = set()
        for var in watch_vars:
          host, attr, lidx, live = _resolve_watch_target( var, sig_map )
          if not _collect_watch_bits( live, watch_bits, seen_ids ):
            has_clone = (
              issubclass( var._dsl.Type, Bits )
              or is_bitstruct_class( var._dsl.Type )
            )
            watch_py.append( ( host, attr, lidx, has_clone ) )
        if not watch_py and all( t[0] in ( "block_ir", "net" ) for t in sub_p1 ):
          for wb in watch_bits:
            builder.intern_signal( wb )
          up_p1.append( ( "native_scc", sub_p1, watch_bits, err_msg ) )
        else:
          has_py_blocks = True
          up_p1.append( ( "hybrid_scc", sub_p1, watch_bits, watch_py, err_msg ) )

    pre_ff_tokens = []
    if top.has_metadata( VcdGenerationPass.vcd_func ):
      pre_ff_tokens.append( (
        "step", engine.make_py_step( top.get_metadata( VcdGenerationPass.vcd_func ) )
      ) )
    if top.has_metadata( PrintTextWavePass.textwave_func ):
      tw_fn = top.get_metadata( PrintTextWavePass.textwave_func )
      pre_ff_tokens.append( ( "step", engine.make_py_step( tw_fn ) ) )
    if top.has_metadata( VerilogTBGenPass.vtbgen_hooks ):
      for hook in top.get_metadata( VerilogTBGenPass.vtbgen_hooks ):
        pre_ff_tokens.append( ( "step", engine.make_py_step( hook ) ) )

    ff_core_p1 = []
    for ff_blk in top._sched.schedule_ff:
      ir = builder.try_compile_block( ff_blk, is_ff=True )
      if ir is not None:
        bir = RustBlockIR( ff_blk, True, ir, builder.signal_list, flip_ids, tables=builder.tables )
        ff_core_p1.append( ( "block_ir", bir ) )
      else:
        has_py_blocks = True
        ff_core_p1.append( ( "step", engine.make_py_step( ff_blk ) ) )

    # Intern all flip_bits so wide_flip_slots are always valid
    for b in flip_bits:
      builder.intern_signal( b )

    # 2. Phase 2: Template-Guided Loop Rolling + Comb->FF Fusion + Arena Layout
    if s.enable_rolling:
      up_p2, comb_batches, bid = discover_rolled_batches(
        up_p1, is_ff=False, batch_counter_start=0, min_batch=4, top=top
      )
      ff_core_p2, ff_batches, _ = discover_rolled_batches(
        ff_core_p1, is_ff=True, batch_counter_start=bid, min_batch=4, top=top
      )
    else:
      up_p2, comb_batches = up_p1, []
      ff_core_p2, ff_batches = ff_core_p1, []

    # Protect top-level ports (including flattened BitStruct leaves) from Comb->FF fusion elision
    protected_ids = set()
    def _add_protected( obj ):
      if isinstance( obj, RsBits ):
        protected_ids.add( id( obj ) )
      elif hasattr( obj, "__dict__" ) and hasattr( obj.__class__, "__bitstruct_fields__" ):
        for fn in obj.__class__.__bitstruct_fields__:
          _add_protected( getattr( obj, fn ) )
    for sig in top._dsl.all_signals:
      if sig.is_top_level_signal() and sig.get_host_component() is top:
        live, _, _ = _resolve_live_signal( sig, sig_map )
        _add_protected( live )

    if s.enable_fusion and comb_batches and ff_batches:
      fused_pairs = find_fusable_comb_ff_pairs(
        up_p2, ff_core_p2, protected_ids=protected_ids
      )
    else:
      fused_pairs = []

    ff_to_fused   = { fb.batch_id: ( cb, mp ) for cb, fb, mp in fused_pairs }
    fused_comb_ids = { cb.batch_id for cb, _fb, _mp in fused_pairs }

    arena = RustArenaLayout( flip_bits, align64=s.enable_align64 )
    arena.plan_from_batches(
      ff_batches, comb_batches, fused_pairs, builder.signal_list, flip_bits
    )

    # 3. Phase 3: Emit Arena IR tokens
    def _emit_p2_tokens( p2_toks, fused_ff_mode=False, skip_comb_ids=None ):
      out = []
      for tok in p2_toks:
        k = tok[0]
        if k == "block_ir":
          out.append( ( "ir", tok[1].stmts, "" ) )
        elif k == "rolled":
          batch = tok[1]
          if skip_comb_ids and not batch.is_ff and batch.batch_id in skip_comb_ids:
            continue
          f_comb, f_map = (
            ff_to_fused.get( batch.batch_id, ( None, None ) )
            if ( fused_ff_mode and batch.is_ff ) else ( None, None )
          )
          rolled_st = lower_rolled_batch_ir(
            batch, arena, builder, fused_comb=f_comb, comb_to_ff_map=f_map
          )
          if rolled_st is not None:
            out.append( ( "ir", [ rolled_st ], "" ) )
          else:
            for b in batch.blocks:
              out.append( ( "ir", b.stmts, "" ) )
        elif k == "net":
          ir = s._entries_to_ir( tok[1], builder )
          if ir:
            out.append( ( "ir", ir, "" ) )
        elif k == "native_scc":
          _, sub_p1, watch_bits, em = tok
          sub_emitted = _emit_p2_tokens( sub_p1 )
          body_ir = []
          for st in sub_emitted:
            body_ir.extend( st[1] )
          w_slots = [ builder.intern_signal( b ) for b in watch_bits ]
          out.append( ( "ir", [ ( "scc", w_slots, body_ir ) ], em ) )
        elif k == "hybrid_scc":
          _, sub_p1, w_bits, w_py, em = tok
          sub_emitted = _emit_p2_tokens( sub_p1 )
          out.append( ( "hybrid_scc", sub_emitted, w_bits, w_py, em ) )
        else:
          out.append( tok )
      return out

    update_tokens  = _emit_p2_tokens( up_p2 )
    ff_core_tokens = _emit_p2_tokens( ff_core_p2, fused_ff_mode=False )

    wide_flip_slots = [
      builder.intern_signal( b ) for b in flip_bits if b.nbits > 64
    ]
    n_ff32 = len( arena.ff32_objs )
    n_ff64 = len( arena.ff64_objs )
    flip_ir_stmt = ( "flip_arena", n_ff32, n_ff64, wide_flip_slots )

    if flip_bits and not flip_py:
      ff_core_tokens.append( ( "ir", [ flip_ir_stmt ], "" ) )
    elif flip_bits or flip_py:
      ff_core_tokens.append(
        ( "step", engine.make_flip_step( flip_bits, flip_py ) )
      )

    method_ports = top.get_all_object_filter(
      lambda x: isinstance( x, MethodPort )
    )
    is_pure_rtl = (
      len( method_ports ) == 0 and len( top.get_all_update_once() ) == 0
    )

    adv_step       = engine.make_advance_cycle_step()
    post_ff_tokens = []
    if ( method_ports
         and top.has_metadata( CLLineTracePass.clear_cl_trace_func ) ):
      cl_fn = top.get_metadata( CLLineTracePass.clear_cl_trace_func )
      post_ff_tokens.append( ( "step", engine.make_py_step( cl_fn ) ) )

    ff_tokens = (
      pre_ff_tokens
      + ff_core_tokens
      + [ ( "step", adv_step ) ]
      + post_ff_tokens
    )

    # Top-level InPort identity check
    inport_entries = []
    for x in top._dsl.all_signals:
      if ( x.is_input_value_port()
           and x.is_top_level_signal()
           and x.get_host_component() is top ):
        container, key, is_list, expected = sig_map[x]
        msg = f"Please use @= to assign top level InPort top.{repr( x )[2:]}"
        if is_list:
          inport_entries.append( ( container, None, key, expected, msg ) )
        else:
          inport_entries.append( ( container, key, 0, expected, msg ) )

    inport_step = (
      engine.make_inport_check_step( inport_entries )
      if inport_entries else None
    )

    has_trace = (
      ( s.print_line_trace and hasattr( top, "line_trace" ) )
      or bool( pre_ff_tokens )
      or bool( post_ff_tokens )
    )

    tick_tokens = []
    if is_pure_rtl:
      tick_tokens.extend( update_tokens )
    if s.print_line_trace and hasattr( top, "line_trace" ):
      lt_step = engine.make_py_step( top.print_line_trace )
      tick_tokens.append( ( "step", lt_step ) )
    if is_pure_rtl and not has_trace:
      tick_tokens.extend( ff_core_tokens )
      tick_tokens.extend( update_tokens )
      tick_tokens.append( ( "step", adv_step ) )
    else:
      tick_tokens.extend( ff_tokens )
      tick_tokens.extend( update_tokens )
    if inport_step is not None:
      tick_tokens.append( ( "step", inport_step ) )

    eval_tokens = []
    if inport_step is not None:
      eval_tokens.append( ( "step", inport_step ) )
    eval_tokens.extend( update_tokens )

    # Plan Cranelift segments across all schedules (1 shared JITModule)
    seg_irs  = []
    seg_errs = []

    def _plan_stream( tokens ):
      plan    = []
      run_ir  = []
      run_err = ""

      def _flush():
        nonlocal run_ir, run_err
        if run_ir:
          sid = len( seg_irs )
          seg_irs.append( run_ir )
          seg_errs.append( run_err )
          plan.append( ( "seg", sid ) )
          run_ir  = []
          run_err = ""

      for tok in tokens:
        if tok[0] == "ir":
          if run_ir and len( run_ir ) + len( tok[1] ) > 384:
            _flush()
          run_ir.extend( tok[1] )
          if not run_err and tok[2]:
            run_err = tok[2]
        elif tok[0] == "step":
          _flush()
          plan.append( tok )
        elif tok[0] == "hybrid_scc":
          _flush()
          _, sub_toks, w_bits, w_py, em = tok
          sub_plan = _plan_stream( sub_toks )
          plan.append( ( "hybrid_scc", sub_plan, w_bits, w_py, em ) )
      _flush()
      return plan

    tick_plan = _plan_stream( tick_tokens )
    eval_plan = _plan_stream( eval_tokens )
    up_plan   = _plan_stream( update_tokens )
    ff_plan   = _plan_stream( ff_tokens )

    # 4. Fast Pure-RTL Arena Plan: Dirty-Inport Gating + Comb->FF Fusion +
    #    Dead Observer-Comb Elision + Fused Ping-Pong Batch Loop!
    fast_plan_sids = None
    batch_spec     = None
    ping_pong_safe = False

    if ( is_pure_rtl and not has_py_blocks and not has_trace and not flip_py
         and all( t[0] == "ir" for t in update_tokens )
         and all( t[0] == "ir" for t in ff_core_tokens ) ):
      all_uncond_ff = set()
      has_dyn_arr   = False
      def _tok_has_dyn_arr( tok ):
        if tok[0] == "block_ir":
          return bool( tok[1].has_dynamic_array )
        if tok[0] == "native_scc":
          return any( _tok_has_dyn_arr( st ) for st in tok[1] )
        return False
      for tok in ff_core_p2:
        if tok[0] == "block_ir":
          all_uncond_ff.update( tok[1].uncond_ff_write_ids )
          if tok[1].has_dynamic_array:
            has_dyn_arr = True
        elif tok[0] == "rolled":
          all_uncond_ff.update( tok[1].uncond_ff_write_ids )
      for tok in up_p2:
        if _tok_has_dyn_arr( tok ):
          has_dyn_arr = True

      # Also disqualify ping-pong if any lowered IR statement accesses a
      # <=64b FF through canonical `ptrs_arg` (NetCopySlice / SliceSetDyn).
      ff_narrow_slots = {
        builder._sig_to_slot[ id( b ) ]
        for b in flip_bits
        if b.nbits <= 64 and id( b ) in builder._sig_to_slot
      }
      def _uses_canonical_ff_ptr( stmts ):
        for st in stmts:
          if not isinstance( st, tuple ) or not st:
            continue
          tag = st[0]
          if tag == "nc":
            # ("nc", dst_slot, dst_lo, src_slot, src_lo, width, const_val)
            if st[1] in ff_narrow_slots or ( st[3] >= 0 and st[3] in ff_narrow_slots ):
              return True
          elif tag == "ssd":
            # ("ssd", slot, nb, width, lo_expr, val_expr)
            if st[1] in ff_narrow_slots:
              return True
          elif tag == "if":
            if _uses_canonical_ff_ptr( st[2] ) or _uses_canonical_ff_ptr( st[3] ):
              return True
          elif tag == "scc":
            if _uses_canonical_ff_ptr( st[1] ):
              return True
        return False

      has_wide_ff = len( wide_flip_slots ) > 0
      has_canon_ff = (
        any( _uses_canonical_ff_ptr( t[1] ) for t in update_tokens )
        or any( _uses_canonical_ff_ptr( t[1] ) for t in ff_core_tokens )
      )
      ping_pong_safe = (
        s.enable_ping_pong
        and not has_wide_ff
        and not has_dyn_arr
        and not has_canon_ff
        and ( n_ff32 > 0 or n_ff64 > 0 )
        and all( id( b ) in all_uncond_ff for b in flip_bits )
      )

      init_up_stmts = []
      init_err = ""
      for t in update_tokens:
        init_up_stmts.extend( t[1] )
        if not init_err and t[2]:
          init_err = t[2]

      if fused_pairs:
        ff_fused_toks = _emit_p2_tokens( ff_core_p2, fused_ff_mode=True )
        up_post_toks  = _emit_p2_tokens(
          up_p2, fused_ff_mode=False, skip_comb_ids=fused_comb_ids
        )
      else:
        ff_fused_toks = _emit_p2_tokens( ff_core_p2, fused_ff_mode=False )
        up_post_toks  = update_tokens

      ff_fused_stmts = []
      for t in ff_fused_toks:
        ff_fused_stmts.extend( t[1] )

      tick_ff_up_stmts = list( ff_fused_stmts )
      if flip_bits:
        tick_ff_up_stmts.append( flip_ir_stmt )
      for t in up_post_toks:
        tick_ff_up_stmts.extend( t[1] )

      if s.enable_observer_elision:
        obs_idxs = compute_observer_comb_indices( up_p2, ff_core_p2 )
      else:
        obs_idxs = set()

      ff_feeding_up_p2 = [
        tok for idx, tok in enumerate( up_p2 ) if idx not in obs_idxs
      ]
      ff_feeding_toks = _emit_p2_tokens(
        ff_feeding_up_p2, fused_ff_mode=False, skip_comb_ids=fused_comb_ids
      )
      ff_feeding_stmts = []
      for t in ff_feeding_toks:
        ff_feeding_stmts.extend( t[1] )

      # Always register fast_arena_plan (compile_arena_steps chunks large
      # unrolled IR into Vec<NativeArenaFn> so irregular/unrolled designs retain
      # epoch dirty-inport gating and single-update sim_tick_n batching).
      # Emit the single-function fused batch_loop when compact (<= 2048 stmts).
      init_sid = len( seg_irs )
      seg_irs.append( init_up_stmts )
      seg_errs.append( init_err )
      tick_sid = len( seg_irs )
      seg_irs.append( tick_ff_up_stmts )
      seg_errs.append( init_err )
      fast_plan_sids = ( init_sid, tick_sid, init_err )
      if ( len( init_up_stmts ) <= 2048
           and len( tick_ff_up_stmts ) <= 2048 ):
        batch_spec = (
          ff_fused_stmts,
          ff_feeding_stmts,
          init_up_stmts,
          ping_pong_safe,
          n_ff32,
          n_ff64,
          wide_flip_slots,
        )

    # 5. Attach Split-Width SoA Arenas & Compile in ONE Cranelift Module!
    seg_step_ids = []
    if seg_irs or batch_spec is not None:
      engine.set_arena_layout(
        arena.ff32_objs,
        arena.comb32_objs,
        arena.ff64_objs,
        arena.comb64_objs,
        builder.signal_list,
      )
      seg_step_ids = engine.compile_arena_steps(
        seg_irs, builder.tables, builder.table_is_u32, seg_errs, batch_spec
      )

    def _materialize( plan ):
      out = []
      for item in plan:
        if item[0] == "seg":
          out.append( seg_step_ids[ item[1] ] )
        elif item[0] == "step":
          out.append( item[1] )
        elif item[0] == "hybrid_scc":
          _, sub_plan, w_bits, w_py, em = item
          sub_steps = _materialize( sub_plan )
          out.append( engine.make_scc_step( sub_steps, w_bits, w_py, em ) )
      return out

    tick_steps = _materialize( tick_plan )
    eval_steps = _materialize( eval_plan )
    up_steps   = _materialize( up_plan )
    ff_steps   = _materialize( ff_plan )

    engine.set_schedules( tick_steps, eval_steps, up_steps, ff_steps )
    if fast_plan_sids is not None:
      init_sid, tick_sid, init_err = fast_plan_sids
      engine.set_fast_arena_plan(
        seg_step_ids[init_sid],
        seg_step_ids[tick_sid],
        inport_step,
        init_err,
      )

    top._sim.is_pure_rtl  = is_pure_rtl
    top._sim.method_ports = method_ports
    top._sim.rust_stats   = {
      "mode"            : "jit-arena",
      "compiled_blocks" : len( builder.compiled_blks ),
      "python_blocks"   : len( builder.failed_blks ),
      "failed_reasons"  : {
        k.__name__: v for k, v in builder.failed_blks.items()
      },
      "signal_slots"    : len( builder.signal_list ),
      "tick_segments"   : len( tick_steps ),
      "rolled_batches"  : len( comb_batches ) + len( ff_batches ),
      "fused_pairs"     : len( fused_pairs ),
      "ping_pong_safe"  : ping_pong_safe,
      "jit_code_bytes"  : engine.jit_code_bytes(),
    }

  def _bind_sim_methods( s, top, engine ):
    top.sim_tick   = engine.run_tick
    top.sim_tick_n = engine.run_tick_n

    if top._sim.is_pure_rtl:
      top.sim_eval_combinational = engine.run_eval_comb
    else:
      mports = list( top._sim.method_ports )
      def sim_eval_combinational():
        name = f"top{repr( mports[0] )[1:]}" if mports else "update_once"
        raise NotImplementedError(
          f"top is not a pure RTL design. {name} is a method port."
        )
      top.sim_eval_combinational = sim_eval_combinational

    print_line_trace = s.print_line_trace and hasattr( top, "line_trace" )
    active_high      = s.reset_active_high

    def sim_reset():
      if print_line_trace:
        print()
      # Cycle 0
      top.reset @= b1( active_high )
      engine.run_update()

      engine.run_ff()
      # Cycle 1
      engine.run_update()
      if print_line_trace:
        print( f"{engine.cycle_count():3}r {top.line_trace()}" )

      engine.run_ff()
      # Cycle 2
      engine.run_update()
      if print_line_trace:
        print( f"{engine.cycle_count():3}r {top.line_trace()}" )

      engine.run_ff()
      # Cycle 3
      top.reset @= b1( not active_high )
      engine.run_update()

    top.sim_reset = sim_reset
