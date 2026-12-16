"""
==========================================================================
RustSchedulePass.py
==========================================================================
Rust-accelerated DAG net generation (`RustGenDAGPass`) and Kosaraju SCC
scheduling (`RustSchedulePass`) for PyMTL3.

`RustGenDAGPass` avoids compiling Python functions for wire nets by
recording structured net specs for `RustSimEngine`'s native `NetCopy`.
`RustSchedulePass` runs Kosaraju SCC, condensation-DAG topological sort,
and intra-SCC BFS heuristic ordering in Rust via `pymtl3._rust`.

Author : Yanghui Ou, Moyang Wang
  Date : Dec 11, 2026; Dec 15, 2026
"""
import os
import re

from pymtl3 import _rust
from pymtl3.datatypes import Bits, is_bitstruct_class
from pymtl3.dsl.Connectable import Const
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.passes.BasePass import BasePass, PassMetadata
from pymtl3.passes.errors import PassOrderError
from pymtl3.passes.sim.GenDAGPass import GenDAGPass
from pymtl3.passes.sim.SimpleSchedulePass import dump_dag

#-------------------------------------------------------------------------
# _NetBlkPlaceholder
#-------------------------------------------------------------------------
# Lightweight DAG node representing a wire net so constraint analysis in
# `GenDAGPass` works unchanged without compiling Python bytecode per net.

class _NetBlkPlaceholder:
  __slots__ = ( "__name__", "writer", "readers" )

  def __init__( s, name, writer, readers ):
    s.__name__ = name
    s.writer   = writer
    s.readers  = readers

_IDX_STRIP_RE  = re.compile( r'\[\d+\]' )
_LAMBDA_IDX_RE = re.compile( r'_\d+(?=_)' )


def _template_kahn_order( scc_groups, edges, nodes, top, net_specs ):
  """Reorder condensation SCC DAG vertices via Template-Grouped Kahn's
  algorithm: flush ready wire-net nodes first so all homogeneous instances
  across replicated submodules/cores become ready simultaneously, then emit
  the largest ready `(code_key, role_path)` bucket consecutively in natural
  instance order. 100% topologically sound (only emits indeg==0 nodes)."""
  n_sccs = len( scc_groups )
  if n_sccs <= 1:
    return scc_groups

  node_to_scc = {}
  for cid, grp in enumerate( scc_groups ):
    for nid in grp:
      node_to_scc[nid] = cid

  adj = [ set() for _ in range( n_sccs ) ]
  indeg = [ 0 ] * n_sccs
  for u, v in edges:
    cu = node_to_scc[u]
    cv = node_to_scc[v]
    if cu != cv and cv not in adj[cu]:
      adj[cu].add( cv )
      indeg[cv] += 1

  role_of = []
  nat_of  = []
  for cid, grp in enumerate( scc_groups ):
    if len( grp ) > 1:
      role_of.append( ( 0, "scc", "" ) )
      nat_of.append( ( cid, ) )
    else:
      blk = nodes[grp[0]]
      if blk in net_specs:
        role_of.append( ( 0, "net", "" ) )
        nat_of.append( _natural_key( getattr( blk, "__name__", "" ) ) )
      else:
        try:
          host = repr( top.get_update_block_host_component( blk ) )
        except Exception:
          host = ""
        bname = getattr( blk, "__name__", "" )
        if bname.startswith( "_lambda__" ):
          ck = f"_lambda__:{_LAMBDA_IDX_RE.sub( '_*', bname )}"
          rpath = _IDX_STRIP_RE.sub( "[*]", host )
          role_of.append( ( 1, ck, rpath ) )
          nat_of.append( ( _natural_key( host ), _natural_key( bname ) ) )
        else:
          code_obj = getattr( blk, "__code__", None )
          ck = (
            f"{code_obj.co_filename}:{code_obj.co_firstlineno}:{bname}"
            if code_obj is not None else bname
          )
          rpath = _IDX_STRIP_RE.sub( "[*]", host )
          role_of.append( ( 1, ck, rpath ) )
          nat_of.append( ( _natural_key( host ), _natural_key( bname ) ) )

  buckets = {}
  for cid in range( n_sccs ):
    if indeg[cid] == 0:
      r = role_of[cid]
      buckets.setdefault( r, [] ).append( cid )

  ordered = []
  net_key = ( 0, "net", "" )
  scc_key = ( 0, "scc", "" )
  while buckets:
    if net_key in buckets:
      chosen = net_key
    elif scc_key in buckets:
      chosen = scc_key
    else:
      # Pick the largest ready homogeneous template bucket (tie-break deterministically)
      chosen = max( buckets.keys(), key=lambda r: ( len( buckets[r] ), -buckets[r][0] ) )
    cids = buckets.pop( chosen )
    cids.sort( key=lambda c: nat_of[c] )
    for cid in cids:
      ordered.append( scc_groups[cid] )
      for nxt in adj[cid]:
        indeg[nxt] -= 1
        if indeg[nxt] == 0:
          rn = role_of[nxt]
          buckets.setdefault( rn, [] ).append( nxt )

  assert len( ordered ) == n_sccs, "Condensation DAG cycle detected"
  return ordered


