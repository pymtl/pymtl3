"""
========================================================================
CppPrepareSimPass.py
========================================================================
Prepares a PyMTL3 model for simulation using the C++17 CppSimEngine
(and optionally compiles eligible RTL blocks + fused native segments to
native machine code via CppCodegen).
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
               compile_rtl=False, cache_dir=None):
    super().__init__(print_line_trace=print_line_trace,
                     reset_active_high=reset_active_high)
    self.compile_rtl = compile_rtl
    self.cache_dir = cache_dir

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
    if top.has_metadata(CLLineTracePass.clear_cl_trace_func):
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
  # Mode B: Native C++17 Compiled RTL + Fused Segments
  # -----------------------------------------------------------------------

  def _build_compiled_schedules(
      self, top, engine, mapping, CppBitsCls, is_pure_rtl,
      flip_bits, flip_py_objs, pre_ff_py, post_flip_py, inport_check_step,
  ):
    builder = CppKernelBuilder(top, mapping)

    # Abstract step tokens:
    #   ("native", c_fn_name, returns_int_bool, err_msg)
    #   ("engine", step_handle)
    def lower_ir_tokens(ir_list):
      tokens = []
      for item in ir_list:
        kind = item[0]
        if kind == "blk":
          blk = item[1]
          c_fn = builder.try_compile_block(blk, is_ff=False)
          if c_fn is not None:
            tokens.append(("native", c_fn, False, ""))
          else:
            tokens.append(("engine", engine.make_py_step(blk)))
        elif kind == "net":
          _, blk, writer, readers = item
          copies = _extract_native_net_copies(writer, readers, mapping, CppBitsCls)
          if copies is not None:
            if copies:
              c_fn = builder.emit_net_copy_fn(copies)
              tokens.append(("native", c_fn, False, ""))
          else:
            py_fn = _compile_fallback_net_blk(top, writer, readers, blk.__name__)
            tokens.append(("engine", engine.make_py_step(py_fn)))
        elif kind == "scc":
          _, sub_ir, watch_vars, err_msg = item
          sub_tokens = lower_ir_tokens(sub_ir)

          # Check if ALL sub-steps and watched vars are native C++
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
            elif is_bitstruct_inst(live) and lo is None:
              try:
                for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
                  if id(lf) not in watch_bits_seen:
                    watch_bits_seen.add(id(lf))
                    watch_bits.append(lf)
              except UnsupportedRTL:
                all_watch_native = False
                cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
                watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))
            else:
              all_watch_native = False
              cur_obj, attr_or_idx, is_list, _ = mapping[var.get_top_level_signal()]
              watch_py.append((cur_obj, attr_or_idx, is_list, hasattr(live, "clone")))

          if all_watch_native and all(t[0] == "native" for t in sub_tokens):
            sub_fn_names = [t[1] for t in sub_tokens]
            scc_fn = builder.emit_scc_fn(sub_fn_names, watch_bits)
            tokens.append(("native", scc_fn, True, err_msg))
          else:
            # Hybrid SCC: materialize sub-tokens via deferred resolution
            tokens.append(("hybrid_scc", sub_tokens, watch_bits, watch_py, err_msg))
      return tokens

    update_tokens = lower_ir_tokens(top._sched.cpp_update_ir)
    adv_step = engine.make_advance_cycle_step()

    ff_tokens = [("engine", engine.make_py_step(fn)) for fn in pre_ff_py]
    for blk in top._sched.schedule_ff:
      c_fn = builder.try_compile_block(blk, is_ff=True)
      if c_fn is not None:
        ff_tokens.append(("native", c_fn, False, ""))
      else:
        ff_tokens.append(("engine", engine.make_py_step(blk)))

    if flip_bits and not flip_py_objs:
      flip_fn = builder.emit_flip_all_fn(flip_bits)
      ff_tokens.append(("native", flip_fn, False, ""))
    elif flip_bits or flip_py_objs:
      ff_tokens.append(("engine", engine.make_flip_step(flip_bits, flip_py_objs)))

    ff_tokens.append(("engine", adv_step))
    for fn in post_flip_py:
      ff_tokens.append(("engine", engine.make_py_step(fn)))

    # Assemble tick / eval_comb token streams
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

    # Fuse maximal contiguous native runs into single extern "C" entry points!
    def plan_fused_stream(tokens):
      """Returns list of ('sym', sym_name, err_msg) | ('engine', handle) | ('hybrid_scc', ...)."""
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

    # Compile and load shared library (if any native functions were emitted)
    lib_id = None
    freshly_compiled = False
    if builder.func_defs:
      so_path, freshly_compiled = builder.build_shared_lib(cache_dir=self.cache_dir)
      engine.set_signal_table(builder.signal_list)
      lib_id = engine.load_native_lib(so_path)

    def materialize(plan):
      handles = []
      for item in plan:
        if item[0] == "sym":
          _, sym, err_msg = item
          handles.append(engine.make_native_fn_step(lib_id, sym, err_msg))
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

    top._sim.cpp_stats = {
        "mode": "compiled",
        "compiled_blocks": len(builder.compiled_blks),
        "python_blocks": len(builder.failed_blks),
        "failed_reasons": {k.__name__: v for k, v in builder.failed_blks.items()},
        "signal_slots": len(builder.signal_list),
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
