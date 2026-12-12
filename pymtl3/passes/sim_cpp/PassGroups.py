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
  from pymtl3.datatypes._cpp_ext import load_cpp_ext
  load_cpp_ext()
  from .CppPrepareSimPass import CppPrepareSimPass
  from .CppSchedulePass import CppGenDAGPass, CppSchedulePass
  _HAS_CPP_SIM = True
except ImportError:
  _HAS_CPP_SIM = False


def _fallback_default(s, top):
  DefaultPassGroup(
      vcdwave=s.vcdwave,
      textwave=s.textwave,
      linetrace=s.linetrace,
      reset_active_high=s.reset_active_high,
  )(top)
  def sim_tick_n(n):
    tick = top.sim_tick
    for _ in range(n):
      tick()
  top.sim_tick_n = sim_tick_n


class CppSimPassGroup(BasePass):
  def __init__(self, *, vcdwave=None, textwave=False,
               linetrace=False, reset_active_high=True):
    self.vcdwave = vcdwave
    self.textwave = textwave
    self.linetrace = linetrace
    self.reset_active_high = reset_active_high

  def __call__(self, top):
    if not _HAS_CPP_SIM:
      _fallback_default(self, top)
      return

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
    if not _HAS_CPP_SIM:
      _fallback_default(self, top)
      return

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
