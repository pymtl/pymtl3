"""
========================================================================
PassGroups.py
========================================================================
Drop-in C++ simulation PassGroups for PyMTL3:

- CppSimPassGroup:
    Zero-compile-latency C++ runtime engine (C++ Kosaraju SCC scheduler,
    C++ FlipAll / NetCopy / SCCLoop / InportCheck / dispatch loop, C++ Bits).
- CppCompiledPassGroup:
    Everything in CppSimPassGroup PLUS hybrid RTL AST -> C++17 native kernel
    compilation and contiguous segment fusion (automatic Python fallback for
    CL/FL/greenlet/method-port blocks sharing CppBitsObject memory).
"""
from pymtl3.passes.BasePass import BasePass
from pymtl3.passes.tracing.CLLineTracePass import CLLineTracePass
from pymtl3.passes.tracing.LineTraceParamPass import LineTraceParamPass
from pymtl3.passes.tracing.PrintTextWavePass import PrintTextWavePass
from pymtl3.passes.tracing.VcdGenerationPass import VcdGenerationPass
from pymtl3.passes.sim.WrapGreenletPass import WrapGreenletPass

from .CppPrepareSimPass import CppPrepareSimPass
from .CppSchedulePass import CppGenDAGPass, CppSchedulePass


class CppSimPassGroup(BasePass):
  def __init__(self, *, vcdwave=None, textwave=False,
               linetrace=False, reset_active_high=True):
    self.vcdwave = vcdwave
    self.textwave = textwave
    self.linetrace = linetrace
    self.reset_active_high = reset_active_high

  def __call__(self, top):
    if self.vcdwave:
      top.set_metadata(VcdGenerationPass.vcd_file_name, self.vcdwave)
    if self.textwave:
      top.set_metadata(PrintTextWavePass.enable, True)

    LineTraceParamPass()(top)
    CppGenDAGPass()(top)
    WrapGreenletPass()(top)
    CLLineTracePass()(top)
    CppSchedulePass()(top)
    VcdGenerationPass()(top)
    PrintTextWavePass()(top)

    CppPrepareSimPass(
        print_line_trace=self.linetrace,
        reset_active_high=self.reset_active_high,
        compile_rtl=False,
    )(top)


class CppCompiledPassGroup(BasePass):
  def __init__(self, *, vcdwave=None, textwave=False,
               linetrace=False, reset_active_high=True, cache_dir=None):
    self.vcdwave = vcdwave
    self.textwave = textwave
    self.linetrace = linetrace
    self.reset_active_high = reset_active_high
    self.cache_dir = cache_dir

  def __call__(self, top):
    if self.vcdwave:
      top.set_metadata(VcdGenerationPass.vcd_file_name, self.vcdwave)
    if self.textwave:
      top.set_metadata(PrintTextWavePass.enable, True)

    LineTraceParamPass()(top)
    CppGenDAGPass()(top)
    WrapGreenletPass()(top)
    CLLineTracePass()(top)
    CppSchedulePass()(top)
    VcdGenerationPass()(top)
    PrintTextWavePass()(top)

    CppPrepareSimPass(
        print_line_trace=self.linetrace,
        reset_active_high=self.reset_active_high,
        compile_rtl=True,
        cache_dir=self.cache_dir,
    )(top)
