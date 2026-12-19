"""
========================================================================
CppPrepareSimPass.py
========================================================================
Prepares a PyMTL3 model for simulation using the C++17 CppSimEngine
(and optionally compiles eligible RTL blocks + fused native segments to
native machine code via CppCodegen).

Author : Moyang Wang
  Date : Dec 15, 2026
"""
from linecache import cache as line_cache

from pymtl3.datatypes import Bits, b1, is_bitstruct_inst
from pymtl3.datatypes._cpp_ext import load_cpp_ext
from pymtl3.datatypes.bitstructs import get_bitstruct_inst_all_classes
from pymtl3.dsl.Connectable import Const, MethodPort
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.extra.pypy import custom_exec
from pymtl3.passes.backends.verilog import VerilogTBGenPass
from pymtl3.passes.BasePass import PassMetadata
from pymtl3.passes.errors import PassOrderError
from pymtl3.passes.sim.PrepareSimPass import PrepareSimPass
from pymtl3.passes.tracing.CLLineTracePass import CLLineTracePass
from pymtl3.passes.tracing.PrintTextWavePass import PrintTextWavePass
from pymtl3.passes.tracing.VcdGenerationPass import VcdGenerationPass

from .CppArenaOpt import (
    ArenaLayout,
    compute_observer_comb_indices,
    decycle_and_group_sccs,
    discover_rolled_batches,
    find_fusable_comb_ff_pairs,
)
from .CppCodegen import CppKernelBuilder, UnsupportedRTL, _flatten_bitstruct_leaves


def _resolve_live_signal(sig, signal_object_mapping):
  """Resolve a DSL Signal (top-level, BitStruct field, or Bits slice) to
  (live_obj, lo, hi) after lock_in_simulation()."""
  chain = []
  cur = sig
  while not cur.is_top_level_signal():
    chain.append(cur)
    cur = cur.get_parent_object()

  live = signal_object_mapping[cur][-1]
  lo = None
  hi = None

  for step in reversed(chain):
    sl = step._dsl.slice
    if sl is not None:
      if lo is None:
        lo, hi = sl.start, sl.stop
      else:
        lo, hi = lo + sl.start, lo + sl.stop
    else:
      live = getattr(live, step._dsl._my_name)
      if step._dsl._my_indices:
        for idx in step._dsl._my_indices:
          live = live[idx]

  return live, lo, hi


def _compile_fallback_net_blk(top, writer, readers, blk_name):
  """Lazily compile a Python net-copy function for non-Bits/non-BitStruct nets."""
  fanout = len(readers)
  wr_lca = writer.get_host_component()
  rd_lcas = [x.get_host_component() for x in readers]

  mindep = min(
      wr_lca.get_component_level(),
      min(x.get_component_level() for x in rd_lcas),
  )
  for _ in range(mindep, wr_lca.get_component_level()):
    wr_lca = wr_lca.get_parent_object()
  for i, x in enumerate(rd_lcas):
    for _ in range(mindep, x.get_component_level()):
      x = x.get_parent_object()
    rd_lcas[i] = x

  while wr_lca is not top:
    if all(x is wr_lca for x in rd_lcas):
      break
    wr_lca = wr_lca.get_parent_object()
    for i in range(fanout):
      rd_lcas[i] = rd_lcas[i].get_parent_object()

  lca_len = len(repr(wr_lca))
  _globals = {"s": wr_lca}
  if isinstance(writer, Const) and type(writer._dsl.const) is not int:
    for t in get_bitstruct_inst_all_classes(writer._dsl.const):
      _globals[t.__name__] = t
    wstr = repr(writer)
  else:
    wstr = f"s.{repr(writer)[lca_len + 1:]}"

  rstrs = [f"s.{repr(x)[lca_len + 1:]}" for x in readers]
  gen_src = "def {}():\n  x = {}\n  {}".format(
      blk_name, wstr, "\n  ".join(f"{r} @= x" for r in rstrs)
  )
  _locals = {}
  fname = f"Net (writer is {writer!r})"
  custom_exec(compile(gen_src, filename=fname, mode="exec"), _globals, _locals)
  line_cache[fname] = (len(gen_src), None, gen_src.splitlines(), fname)
  return list(_locals.values())[0]


def _extract_native_net_copies(writer, readers, signal_object_mapping, CppBitsCls):
  """Try to lower a net (writer -> readers) into native C++ NetCopy items:
  list of (src_bits_or_None, src_lo_or_const, dst_bits, dst_lo, width).
  Returns None if any endpoint is not a CppBits / BitStruct of CppBits."""
  items = []

  if isinstance(writer, Const):
    cval = writer._dsl.const
    if isinstance(cval, (int, bool)):
      for r in readers:
        rlive, rlo, rhi = _resolve_live_signal(r, signal_object_mapping)
        if not isinstance(rlive, CppBitsCls):
          return None
        dlo = 0 if rlo is None else rlo
        width = rlive.nbits if rlo is None else (rhi - rlo)
        items.append((None, int(cval), rlive, dlo, width))
      return items
    elif isinstance(cval, CppBitsCls):
      for r in readers:
        rlive, rlo, rhi = _resolve_live_signal(r, signal_object_mapping)
        if not isinstance(rlive, CppBitsCls):
          return None
        dlo = 0 if rlo is None else rlo
        width = rlive.nbits if rlo is None else (rhi - rlo)
        if width != cval.nbits:
          return None
        items.append((None, cval.uint(), rlive, dlo, width))
      return items
    elif is_bitstruct_inst(cval):
      try:
        src_leaves = _flatten_bitstruct_leaves(cval, CppBitsCls)
      except UnsupportedRTL:
        return None
      for r in readers:
        rlive, rlo, _rhi = _resolve_live_signal(r, signal_object_mapping)
        if rlo is not None or not is_bitstruct_inst(rlive):
          return None
        try:
          dst_leaves = _flatten_bitstruct_leaves(rlive, CppBitsCls)
        except UnsupportedRTL:
          return None
        if len(src_leaves) != len(dst_leaves):
          return None
        for slf, dlf in zip(src_leaves, dst_leaves):
          items.append((None, slf.uint(), dlf, 0, dlf.nbits))
      return items
    return None

  # Signal writer
  wlive, wlo, whi = _resolve_live_signal(writer, signal_object_mapping)

  if isinstance(wlive, CppBitsCls):
    slo = 0 if wlo is None else wlo
    swidth = wlive.nbits if wlo is None else (whi - wlo)
    for r in readers:
      rlive, rlo, rhi = _resolve_live_signal(r, signal_object_mapping)
      if not isinstance(rlive, CppBitsCls):
        return None
      dlo = 0 if rlo is None else rlo
      dwidth = rlive.nbits if rlo is None else (rhi - rlo)
      if swidth != dwidth:
        return None
      if wlive is rlive and slo == dlo:
        continue
      items.append((wlive, slo, rlive, dlo, swidth))
    return items

  if is_bitstruct_inst(wlive) and wlo is None:
    try:
      src_leaves = _flatten_bitstruct_leaves(wlive, CppBitsCls)
    except UnsupportedRTL:
      return None
    for r in readers:
      rlive, rlo, _rhi = _resolve_live_signal(r, signal_object_mapping)
      if rlo is not None or not is_bitstruct_inst(rlive):
        return None
      try:
        dst_leaves = _flatten_bitstruct_leaves(rlive, CppBitsCls)
      except UnsupportedRTL:
        return None
      if len(src_leaves) != len(dst_leaves):
        return None
      for slf, dlf in zip(src_leaves, dst_leaves):
        if slf is not dlf:
          items.append((slf, 0, dlf, 0, dlf.nbits))
    return items

  return None