#-------------------------------------------------------------------------
# RustGenDAGPass
#-------------------------------------------------------------------------

class RustGenDAGPass( GenDAGPass ):

  def _generate_net_blocks( s, top ):
    top._dag.genblks        = set()
    top._dag.genblk_hostobj = {}
    top._dag.genblk_reads   = {}
    top._dag.genblk_writes  = {}
    top._dag.rust_net_specs = {}

    for writer, signals in top.get_all_value_nets():
      if len( signals ) == 1:
        continue

      all_readers = [ x for x in signals if x is not writer ]
      all_fanout  = len( all_readers )

      readers = []
      if isinstance( writer, Const ) or writer.is_top_level_signal():
        for x in all_readers:
          if not x.is_top_level_signal():
            readers.append( x )
      else:
        residence = None
        for x in all_readers:
          if x.is_top_level_signal():
            if residence is None:
              residence = x
              readers.append( x )
          else:
            readers.append( x )

      fanout = len( readers )
      genblk_name = (
        f"{writer!r}__{all_fanout}_{fanout}"
        .replace( " ", "" ).replace( ".", "_" ).replace( ":", "_" )
        .replace( "[", "_" ).replace( "]", "_" )
        .replace( "(", "_" ).replace( ")", "_" ).replace( ",", "_" )
      )

      blk = _NetBlkPlaceholder( genblk_name, writer, readers )
      top._dag.genblks.add( blk )
      top._dag.rust_net_specs[blk] = ( writer, readers )
      if writer.is_signal():
        top._dag.genblk_reads[blk] = [ writer ]
      top._dag.genblk_writes[blk] = all_readers

    top._dag.final_upblks = top.get_all_update_blocks() | top._dag.genblks

#-------------------------------------------------------------------------
# RustSchedulePass
#-------------------------------------------------------------------------

_NAT_RE = re.compile( r"(\d+)" )

def _natural_key( text ):
  parts = _NAT_RE.split( text )
  return tuple( int( p ) if p.isdigit() else p for p in parts )

