#!/usr/bin/env python3
"""
========================================================================
gem5_singlecore_cl_config.py
========================================================================
gem5 simulation script demonstrating cycle-level co-simulation of a
PyMTL3 **CL** processor (`PyMTLProcCL`, converted via `Gem5SimObjectPass`
with `backend="python_ipc"`) connected to a gem5 Ruby CHI cache hierarchy!

Usage:
  <gem5_root>/build/NULL_PYMTL3_CHI/gem5.opt \
      examples/ex05_gem5_cosim/gem5_singlecore_cl_config.py \
      --hex-image build_gem5_cosim/tinyrv0_cl.hex \
      --mngr-in 27 --mngr-expected 42

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import argparse

import m5
from m5.objects import (
    DDR3_1600_8x8,
    MemCtrl,
    PyMTLProcCL,
    Root,
    RubyPortProxy,
    RubySequencer,
    RubySystem,
    SrcClockDomain,
    SubSystem,
    System,
    VoltageDomain,
)
from m5.params import NULL, AddrRange, AllMemory

from gem5.components.cachehierarchies.chi.nodes.directory import SimpleDirectory
from gem5.components.cachehierarchies.chi.nodes.l1_cache import L1CacheController
from gem5.components.cachehierarchies.chi.nodes.memory_controller import MemoryController
from gem5.components.cachehierarchies.ruby.topologies.simple_pt2pt import SimplePt2Pt
from gem5.isas import ISA


def main():
  parser = argparse.ArgumentParser(
      description="PyMTL3 CL ProcCL + gem5 Ruby CHI co-simulation"
  )
  parser.add_argument("--hex-image", required=True)
  parser.add_argument("--mngr-in", type=int, nargs="*", default=[27])
  parser.add_argument("--mngr-expected", type=int, nargs="*", default=[42])
  parser.add_argument("--max-cycles", type=int, default=2000)
  args = parser.parse_args()

  mem_range = AddrRange("0x0", "16MiB")
  system = System()
  system.mem_mode = "timing"
  system.mem_ranges = [mem_range]
  system.cache_line_size = 64

  system.voltage_domain = VoltageDomain(voltage="1.0V")
  system.clk_domain = SrcClockDomain(
      clock="1GHz", voltage_domain=system.voltage_domain
  )

  system.proc = PyMTLProcCL(
      clk_domain=system.clk_domain,
      core_id=0,
      reset_cycles=2,
      max_cycles=args.max_cycles,
      exit_on_done=True,
      init_mem_file=args.hex_image,
      mngr2proc_values=args.mngr_in,
      proc2mngr_expected=args.mngr_expected,
  )

  system.mem_ctrl = MemCtrl()
  system.mem_ctrl.dram = DDR3_1600_8x8(range=mem_range)

  system.ruby = RubySystem()
  system.ruby.network = SimplePt2Pt(system.ruby)
  system.ruby.number_of_virtual_networks = 4
  system.ruby.network.number_of_virtual_networks = 4

  system.directory = SimpleDirectory(
      system.ruby.network,
      cache_line_size=system.cache_line_size,
      clk_domain=system.clk_domain,
      addr_ranges=[AllMemory],
  )
  system.directory.ruby_system = system.ruby

  cl = SubSystem()
  cl.icache = L1CacheController(
      size="16KiB", assoc=4, network=system.ruby.network,
      requires_send_evicts=False, cache_line_size=system.cache_line_size,
      target_isa=ISA.RISCV, clk_domain=system.clk_domain,
  )
  cl.dcache = L1CacheController(
      size="16KiB", assoc=4, network=system.ruby.network,
      requires_send_evicts=False, cache_line_size=system.cache_line_size,
      target_isa=ISA.RISCV, clk_domain=system.clk_domain,
  )
  cl.icache.sequencer = RubySequencer(
      version=0, dcache=NULL, clk_domain=system.clk_domain, ruby_system=system.ruby
  )
  cl.dcache.sequencer = RubySequencer(
      version=1, dcache=cl.dcache.cache, clk_domain=system.clk_domain, ruby_system=system.ruby
  )
  cl.icache.ruby_system = system.ruby
  cl.dcache.ruby_system = system.ruby
  system.proc.imem = cl.icache.sequencer.in_ports
  system.proc.dmem = cl.dcache.sequencer.in_ports
  cl.icache.downstream_destinations = [system.directory]
  cl.dcache.downstream_destinations = [system.directory]
  system.cluster = cl

  system.chi_mem_ctrl = MemoryController(
      system.ruby.network, [mem_range], system.mem_ctrl.port
  )
  system.chi_mem_ctrl.ruby_system = system.ruby
  system.directory.downstream_destinations = [system.chi_mem_ctrl]

  system.ruby.num_of_sequencers = 2
  system.ruby.network.connectControllers(
      [cl.icache, cl.dcache, system.directory, system.chi_mem_ctrl]
  )
  system.ruby.network.setup_buffers()
  system.ruby.sys_port_proxy = RubyPortProxy(ruby_system=system.ruby)
  system.system_port = system.ruby.sys_port_proxy.in_ports

  root = Root(full_system=False, system=system)
  m5.instantiate()

  ev = m5.simulate()
  m5.stats.dump()

  outs = system.proc.getStreamOutputs("proc2mngr")
  print(
      f"[PyMTL3 CL + gem5 Ruby CHI] exit={ev.getCause()!r} "
      f"cycles={system.proc.getCycleCount()} "
      f"insts={system.proc.getCommittedInsts()} "
      f"proc2mngr={outs}"
  )
  assert system.proc.isDone()
  assert outs == args.mngr_expected, f"Mismatch: {outs} != {args.mngr_expected}"
  print("PYMTL3 CL + GEM5 RUBY CHI CHECK PASSED!")


if __name__ == "__m5_main__" or __name__ == "__main__":
  main()