class CppPrepareSimPass(PrepareSimPass):
  """Wires the C++17 CppSimEngine onto `top`.

  Parameters:
    print_line_trace: print line_trace() each cycle
    reset_active_high: reset polarity for sim_reset()
    compile_rtl: if True, compiles eligible @update/@update_ff blocks and fuses
                 contiguous native segments into a cached C++17 shared library.
    cache_dir: optional directory for compiled .so cache
  """

  def __init__(self, print_line_trace=True, reset_active_high=True,
               compile_rtl=False, cache_dir=None,
               enable_rolling=True, enable_fusion=True,
               enable_observer_elision=True, enable_ping_pong=True,
               enable_align64=True):
    super().__init__(print_line_trace=print_line_trace,
                     reset_active_high=reset_active_high)
    self.compile_rtl = compile_rtl
    self.cache_dir = cache_dir
    self.enable_rolling = enable_rolling
    self.enable_fusion = enable_fusion
    self.enable_observer_elision = enable_observer_elision
    self.enable_ping_pong = enable_ping_pong
    self.enable_align64 = enable_align64

  def __call__(self, top):
    if hasattr(top, "sim_reset"):
      raise AttributeError("Please rename the attribute top.sim_reset")
    if hasattr(top, "print_line_trace"):
      raise AttributeError("Please modify the attribute top.print_line_trace")
    if not hasattr(top, "_sched"):
      raise PassOrderError("_sched")
    if not hasattr(top._sched, "cpp_update_ir"):
      raise PassOrderError("cpp_update_ir (run CppSchedulePass first)")

    cpp_ext = load_cpp_ext()
    CppBitsCls = cpp_ext.Bits

    if self.compile_rtl and not issubclass(Bits, CppBitsCls):
      raise RuntimeError(
          "CppCompiledPassGroup requires PYMTL_CPP_BITS=1 so compiled C++ kernels "
          "can share CppBitsObject memory directly with Python."
      )

    top._sim = PassMetadata()
    engine = cpp_ext.CppSimEngine()
    engine.set_cyclic_error(UpblkCyclicError)
    top._sim.cpp_engine = engine

    # Create helpers & lock simulation (replaces DSL Signals with live values)
    self._create_cpp_print_line_trace(top, engine)
    top.sim_cycle_count = engine.cycle_count
    self.create_lock_unlock_simulation(top)
    top.lock_in_simulation()

    mapping = top._sim.signal_object_mapping

    # Determine pure RTL vs CL/FL
    method_ports = top.get_all_object_filter(lambda x: isinstance(x, MethodPort))
    is_pure_rtl = (len(method_ports) == 0 and len(top.get_all_update_once()) == 0)

    # Collect double-buffered flip targets
    flip_bits = []
    flip_bits_seen = set()
    flip_py_objs = []
    flip_py_seen = set()

    for sig in top._sched.cpp_double_buffer_signals:
      live, lo, _hi = _resolve_live_signal(sig, mapping)
      if lo is not None:
        continue
      if isinstance(live, CppBitsCls):
        if id(live) not in flip_bits_seen:
          flip_bits_seen.add(id(live))
          flip_bits.append(live)
      elif is_bitstruct_inst(live):
        try:
          for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
            if id(lf) not in flip_bits_seen:
              flip_bits_seen.add(id(lf))
              flip_bits.append(lf)
        except UnsupportedRTL:
          if id(live) not in flip_py_seen:
            flip_py_seen.add(id(live))
            flip_py_objs.append(live)
      else:
        if id(live) not in flip_py_seen:
          flip_py_seen.add(id(live))
          flip_py_objs.append(live)

    # Build top-level inport check step
    inport_cpp_checks = []
    inport_has_list = False
    for x in top._dsl.all_signals:
      if x.is_input_value_port() and x.is_top_level_signal() and x.get_host_component() is top:
        cur_obj, attr_or_idx, is_list, val = mapping[x]
        if is_list:
          inport_has_list = True
        else:
          inport_cpp_checks.append((
              cur_obj,
              attr_or_idx,
              val,
              f"Please use @= to assign top level InPort top.{repr(x)[2:]}",
          ))

    if inport_has_list:
      inport_check_step = engine.make_py_step(top._sim.check_top_level_inports)
    elif inport_cpp_checks:
      inport_check_step = engine.make_inport_check_step(inport_cpp_checks)
    else:
      inport_check_step = None

    # Tracing / hook callables around posedge
    pre_ff_py = []
    if top.has_metadata(VcdGenerationPass.vcd_func):
      pre_ff_py.append(top.get_metadata(VcdGenerationPass.vcd_func))
    if top.has_metadata(PrintTextWavePass.textwave_func):
      pre_ff_py.append(top.get_metadata(PrintTextWavePass.textwave_func))
    if top.has_metadata(VerilogTBGenPass.vtbgen_hooks):
      pre_ff_py.extend(top.get_metadata(VerilogTBGenPass.vtbgen_hooks))

    post_flip_py = []
    if method_ports and top.has_metadata(CLLineTracePass.clear_cl_trace_func):
      post_flip_py.append(top.get_metadata(CLLineTracePass.clear_cl_trace_func))

    # ---------------------------------------------------------------------
    # Build execution IR (native compiled vs C++ runtime interpreted)
    # ---------------------------------------------------------------------
    if self.compile_rtl:
      self._build_compiled_schedules(
          top, engine, mapping, CppBitsCls, is_pure_rtl,
          flip_bits, flip_py_objs, pre_ff_py, post_flip_py, inport_check_step,
      )
    else:
      self._build_runtime_schedules(
          top, engine, mapping, CppBitsCls, is_pure_rtl,
          flip_bits, flip_py_objs, pre_ff_py, post_flip_py, inport_check_step,
      )

    # Bind simulation API onto top
    top.sim_tick = engine.tick
    top.sim_tick_n = engine.tick_n

    if is_pure_rtl:
      top.sim_eval_combinational = engine.eval_comb
    else:
      first_mp = list(method_ports)[0] if method_ports else None
      def sim_eval_combinational():
        msg = (f"top is not a pure RTL design. top{repr(first_mp)[1:]} is a method port."
               if first_mp is not None else "top is not a pure RTL design.")
        raise NotImplementedError(msg)
      top.sim_eval_combinational = sim_eval_combinational

    self._create_cpp_sim_reset(top, engine)

  # -----------------------------------------------------------------------
  # Mode A: Zero-compile C++ runtime engine
  # -----------------------------------------------------------------------

  def _build_runtime_schedules(
      self, top, engine, mapping, CppBitsCls, is_pure_rtl,
      flip_bits, flip_py_objs, pre_ff_py, post_flip_py, inport_check_step,
  ):
    def lower_ir_list(ir_list):
      steps = []
      for item in ir_list:
        kind = item[0]
        if kind == "blk":
          steps.append(engine.make_py_step(item[1]))
        elif kind == "net":
          _, blk, writer, readers = item
          copies = _extract_native_net_copies(writer, readers, mapping, CppBitsCls)
          if copies is not None:
            if copies:
              steps.append(engine.make_net_copy_step(copies))
          else:
            py_fn = _compile_fallback_net_blk(top, writer, readers, blk.__name__)
            steps.append(engine.make_py_step(py_fn))
        elif kind == "scc":
          _, sub_ir, watch_vars, err_msg = item
          sub_steps = lower_ir_list(sub_ir)
          watch_bits = []
          watch_bits_seen = set()
          watch_py = []
          for var in watch_vars:
            live, lo, _hi = _resolve_live_signal(var, mapping)
            if isinstance(live, CppBitsCls) and lo is None:
              if id(live) not in watch_bits_seen:
                watch_bits_seen.add(id(live))
                watch_bits.append(live)
            elif is_bitstruct_inst(live) and lo is None:
              try:
                for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
                  if id(lf) not in watch_bits_seen:
                    watch_bits_seen.add(id(lf))
                    watch_bits.append(lf)
              except UnsupportedRTL:
                cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
                watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))
            else:
              cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
              watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))
          steps.append(engine.make_scc_step(sub_steps, watch_bits, watch_py, err_msg))
      return steps

    update_steps = lower_ir_list(top._sched.cpp_update_ir)
    adv_step = engine.make_advance_cycle_step()

    ff_steps = [engine.make_py_step(fn) for fn in pre_ff_py]
    for blk in top._sched.schedule_ff:
      ff_steps.append(engine.make_py_step(blk))
    if flip_bits or flip_py_objs:
      ff_steps.append(engine.make_flip_step(flip_bits, flip_py_objs))
    ff_steps.append(adv_step)
    for fn in post_flip_py:
      ff_steps.append(engine.make_py_step(fn))

    tick_steps = []
    if is_pure_rtl:
      tick_steps.extend(update_steps)
    if self.print_line_trace and hasattr(top, "line_trace"):
      tick_steps.append(engine.make_py_step(top.print_line_trace))
    tick_steps.extend(ff_steps)
    tick_steps.extend(update_steps)
    if inport_check_step is not None:
      tick_steps.append(inport_check_step)

    eval_comb_steps = []
    if inport_check_step is not None:
      eval_comb_steps.append(inport_check_step)
    eval_comb_steps.extend(update_steps)

    engine.set_schedules(tick_steps, eval_comb_steps, update_steps, ff_steps)

    top._sim.cpp_stats = {
        "mode": "runtime",
        "compiled_blocks": 0,
        "python_blocks": len(top.get_all_update_blocks()),
        "flip_bits": len(flip_bits),
    }

  # -----------------------------------------------------------------------
  # Mode B: Arena-Accelerated C++17 Compiled RTL + Rolled SIMD + Ping-Pong
  # -----------------------------------------------------------------------

  def _build_compiled_schedules(
      self, top, engine, mapping, CppBitsCls, is_pure_rtl,
      flip_bits, flip_py_objs, pre_ff_py, post_flip_py, inport_check_step,
  ):
    # Collect compile-time constant signals (driven purely by a Const net and
    # never written by any update block, FF, or non-const net) for ROM folding.
    const_sig_vals = {}
    if hasattr(top, "get_all_value_nets"):
      flip_id_set = {id(b) for b in flip_bits}
      non_const_written = set()
      for writer, sigs in top.get_all_value_nets():
        if not isinstance(writer, Const):
          for sg in sigs:
            if sg is not writer and sg in mapping:
              lv = mapping[sg][3]
              if isinstance(lv, CppBitsCls):
                non_const_written.add(id(lv))
      # Also exclude any top-level InPort (can be driven by external testbench)
      for sig, (_c, _i, _il, val) in mapping.items():
        if sig.is_top_level_signal() and sig.get_host_component() is top and isinstance(val, CppBitsCls):
          non_const_written.add(id(val))
      for writer, sigs in top.get_all_value_nets():
        if isinstance(writer, Const):
          cobj = writer._dsl.const
          if isinstance(cobj, (Bits, int)) and (isinstance(cobj, int) or cobj.nbits <= 32):
            cval = int(cobj)
            if 0 <= cval <= 0xFFFFFFFF:
              for sg in sigs:
                if sg is not writer and sg in mapping:
                  lv = mapping[sg][3]
                  if isinstance(lv, CppBitsCls) and lv.nbits <= 32:
                    oid = id(lv)
                    if oid not in flip_id_set and oid not in non_const_written:
                      const_sig_vals[oid] = cval

    builder = CppKernelBuilder(top, mapping, flip_bits=flip_bits, const_sig_vals=const_sig_vals)

    # -------------------------------------------------------------------
    # Phase 1: Lower update & FF blocks into symbolic CompiledBlockIR
    # -------------------------------------------------------------------
    # Token kinds:
    #   ("block_ir", CompiledBlockIR)
    #   ("net", copy_items)
    #   ("scc_ir", sub_tokens, watch_bits, err_msg, all_read_ids)
    #   ("hybrid_scc_ir", sub_tokens, watch_bits, watch_py, err_msg, all_read_ids)
    #   ("engine", step_handle)
    def lower_ir_phase1(ir_list):
      tokens = []
      for item in ir_list:
        kind = item[0]
        if kind == "blk":
          blk = item[1]
          ir = builder.try_compile_block_ir(blk, is_ff=False)
          if ir is not None:
            tokens.append(("block_ir", ir))
          else:
            tokens.append(("engine", engine.make_py_step(blk)))
        elif kind == "net":
          _, blk, writer, readers = item
          copies = _extract_native_net_copies(writer, readers, mapping, CppBitsCls)
          if copies is not None:
            if copies:
              for src, _slo, dst, _dlo, _w in copies:
                if src is not None:
                  builder.register_ref_bits(src)
                builder.register_ref_bits(dst)
              tokens.append(("net", copies))
          else:
            py_fn = _compile_fallback_net_blk(top, writer, readers, blk.__name__)
            tokens.append(("engine", engine.make_py_step(py_fn)))
        elif kind == "scc":
          _, sub_ir, watch_vars, err_msg = item
          sub_tokens = lower_ir_phase1(sub_ir)

          watch_bits = []
          watch_bits_seen = set()
          watch_py = []
          all_watch_native = True
          for var in watch_vars:
            live, lo, _hi = _resolve_live_signal(var, mapping)
            if isinstance(live, CppBitsCls) and lo is None:
              if id(live) not in watch_bits_seen:
                watch_bits_seen.add(id(live))
                watch_bits.append(live)
                builder.register_ref_bits(live)
            elif is_bitstruct_inst(live) and lo is None:
              try:
                for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
                  if id(lf) not in watch_bits_seen:
                    watch_bits_seen.add(id(lf))
                    watch_bits.append(lf)
                    builder.register_ref_bits(lf)
              except UnsupportedRTL:
                all_watch_native = False
                cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
                watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))
            else:
              all_watch_native = False
              cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
              watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))

          scc_reads = {id(b) for b in watch_bits}
          for st in sub_tokens:
            if st[0] == "block_ir":
              scc_reads.update(st[1].read_ids)
            elif st[0] == "net":
              for src, _slo, _dst, _dlo, _w in st[1]:
                if src is not None:
                  scc_reads.add(id(src))

          if all_watch_native and all(t[0] in ("block_ir", "net") for t in sub_tokens):
            tokens.append(("scc_ir", sub_tokens, watch_bits, err_msg, scc_reads))
          else:
            tokens.append(("hybrid_scc_ir", sub_tokens, watch_bits, watch_py, err_msg, scc_reads))
      return tokens

    up_p1 = lower_ir_phase1(top._sched.cpp_update_ir)
    ff_core_p1 = []
    for blk in top._sched.schedule_ff:
      ir = builder.try_compile_block_ir(blk, is_ff=True)
      if ir is not None:
        ff_core_p1.append(("block_ir", ir))
      else:
        ff_core_p1.append(("engine", engine.make_py_step(blk)))

    # -------------------------------------------------------------------
    # Phase 2: Leaf/Statement-Level SCC De-Cycling + Template Loop Rolling + Fusion + Arena Layout
    # -------------------------------------------------------------------
    up_p1 = decycle_and_group_sccs(up_p1, top=top)
    if self.enable_rolling:
      up_p2, comb_batches, bid = discover_rolled_batches(up_p1, is_ff=False, batch_counter_start=0, top=top)
      ff_core_p2, ff_batches, bid = discover_rolled_batches(ff_core_p1, is_ff=True, batch_counter_start=bid, top=top)
    else:
      up_p2, comb_batches = up_p1, []
      ff_core_p2, ff_batches = ff_core_p1, []

    has_py_blocks = any(t[0] in ("engine", "hybrid_scc_ir") for t in up_p2 + ff_core_p2)
    has_trace = (
        (self.print_line_trace and hasattr(top, "line_trace"))
        or bool(pre_ff_py)
        or bool(post_flip_py)
    )
    # Any top-level OutPort is observable by Python, so never hide it from comb materialization
    # (note: post_batch_comb always runs full update_tokens once at end of sim_tick_n!)
    external_reads = set()
    for sig, (_c, _i, _il, val) in mapping.items():
      if sig.is_top_level_signal() and sig.get_host_component() is top:
        if isinstance(val, CppBitsCls):
          external_reads.add(id(val))
        elif is_bitstruct_inst(val):
          try:
            for lf in _flatten_bitstruct_leaves(val, CppBitsCls):
              external_reads.add(id(lf))
          except UnsupportedRTL:
            pass
    if has_py_blocks or has_trace:
      # Conservatively prevent comb->FF store elision if Python/trace runs mid-cycle
      for _sig, (_c, _i, _il, val) in mapping.items():
        if isinstance(val, CppBitsCls):
          external_reads.add(id(val))

    fused_pairs = (
        find_fusable_comb_ff_pairs(up_p2, ff_core_p2, external_reads)
        if (self.enable_fusion and is_pure_rtl and not has_py_blocks and not has_trace)
        else []
    )
    fused_comb_ids = {cb.batch_id for cb, _fb, _m in fused_pairs}
    ff_to_fused = {fb.batch_id: (cb, m) for cb, fb, m in fused_pairs}

    # Detect safe in-place contiguous C32 slabs for sparse dynamic FF arrays
    # (e.g., RegisterFile.regs[32], SimpleMemRTL.ram[64]) so they bypass F32I/F32O
    # memcpy, avoid S[] pointer chasing, and unlock zero-copy ping-pong!
    def _is_ff_blk_raw_free(blk, arr_objs):
      """Conservative forward AST dataflow check: prove that within `blk`, no
      dynamic read of `arr_objs` can execute after a dynamic write to `arr_objs`."""
      import ast as _ast
      try:
        host = top.get_update_block_host_component(blk)
        info = host.get_update_block_info(blk)
        if info is None:
          return False
        fn_def = info[4].body[0]
      except Exception:
        return False
      target_ids = {id(o) for o in arr_objs}
      env = dict(blk.__globals__)
      if blk.__closure__:
        for vn, cell in zip(blk.__code__.co_freevars, blk.__closure__):
          try:
            env[vn] = cell.cell_contents
          except ValueError:
            pass

      def _contains_target(val):
        if id(val) in target_ids:
          return True
        if isinstance(val, (list, tuple)):
          return any(_contains_target(x) for x in val)
        return False

      def _resolve_node(node):
        if isinstance(node, _ast.Name):
          if node.id in ("s", "self"):
            return True, host
          if node.id in env:
            return True, env[node.id]
          return False, None
        if isinstance(node, _ast.Attribute):
          ok, base = _resolve_node(node.value)
          if ok and base is not None and hasattr(base, node.attr):
            return True, getattr(base, node.attr)
          return False, None
        if isinstance(node, _ast.Subscript):
          ok, base = _resolve_node(node.value)
          if ok and isinstance(base, (list, tuple)) and isinstance(node.slice, _ast.Constant) and isinstance(node.slice.value, int):
            try:
              return True, base[node.slice.value]
            except Exception:
              return False, None
          return False, None
        return False, None

      def _resolves_to_arr(node):
        ok, val = _resolve_node(node)
        if not ok:
          # Fail closed: if a subscript base cannot be statically resolved,
          # conservatively assume it could alias the target array.
          return True
        return _contains_target(val)

      def _expr_reads_arr(node):
        for sub in _ast.walk(node):
          if isinstance(sub, _ast.Subscript) and _resolves_to_arr(sub.value):
            return True
        return False

      def _check_stmts(slist, written):
        for st in slist:
          if isinstance(st, _ast.AugAssign):
            if _expr_reads_arr(st.value):
              if written:
                return False, True
            if isinstance(st.target, _ast.Subscript) and _resolves_to_arr(st.target.value):
              if _expr_reads_arr(st.target.slice) and written:
                return False, True
              written = True
          elif isinstance(st, _ast.Assign):
            if _expr_reads_arr(st.value) and written:
              return False, True
          elif isinstance(st, _ast.If):
            if _expr_reads_arr(st.test) and written:
              return False, True
            ok1, w1 = _check_stmts(st.body, written)
            if not ok1:
              return False, True
            ok2, w2 = _check_stmts(st.orelse, written) if st.orelse else (True, written)
            if not ok2:
              return False, True
            written = w1 or w2
          elif isinstance(st, _ast.Pass):
            pass
          elif isinstance(st, _ast.Expr):
            pass
          else:
            return False, True
        return True, written

      ok, _ = _check_stmts(fn_def.body, False)
      return ok

    # Collect signal IDs touched statically by non-dyn-array blocks/nets
    static_scalar_ids = set(external_reads)
    for tok in up_p1 + ff_core_p1:
      k = tok[0]
      if k == "block_ir":
        for obj, _nb, _h in tok[1].sig_params:
          static_scalar_ids.add(id(obj))
      elif k == "net":
        for src, _slo, dst, _dlo, _w in tok[1]:
          if src is not None:
            static_scalar_ids.add(id(src))
          static_scalar_ids.add(id(dst))
      elif k in ("scc_ir", "hybrid_scc_ir"):
        for wb in tok[2]:
          static_scalar_ids.add(id(wb))
        for st in tok[1]:
          if st[0] == "block_ir":
            for obj, _nb, _h in st[1].sig_params:
              static_scalar_ids.add(id(obj))

    flip_id_set_all = {id(b) for b in flip_bits}
    promoted_arr_keys = []
    promoted_elem_ids = set()
    if is_pure_rtl and not has_py_blocks and not has_trace and not flip_py_objs:
      for arr_key, (_aid, objs, nbits) in builder.scalar_dyn_arrays.items():
        if len(objs) < 8 or nbits > 32 or arr_key in builder.dyn_arr_non_nb_writes:
          continue
        eids = set(arr_key)
        if not eids.issubset(flip_id_set_all):
          continue
        if not eids.isdisjoint(static_scalar_ids) or not eids.isdisjoint(promoted_elem_ids):
          continue
        wr_set = builder.dyn_arr_writes.get(arr_key, set())
        rd_set = builder.dyn_arr_reads.get(arr_key, set())
        if not wr_set or any(not is_f for (_b, is_f) in wr_set):
          continue
        ff_readers = {b for (b, is_f) in rd_set if is_f}
        ff_writers = {b for (b, is_f) in wr_set if is_f}
        if not ff_readers:
          # Zero FF readers (e.g., RegisterFile.regs) -> 100% sound in-place C32 slab!
          promoted_arr_keys.append(arr_key)
          promoted_elem_ids.update(eids)
        elif len(ff_writers) == 1 and ff_readers == ff_writers:
          sole_blk = next(iter(ff_writers))
          if _is_ff_blk_raw_free(sole_blk, objs):
            promoted_arr_keys.append(arr_key)
            promoted_elem_ids.update(eids)

    # Filter promoted in-place dynamic FF arrays out of F32I/F32O flip_bits
    arena_flip_bits = [b for b in flip_bits if id(b) not in promoted_elem_ids]
    arena_flip_ids = {id(b) for b in arena_flip_bits}

    # For non-rolled FF blocks with conditional scalar FFs (e.g., SimpleMemRTL.up_mem_ff),
    # prepend `F32O[q] = F32I[q]` entry preservation when `q` has a single FF writer so
    # 100% of arena_flip_bits are unconditionally written (unlocking zero-copy ping-pong!).
    ff_writer_counts = {}
    for tok in ff_core_p2:
      if tok[0] == "block_ir":
        for obj, _nb, _h in tok[1].sig_params:
          oid = id(obj)
          if oid in tok[1].write_ids and oid in arena_flip_ids:
            ff_writer_counts[oid] = ff_writer_counts.get(oid, 0) + 1
      elif tok[0] == "rolled":
        for bir in tok[1].blocks:
          for obj, _nb, _h in bir.sig_params:
            oid = id(obj)
            if oid in bir.write_ids and oid in arena_flip_ids:
              ff_writer_counts[oid] = ff_writer_counts.get(oid, 0) + 1

    preserve_ff_map = {}  # id(CompiledBlockIR) -> [Bits objs to preserve at entry]
    extra_uncond_ff = set()
    if self.enable_ping_pong and is_pure_rtl and not has_py_blocks and not has_trace and not flip_py_objs:
      for tok in ff_core_p2:
        if tok[0] == "block_ir":
          bir = tok[1]
          missing = []
          seen_m = set()
          for obj, _nb, _h in bir.sig_params:
            oid = id(obj)
            if (oid in bir.write_ids and oid not in bir.uncond_ff_write_ids
                and oid in arena_flip_ids and ff_writer_counts.get(oid, 0) == 1
                and oid not in seen_m):
              seen_m.add(oid)
              missing.append(obj)
          if missing:
            preserve_ff_map[id(bir)] = missing
            extra_uncond_ff.update(seen_m)

    # Plan Split-Width Flat SoA Arena slot assignments
    arena = ArenaLayout(arena_flip_bits, CppBitsCls, align64=self.enable_align64)
    promoted_bases = {}
    for arr_key in promoted_arr_keys:
      _aid, objs, _nb = builder.scalar_dyn_arrays[arr_key]
      promoted_bases[arr_key] = arena.place_contiguous_comb32_slab(objs)
    arena.plan_from_batches(
        ff_batches, comb_batches, fused_pairs, builder.all_referenced_bits, arena_flip_bits
    )
    builder.emit_scalar_dyn_array_accessors(promoted_bases)

    # -------------------------------------------------------------------
    # Phase 3: Emit Arena C++ Functions
    # -------------------------------------------------------------------
    def emit_token_list(toks, fused_ff_mode=False, skip_comb_ids=None):
      """Lower Phase-2 tokens to ('native', fn_name, ret_int, err_msg) | ('engine', handle) | ('hybrid_scc', ...)."""
      out = []
      for tok in toks:
        kind = tok[0]
        if kind == "block_ir":
          fn = builder.emit_block_fn(
              tok[1], arena, preserve_ff_objs=preserve_ff_map.get(id(tok[1]))
          )
          out.append(("native", fn, False, ""))
        elif kind == "rolled":
          rb = tok[1]
          if skip_comb_ids and rb.batch_id in skip_comb_ids:
            continue
          if fused_ff_mode and rb.batch_id in ff_to_fused:
            cb, cmap = ff_to_fused[rb.batch_id]
            fn = builder.emit_rolled_batch_fn(rb, arena, fused_comb=cb, comb_to_ff_map=cmap)
          else:
            fn = builder.emit_rolled_batch_fn(rb, arena)
          if fn is not None:
            out.append(("native", fn, False, ""))
          else:
            # Fallback if mixed arena regions prevented uniform rolling
            for bir in rb.blocks:
              bfn = builder.emit_block_fn(bir, arena)
              out.append(("native", bfn, False, ""))
        elif kind == "net":
          fn = builder.emit_net_copy_fn(tok[1], arena)
          out.append(("native", fn, False, ""))
        elif kind == "scc_ir":
          _, sub_toks, watch_bits, err_msg, _reads = tok
          sub_emitted = emit_token_list(sub_toks)
          sub_fns = [t[1] for t in sub_emitted]
          scc_fn = builder.emit_scc_fn(sub_fns, watch_bits, arena)
          out.append(("native", scc_fn, True, err_msg))
        elif kind == "hybrid_scc_ir":
          _, sub_toks, watch_bits, watch_py, err_msg, _reads = tok
          sub_emitted = emit_token_list(sub_toks)
          out.append(("hybrid_scc", sub_emitted, watch_bits, watch_py, err_msg))
        elif kind == "engine":
          out.append(tok)
      return out

    # Standard full update_tokens (materializes ALL comb wires & outputs)
    update_tokens = emit_token_list(up_p2, fused_ff_mode=False)
    adv_step = engine.make_advance_cycle_step()

    # Standard ff_tokens (for run_ff() during sim_reset() and hybrid models)
    ff_core_emitted = emit_token_list(ff_core_p2, fused_ff_mode=False)
    flip_fn_name = None
    ff_tokens = [("engine", engine.make_py_step(fn)) for fn in pre_ff_py]
    ff_tokens.extend(ff_core_emitted)
    if arena_flip_bits and not flip_py_objs:
      flip_fn_name = builder.emit_flip_all_fn(arena_flip_bits, arena)
      ff_tokens.append(("native", flip_fn_name, False, ""))
    elif arena_flip_bits or flip_py_objs:
      ff_tokens.append(("engine", engine.make_flip_step(arena_flip_bits, flip_py_objs)))
    ff_tokens.append(("engine", adv_step))
    for fn in post_flip_py:
      ff_tokens.append(("engine", engine.make_py_step(fn)))

    # Standard fallback schedules
    tick_tokens = []
    if is_pure_rtl:
      tick_tokens.extend(update_tokens)
    if self.print_line_trace and hasattr(top, "line_trace"):
      tick_tokens.append(("engine", engine.make_py_step(top.print_line_trace)))
    tick_tokens.extend(ff_tokens)
    tick_tokens.extend(update_tokens)
    if inport_check_step is not None:
      tick_tokens.append(("engine", inport_check_step))

    eval_comb_tokens = []
    if inport_check_step is not None:
      eval_comb_tokens.append(("engine", inport_check_step))
    eval_comb_tokens.extend(update_tokens)

    def plan_fused_stream(tokens):
      out = []
      run = []
      run_err = ""

      def flush():
        nonlocal run, run_err
        if not run:
          return
        sym = builder.emit_fused_segment(run)
        out.append(("sym", sym, run_err))
        run = []
        run_err = ""

      for tok in tokens:
        if tok[0] == "native":
          _, fn_name, ret_int, err_msg = tok
          run.append((fn_name, ret_int))
          if err_msg and not run_err:
            run_err = err_msg
        elif tok[0] == "hybrid_scc":
          flush()
          _, sub_toks, w_bits, w_py, err_msg = tok
          sub_planned = plan_fused_stream(sub_toks)
          out.append(("hybrid_scc", sub_planned, w_bits, w_py, err_msg))
        else:
          flush()
          out.append(tok)
      flush()
      return out

    tick_plan = plan_fused_stream(tick_tokens)
    eval_plan = plan_fused_stream(eval_comb_tokens)
    up_plan   = plan_fused_stream(update_tokens)
    ff_plan   = plan_fused_stream(ff_tokens)

    # -------------------------------------------------------------------
    # Fast Pure-RTL Arena Plan: Dirty-Inport Gating + Comb->FF Fusion +
    # Dead Observer-Comb Elision + Zero-Copy Double-Pumped Ping-Pong!
    # -------------------------------------------------------------------
    fast_plan_syms = None
    ping_pong_safe = False
    if (is_pure_rtl and not has_py_blocks and not has_trace and not flip_py_objs
        and all(t[0] == "native" for t in update_tokens)
        and all(t[0] == "native" for t in ff_core_emitted)):
      # Check if every arena FF is unconditionally written and <= 64 bits (ping-pong safe!)
      all_uncond_ff = set(extra_uncond_ff)
      for tok in ff_core_p2:
        if tok[0] == "block_ir":
          all_uncond_ff.update(tok[1].uncond_ff_write_ids)
        elif tok[0] == "rolled":
          all_uncond_ff.update(tok[1].uncond_ff_write_ids)
      has_unpromoted_dyn_arr = (
          builder.has_unpromotable_dyn_array
          or any(ak not in promoted_bases for ak in builder.scalar_dyn_arrays)
      )
      has_wide_ff = any(b.nbits > 64 for b in arena_flip_bits)
      # Soundness precondition (iv): disqualify ping-pong if any compiled
      # helper accesses a <=64-bit flip-flop via canonical S[slot] pointers
      # (which always reference unswapped F32I/F64I).
      import re as _re
      narrow_ff_slots = {
          builder._sig_id_to_slot[id(b)]
          for b in (arena.ff32_objs + arena.ff64_objs)
          if id(b) in builder._sig_id_to_slot
      }
      used_canon_slots = {
          int(m) for m in _re.findall(r"\bS\[(\d+)\]", "\n".join(builder.func_defs))
      }
      has_canon_narrow_ff = bool(narrow_ff_slots & used_canon_slots)
      ping_pong_safe = (
          self.enable_ping_pong
          and not has_wide_ff
          and not has_unpromoted_dyn_arr
          and not has_canon_narrow_ff
          and (len(arena.ff32_objs) > 0 or len(arena.ff64_objs) > 0)
          and all(id(b) in all_uncond_ff for b in arena_flip_bits)
      )

      # 1. init_up_sym: full combinational evaluation (materializes all comb wires & outputs)
      init_calls = [(t[1], t[2]) for t in update_tokens]
      init_err = next((t[3] for t in update_tokens if t[3]), "")
      init_up_sym = builder.emit_fused_segment(init_calls)

      # 2. Fused FF step (inlining paired rolled comb producers into FF loops!)
      if fused_pairs:
        ff_fused_emitted = emit_token_list(ff_core_p2, fused_ff_mode=True)
        # Skip comb batches that were fused into FF loops during steady-state cycles
        up_post_fused = emit_token_list(up_p2, fused_ff_mode=False, skip_comb_ids=fused_comb_ids)
      else:
        ff_fused_emitted = ff_core_emitted
        up_post_fused = update_tokens

      # 3. Single-cycle tick_ff_up_sym:
      #    If fused_pairs exist, note that on single-cycle sim_tick() we run fused FF
      #    (using F32I directly!), flip F32O->F32I, then run full update_tokens
      #    (Wait: if no Python code ran between ticks, init_up was skipped, and fused FF
      #    recomputes the paired comb expr in registers from F32I directly! Then post-FF
      #    runs update_tokens — or skips fused comb batches only in batch_loop so single-tick
      #    still keeps EVERY internal comb wire 100% materialized if inspected in Python!)
      ff_fused_calls = [(t[1], t[2]) for t in ff_fused_emitted]
      tick_calls = list(ff_fused_calls)
      if flip_fn_name:
        tick_calls.append((flip_fn_name, False))
      # For single-cycle sim_tick(): if fused_pairs exist, skipping the already-fused
      # comb producer batch during post-FF avoids redundant work; Wait: what if a test
      # reads an internal wire `top.elems[0].tmp` after `sim_tick()`?
      # Keep `update_tokens` when `len(fused_comb_ids) == 0` OR check: in `tick_ff_up`,
      # if we run `ff_core_emitted` when comb was already computed vs `ff_fused_calls` +
      # `up_post_fused`? Even better: running `ff_fused_calls` + flip + `up_post_fused`
      # keeps ALL top-level outputs & non-fused wires 100% live (fused comb wires are
      # strictly internal single-use wires between comb and FF!), and `eval_comb()` /
      # `init_up` materializes even those internal wires! Wait: to be 100% conservative
      # in case any test inspects a single-use internal wire after `sim_tick()`, let's
      # check: `up_post_fused` only skips wires that are NOT top-level ports! Let's
      # protect top-level ports in `external_reads` so top-level ports are NEVER skipped!
      tick_calls.extend((t[1], t[2]) for t in up_post_fused)
      tick_ff_up_sym = builder.emit_fused_segment(tick_calls)

      # 4. Batch loop: dead observer-comb elision + double-pumped ping-pong!
      observer_idxs = (
          compute_observer_comb_indices(up_p2, ff_core_p2)
          if self.enable_observer_elision
          else set()
      )
      ff_feeding_up_p2 = [
          tok for idx, tok in enumerate(up_p2) if idx not in observer_idxs
      ]
      ff_feeding_emitted = emit_token_list(
          ff_feeding_up_p2, fused_ff_mode=False, skip_comb_ids=fused_comb_ids
      )
      ff_feeding_calls = [(t[1], t[2]) for t in ff_feeding_emitted]

      batch_loop_sym = builder.emit_batch_loop_fn(
          ff_step_calls=ff_fused_calls,
          ff_feeding_comb_calls=ff_feeding_calls,
          flip_fn_name=flip_fn_name,
          post_comb_sym=init_up_sym,
          arena=arena,
          ping_pong_safe=ping_pong_safe,
      )
      fast_plan_syms = (init_up_sym, tick_ff_up_sym, batch_loop_sym, init_err)

    # Compile and load shared library (if any native functions were emitted)
    lib_id = None
    freshly_compiled = False
    if builder.func_defs:
      so_path, freshly_compiled = builder.build_shared_lib(cache_dir=self.cache_dir)
      engine.set_signal_table(builder.signal_list)
      engine.set_arena_layout(
          arena.ff32_objs, arena.comb32_objs, arena.ff64_objs, arena.comb64_objs
      )
      lib_id = engine.load_native_lib(so_path)

    def materialize(plan):
      handles = []
      for item in plan:
        if item[0] == "sym":
          _, sym, err_msg = item
          handles.append(engine.make_native_arena_fn_step(lib_id, sym, err_msg))
        elif item[0] == "engine":
          handles.append(item[1])
        elif item[0] == "hybrid_scc":
          _, sub_plan, w_bits, w_py, err_msg = item
          sub_h = materialize(sub_plan)
          handles.append(engine.make_scc_step(sub_h, w_bits, w_py, err_msg))
      return handles

    tick_steps = materialize(tick_plan)
    eval_steps = materialize(eval_plan)
    up_steps   = materialize(up_plan)
    ff_steps   = materialize(ff_plan)

    engine.set_schedules(tick_steps, eval_steps, up_steps, ff_steps)

    if fast_plan_syms is not None and lib_id is not None:
      init_sym, tick_sym, batch_sym, err_msg = fast_plan_syms
      inport_h = inport_check_step if inport_check_step is not None else -1
      engine.set_fast_arena_plan(lib_id, init_sym, tick_sym, batch_sym, inport_h, err_msg)

    top._sim.cpp_stats = {
        "mode": "compiled",
        "compiled_blocks": len(builder.compiled_blks),
        "python_blocks": len(builder.failed_blks),
        "failed_reasons": {k.__name__: v for k, v in builder.failed_blks.items()},
        "signal_slots": len(arena.ff32_objs) + len(arena.comb32_objs) + len(arena.ff64_objs) + len(arena.comb64_objs) + len(arena.wide_objs),
        "arena_ff32": len(arena.ff32_objs),
        "arena_comb32": len(arena.comb32_objs),
        "rolled_batches": len(comb_batches) + len(ff_batches),
        "fused_comb_ff_pairs": len(fused_pairs),
        "ping_pong_safe": ping_pong_safe,
        "flip_bits": len(flip_bits),
        "tick_segments": len(tick_steps),
        "freshly_compiled": freshly_compiled,
    }

  # -----------------------------------------------------------------------
  # Line trace & sim_reset wired to engine.cycle_count()
  # -----------------------------------------------------------------------

  def _create_cpp_print_line_trace(self, top, engine):
    if self.print_line_trace and hasattr(top, "line_trace"):
      def print_line_trace():
        print(f"{engine.cycle_count():3}: {top.line_trace()}")
      top.print_line_trace = print_line_trace

  def _create_cpp_sim_reset(self, top, engine):
    print_line_trace = self.print_line_trace and hasattr(top, "line_trace")
    active_high = self.reset_active_high

    def sim_reset():
      if print_line_trace:
        print()
      # cycle 0
      top.reset @= b1(active_high)
      engine.run_up()

      engine.run_ff()
      # cycle 1
      engine.run_up()
      if print_line_trace:
        print(f"{engine.cycle_count():3}r {top.line_trace()}")

      engine.run_ff()
      # cycle 2
      engine.run_up()
      if print_line_trace:
        print(f"{engine.cycle_count():3}r {top.line_trace()}")

      engine.run_ff()
      # cycle 3
      top.reset @= b1(not active_high)
      engine.run_up()

    top.sim_reset = sim_reset