class RustSchedulePass( BasePass ):

  def __call__( s, top ):
    if not hasattr( top._dag, "all_constraints" ):
      raise PassOrderError( "all_constraints" )

    if hasattr( top, "_sched" ):
      raise Exception( "Some schedule pass has already been applied!" )

    top._sched = PassMetadata()
    s._schedule_intra_cycle( top )
    s._schedule_ff_and_flips( top )

  def _schedule_intra_cycle( s, top ):
    V         = top._dag.final_upblks - top.get_all_update_ff()
    net_specs = top._dag.rust_net_specs

    def _blk_sort_key( blk ):
      if blk in net_specs:
        return ( 1, "", (), blk.__name__ )
      try:
        host = repr( top.get_update_block_host_component( blk ) )
      except Exception:
        host = ""
      code_obj = getattr( blk, "__code__", None )
      code_key = (
        f"{code_obj.co_filename}:{code_obj.co_firstlineno}:{blk.__name__}"
        if code_obj is not None else blk.__name__
      )
      return ( 0, code_key, _natural_key( host ), blk.__name__ )

    # Deterministic natural-order template-grouped nodes for Rust Kosaraju
    nodes      = sorted( V, key=_blk_sort_key )
    node_to_id = { blk: i for i, blk in enumerate( nodes ) }
    node_names = []
    for blk in nodes:
      if blk in net_specs:
        node_names.append( blk.__name__ )
      else:
        try:
          host = repr( top.get_update_block_host_component( blk ) )
        except Exception:
          host = ""
        node_names.append( f"{host}.{blk.__name__}" )

    E     = set()
    edges = []
    for (u, v) in top._dag.all_constraints:
      if u in node_to_id and v in node_to_id:
        if ( u, v ) not in E:
          E.add( ( u, v ) )
          edges.append( ( node_to_id[u], node_to_id[v] ) )
    edges.sort()

    if "MAMBA_DAG" in os.environ:
      dump_dag( top, V, E )

    scc_groups = _rust.schedule_sccs( len( nodes ), edges, node_names )
    scc_groups = _template_kahn_order( scc_groups, edges, nodes, top, net_specs )

    constraint_objs = top._dag.constraint_objs
    onces           = top.get_all_update_once()
    items           = []

    for group in scc_groups:
      if len( group ) == 1:
        items.append( ( "blk", nodes[group[0]] ) )
        continue

      scc_blks = [ nodes[idx] for idx in group ]
      scc_set  = set( scc_blks )

      # Reject @update_once inside a cycle (matches DynamicSchedulePass)
      for blk in scc_blks:
        if blk in onces:
          raise UpblkCyclicError(
            "update_once blocks are not allowed to appear in a cycle. \n - "
            + "\n - ".join([
              f"{y.__name__} ({'@update_once' if y in onces else '@update'} "
              f"in 'top.{repr( top.get_update_block_host_component( y ) )[2:]}')"
              for y in scc_blks
            ])
          )

      # Collect intra-SCC signals that trigger convergence checks
      variables = set()
      for (u, v) in E:
        if u in scc_set and v in scc_set:
          variables.update( constraint_objs[( u, v )] )

      if len( variables ) == 0:
        raise UpblkCyclicError(
          "There is a cyclic dependency without involving variables."
          "Probably a loop that involves blocks that should be update_once:\n{}"
          .format( ", ".join([ x.__name__ for x in scc_blks ]) )
        )

      # Normalize watched signals (matches DynamicSchedulePass)
      final_vars = set()
      for x in sorted( variables, key=repr ):
        w = x.get_top_level_signal()
        if w is x:
          final_vars.add( x )
        elif issubclass( w._dsl.Type, Bits ):
          if w not in final_vars:
            final_vars.add( w )
        elif is_bitstruct_class( w._dsl.Type ):
          if w not in final_vars:
            final_vars.add( x )
        else:
          final_vars.add( x )

      err_msg = (
        "Combinational loop detected at runtime in {"
        + ", ".join([ x.__name__ for x in scc_blks ])
        + "} after 100 iters!"
      )
      watched = sorted( final_vars, key=repr )
      items.append( ( "scc", scc_blks, watched, err_msg ) )

    top._sched.rust_schedule_items = items
    top._sched.update_schedule     = []

  def _schedule_ff_and_flips( s, top ):
    def _ff_sort_key( blk ):
      try:
        host = repr( top.get_update_block_host_component( blk ) )
      except Exception:
        host = ""
      code_obj = getattr( blk, "__code__", None )
      code_key = (
        f"{code_obj.co_filename}:{code_obj.co_firstlineno}:{blk.__name__}"
        if code_obj is not None else blk.__name__
      )
      rpath = _IDX_STRIP_RE.sub( "[*]", host )
      return ( code_key, rpath, _natural_key( host ), blk.__name__ )

    top._sched.schedule_ff           = sorted(
      top.get_all_update_ff(), key=_ff_sort_key
    )
    top._sched.schedule_posedge_flip = []
    top._sched.rust_flip_signals     = [
      x for x in top._dsl.all_signals if x._dsl.needs_double_buffer
    ]
