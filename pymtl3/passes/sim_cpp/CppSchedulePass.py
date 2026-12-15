"""
========================================================================
CppSchedulePass.py
========================================================================
C++-accelerated DAG net generation and Kosaraju SCC scheduling pass.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import re

from pymtl3.datatypes import Bits, is_bitstruct_class
from pymtl3.datatypes._cpp_ext import load_cpp_ext
from pymtl3.dsl.Connectable import Const
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.passes.BasePass import BasePass, PassMetadata
from pymtl3.passes.errors import PassOrderError
from pymtl3.passes.sim.GenDAGPass import GenDAGPass


class _NetBlkPlaceholder:
  """Lightweight DAG node representing a wire net (avoids Python exec/compile)."""
  __slots__ = ("__name__", "writer", "readers")

  def __init__(self, name, writer, readers):
    self.__name__ = name
    self.writer = writer
    self.readers = readers


class CppGenDAGPass(GenDAGPass):
  """GenDAGPass variant that records structured net specs for native C++ execution
  instead of compiling Python bytecode for every wire net."""

  def _generate_net_blocks(self, top):
    top._dag.genblks = set()
    top._dag.genblk_hostobj = {}
    top._dag.genblk_reads = {}
    top._dag.genblk_writes = {}
    top._dag.cpp_net_specs = {}

    for writer, signals in top.get_all_value_nets():
      if len(signals) == 1:
        continue

      all_readers = [x for x in signals if x is not writer]
      all_fanout = len(all_readers)

      readers = []
      if isinstance(writer, Const) or writer.is_top_level_signal():
        for x in all_readers:
          if not x.is_top_level_signal():
            readers.append(x)
      else:
        residence = None
        for x in all_readers:
          if x.is_top_level_signal():
            if residence is None:
              residence = x
              readers.append(x)
          else:
            readers.append(x)

      fanout = len(readers)
      genblk_name = (
          f"{writer!r}__{all_fanout}_{fanout}"
          .replace(" ", "")
          .replace(".", "_")
          .replace(":", "_")
          .replace("[", "_")
          .replace("]", "_")
          .replace("(", "_")
          .replace(")", "_")
          .replace(",", "_")
      )

      blk = _NetBlkPlaceholder(genblk_name, writer, readers)
      top._dag.genblks.add(blk)
      top._dag.cpp_net_specs[blk] = (writer, readers)
      if writer.is_signal():
        top._dag.genblk_reads[blk] = [writer]
      top._dag.genblk_writes[blk] = all_readers

    top._dag.final_upblks = top.get_all_update_blocks() | top._dag.genblks


_NAT_RE = re.compile(r"(\d+)")


def _natural_key(text: str):
  """Split digits into ints so 'elems[2]' sorts before 'elems[10]'."""
  parts = _NAT_RE.split(text)
  return tuple(int(p) if p.isdigit() else p for p in parts)


class CppSchedulePass(BasePass):
  """Uses C++ Kosaraju SCC + topological sort + intra-SCC BFS to build
  a structured schedule consumed by CppPrepareSimPass."""

  def __call__(self, top):
    if not hasattr(top._dag, "all_constraints"):
      raise PassOrderError("all_constraints")
    if hasattr(top, "_sched"):
      raise Exception("Some schedule pass has already been applied!")

    top._sched = PassMetadata()
    self.schedule_intra_cycle(top)
    self.schedule_ff(top)
    self.schedule_posedge_flip(top)

  def schedule_intra_cycle(self, top):
    cpp_ext = load_cpp_ext()

    V_set = top._dag.final_upblks - top.get_all_update_ff()

    def _blk_sort_key(blk):
      if blk in getattr(top._dag, "cpp_net_specs", {}):
        return (1, "", (), _natural_key(getattr(blk, "__name__", "")))
      try:
        host = repr(top.get_update_block_host_component(blk))
      except Exception:
        host = ""
      # Group blocks with identical Python code objects consecutively in
      # natural array index order (elems[0], elems[1], ..., elems[999])
      # to maximize Template-Guided Loop Rolling and affine arena locality.
      code = getattr(blk, "__code__", None)
      code_key = (code.co_filename, code.co_firstlineno, code.co_name) if code else ("", 0, getattr(blk, "__name__", ""))
      return (0, getattr(blk, "__name__", ""), code_key, _natural_key(host))

    nodes = sorted(V_set, key=_blk_sort_key)
    node_to_id = {v: i for i, v in enumerate(nodes)}
    node_names = [getattr(v, "__name__", str(i)) for i, v in enumerate(nodes)]

    edges = []
    edge_set = set()
    for (u, v) in top._dag.all_constraints:
      if u in node_to_id and v in node_to_id:
        e = (node_to_id[u], node_to_id[v])
        if e not in edge_set:
          edge_set.add(e)
          edges.append(e)
    edges.sort()

    # Run C++ Kosaraju SCC + condensation topo sort + intra-SCC BFS
    scc_plan = cpp_ext.schedule_sccs(len(nodes), edges, node_names)

    constraint_objs = top._dag.constraint_objs
    onces = top.get_all_update_once()
    net_specs = getattr(top._dag, "cpp_net_specs", {})

    cpp_update_ir = []
    # Also keep a flat update_schedule attribute for compatibility with tracing passes
    top._sched.update_schedule = []

    for is_scc, id_list in scc_plan:
      if not is_scc:
        blk = nodes[id_list[0]]
        if blk in net_specs:
          writer, readers = net_specs[blk]
          if readers:  # Skip empty consolidated nets (zero runtime overhead!)
            cpp_update_ir.append(("net", blk, writer, readers))
        else:
          cpp_update_ir.append(("blk", blk))
        top._sched.update_schedule.append(blk)
      else:
        scc_blks = [nodes[i] for i in id_list]
        scc_set = set(scc_blks)

        for x in scc_blks:
          if x in onces:
            raise UpblkCyclicError(
                "update_once blocks are not allowed to appear in a cycle. \n - "
                + "\n - ".join([
                    f"{y.__name__} ({'@update_once' if y in onces else '@update'} "
                    f"in 'top.{repr(top.get_update_block_host_component(y))[2:]}')"
                    for y in scc_blks
                ])
            )

        variables = set()
        for (u, v) in top._dag.all_constraints:
          if u in scc_set and v in scc_set:
            variables.update(constraint_objs[(u, v)])

        if len(variables) == 0:
          raise UpblkCyclicError(
              "There is a cyclic dependency without involving variables."
              "Probably a loop that involves blocks that should be update_once:\n{}"
              .format(", ".join([x.__name__ for x in scc_blks]))
          )

        # Normalize watched variables (promote slices of Bits to top-level signal)
        final_variables = set()
        for x in sorted(variables, key=repr):
          w = x.get_top_level_signal()
          if w is x:
            final_variables.add(x)
            continue
          if issubclass(w._dsl.Type, Bits):
            final_variables.add(w)
          elif is_bitstruct_class(w._dsl.Type):
            if w not in final_variables:
              final_variables.add(x)
          else:
            final_variables.add(x)

        sub_ir = []
        for blk in scc_blks:
          if blk in net_specs:
            writer, readers = net_specs[blk]
            if readers:
              sub_ir.append(("net", blk, writer, readers))
          else:
            sub_ir.append(("blk", blk))

        err_msg = (
            "Combinational loop detected at runtime in {"
            + ", ".join([x.__name__ for x in scc_blks])
            + "} after 100 iters!"
        )
        cpp_update_ir.append(("scc", sub_ir, sorted(final_variables, key=repr), err_msg))
        top._sched.update_schedule.append(scc_blks[0])

    top._sched.cpp_update_ir = cpp_update_ir

  def schedule_ff(self, top):
    def _ff_key(blk):
      try:
        host = repr(top.get_update_block_host_component(blk))
      except Exception:
        host = ""
      code = getattr(blk, "__code__", None)
      code_key = (code.co_filename, code.co_firstlineno, code.co_name) if code else ("", 0, getattr(blk, "__name__", ""))
      return (getattr(blk, "__name__", ""), code_key, _natural_key(host))
    top._sched.schedule_ff = sorted(top.get_all_update_ff(), key=_ff_key)

  def schedule_posedge_flip(self, top):
    top._sched.cpp_double_buffer_signals = sorted(
        (x for x in top._dsl.all_signals if x._dsl.needs_double_buffer),
        key=repr,
    )
    top._sched.schedule_posedge_flip = []
