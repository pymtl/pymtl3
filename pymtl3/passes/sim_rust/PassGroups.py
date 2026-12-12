"""
==========================================================================
PassGroups.py
==========================================================================
Drop-in zero-JIT native Rust simulation PassGroup (`RustSimPassGroup`)
for PyMTL3.

Replaces `GenDAGPass`, `DynamicSchedulePass`, and `PrepareSimPass` with
`RustGenDAGPass`, `RustSchedulePass`, and `RustPrepareSimPass` when
`pymtl3._rust` is available (and `PYMTL_BITS != "1"`). Otherwise falls
back transparently to pure-Python `DefaultPassGroup`.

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
    )( top )
