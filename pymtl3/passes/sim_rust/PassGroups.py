"""
==========================================================================
PassGroups.py
==========================================================================
Drop-in native Rust simulation PassGroups for PyMTL3:

- `RustSimPassGroup` (Tier 1.5, zero-JIT):
    Accelerates Kosaraju SCC scheduling, `FlipAll`, `NetCopy`, `SccLoop`,
    `InportCheck`, and `Bits` in Rust with zero compile latency.
- `RustCompiledPassGroup` (Tier 2, Cranelift JIT):
    Everything in `RustSimPassGroup` plus in-process Cranelift JIT
    compilation of pure-RTL `@update` / `@update_ff` blocks and fused
    native segments operating zero-copy on live `Bits` storage, with
    transparent per-block Python fallback for CL/FL/greenlets.

Both pass groups transparently fall back to pure-Python `DefaultPassGroup`
when `PYMTL_BITS=1` or `pymtl3._rust` is unavailable.

Author : Yanghui Ou
  Date : Dec 11, 2026
"""
import os

from pymtl3.passes.BasePass import BasePass
from pymtl3.passes.PassGroups import DefaultPassGroup
from pymtl3.passes.tracing.CLLineTracePass import CLLineTracePass
from pymtl3.passes.tracing.LineTraceParamPass import LineTraceParamPass
from pymtl3.passes.tracing.PrintTextWavePass import PrintTextWavePass
from pymtl3.passes.tracing.VcdGenerationPass import VcdGenerationPass
from pymtl3.passes.sim.WrapGreenletPass import WrapGreenletPass

try:
  if os.getenv("PYMTL_BITS") == "1":
    raise ImportError
  from pymtl3 import _rust as _pymtl3_rust  # noqa: F401
  from .RustPrepareSimPass import RustPrepareSimPass
  from .RustSchedulePass import RustGenDAGPass, RustSchedulePass
  _HAS_RUST_SIM = True
except ImportError:
  _HAS_RUST_SIM = False

#-------------------------------------------------------------------------
# RustSimPassGroup
#-------------------------------------------------------------------------

class RustSimPassGroup( BasePass ):

  def __init__( s, *, vcdwave=None, textwave=False,
                      linetrace=False, reset_active_high=True ):
    s.vcdwave           = vcdwave
    s.textwave          = textwave
    s.linetrace         = linetrace
    s.reset_active_high = reset_active_high

  def __call__( s, top ):
    if not _HAS_RUST_SIM:
      DefaultPassGroup(
        vcdwave           = s.vcdwave,
        textwave          = s.textwave,
        linetrace         = s.linetrace,
        reset_active_high = s.reset_active_high,
      )( top )
      def sim_tick_n( n ):
        tick = top.sim_tick
        for _ in range( n ):
          tick()
      top.sim_tick_n = sim_tick_n
      return

    if s.vcdwave:
      top.set_metadata( VcdGenerationPass.vcd_file_name, s.vcdwave )

    if s.textwave:
      top.set_metadata( PrintTextWavePass.enable, True )

    LineTraceParamPass()( top )
    RustGenDAGPass()( top )
    WrapGreenletPass()( top )
    CLLineTracePass()( top )
    RustSchedulePass()( top )
    VcdGenerationPass()( top )
    PrintTextWavePass()( top )

    RustPrepareSimPass(
      print_line_trace  = s.linetrace,
      reset_active_high = s.reset_active_high,
      compile_rtl       = False,
    )( top )

#-------------------------------------------------------------------------
# RustCompiledPassGroup (Tier 2: Cranelift In-Process JIT)
#-------------------------------------------------------------------------

class RustCompiledPassGroup( BasePass ):

  def __init__( s, *, vcdwave=None, textwave=False,
                      linetrace=False, reset_active_high=True ):
    s.vcdwave           = vcdwave
    s.textwave          = textwave
    s.linetrace         = linetrace
    s.reset_active_high = reset_active_high

  def __call__( s, top ):
    if not _HAS_RUST_SIM:
      DefaultPassGroup(
        vcdwave           = s.vcdwave,
        textwave          = s.textwave,
        linetrace         = s.linetrace,
        reset_active_high = s.reset_active_high,
      )( top )
      def sim_tick_n( n ):
        tick = top.sim_tick
        for _ in range( n ):
          tick()
      top.sim_tick_n = sim_tick_n
      return

    if s.vcdwave:
      top.set_metadata( VcdGenerationPass.vcd_file_name, s.vcdwave )

    if s.textwave:
      top.set_metadata( PrintTextWavePass.enable, True )

    LineTraceParamPass()( top )
    RustGenDAGPass()( top )
    WrapGreenletPass()( top )
    CLLineTracePass()( top )
    RustSchedulePass()( top )
    VcdGenerationPass()( top )
    PrintTextWavePass()( top )

    RustPrepareSimPass(
      print_line_trace  = s.linetrace,
      reset_active_high = s.reset_active_high,
      compile_rtl       = True,
    )( top )
