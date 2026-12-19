#!/usr/bin/env python3
"""
========================================================================
gem5_multicore_chi_config.py
========================================================================
gem5 simulation script that co-simulates a multicore system of N
PyMTL3 RTL RV64GC processors (`PyMTLRV64GCCore`) with a full gem5 Ruby
CHI coherent SoC model:

  - N x PyMTLRV64GCCore (PyMTL3 RTL RV64IMAFDC + Zicsr)
  - Per-core private split L1I + L1D CHI cache controllers (32 KiB)
  - Per-core private inclusive MOESI L2 CHI cache controller (256 KiB)
  - CHI coherent interconnect (SimplePt2Pt, 4 virtual networks)
  - Centralized CHI Home Node Directory (HNF) with DMT & DCT enabled
  - CHI Slave Node Memory Controller (SNF) backed by DDR3-1600 DRAM

Usage:
  <gem5_root>/build/NULL_PYMTL3_CHI/gem5.opt \
      examples/ex05_gem5_cosim/gem5_multicore_chi_config.py \
      --num-cores 4 \
      --hex-image build_gem5_cosim/workload/multicore_dot_product.hex \
      --expected-json build_gem5_cosim/workload/multicore_dot_product_expected.json

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import argparse
import json
import math
import struct
import sys

import m5
from m5.objects import (
    DDR3_1600_8x8,
    MemCtrl,
    PyMTLRV64GCCore,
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
from gem5.components.cachehierarchies.chi.nodes.l2_cache import L2CacheController
from gem5.components.cachehierarchies.chi.nodes.memory_controller import MemoryController
from gem5.components.cachehierarchies.ruby.topologies.simple_pt2pt import SimplePt2Pt
from gem5.isas import ISA


def build_multicore_chi_system(args):
  mem_range = AddrRange("0x0", "16MiB")

  system = System()
  system.mem_mode = "timing"
  system.mem_ranges = [mem_range]
  system.cache_line_size = 64

  system.voltage_domain = VoltageDomain(voltage="1.0V")
  system.clk_domain = SrcClockDomain(
      clock=args.sys_clock, voltage_domain=system.voltage_domain
  )
  system.cpu_clk_domain = SrcClockDomain(
      clock=args.cpu_clock, voltage_domain=system.voltage_domain
  )

  # Instantiate N PyMTL3 RTL RV64GC cores
  system.cores = [
      PyMTLRV64GCCore(
          clk_domain=system.cpu_clk_domain,
          core_id=i,
          reset_pc=args.entry_pc,
          reset_cycles=4,
          max_cycles=args.max_cycles,
          exit_on_done=True,
          init_mem_file=args.hex_image if i == 0 else "",
      )
      for i in range(args.num_cores)
  ]

  # Backing DDR3 DRAM controller
  system.mem_ctrl = MemCtrl()
  system.mem_ctrl.dram = DDR3_1600_8x8(range=mem_range)

  # Ruby CHI coherent SoC hierarchy
  system.ruby = RubySystem()
  system.ruby.network = SimplePt2Pt(system.ruby)
  # CHI requires 4 virtual networks: 0=REQ, 1=SNP, 2=RSP, 3=DAT
  system.ruby.number_of_virtual_networks = 4
  system.ruby.network.number_of_virtual_networks = 4

  # Home Node Directory (HNF) with Direct Memory/Cache Transfer (DMT/DCT)
  system.directory = SimpleDirectory(
      system.ruby.network,
      cache_line_size=system.cache_line_size,
      clk_domain=system.clk_domain,
      addr_ranges=[AllMemory],
  )
  system.directory.ruby_system = system.ruby

  # Per-core CHI clusters: split L1I + L1D -> private inclusive L2 -> HNF
  clusters = []
  controllers = []
  for i, core in enumerate(system.cores):
    cl = SubSystem()
    cl.icache = L1CacheController(
        size=args.l1i_size,
        assoc=4,
        network=system.ruby.network,
        requires_send_evicts=False,
        cache_line_size=system.cache_line_size,
        target_isa=ISA.RISCV,
        clk_domain=system.cpu_clk_domain,
    )
    cl.dcache = L1CacheController(
        size=args.l1d_size,
        assoc=4,
        network=system.ruby.network,
        requires_send_evicts=False,
        cache_line_size=system.cache_line_size,
        target_isa=ISA.RISCV,
        clk_domain=system.cpu_clk_domain,
    )
    cl.l2cache = L2CacheController(
        size=args.l2_size,
        assoc=8,
        network=system.ruby.network,
        cache_line_size=system.cache_line_size,
        clk_domain=system.clk_domain,
    )

    cl.icache.sequencer = RubySequencer(
        version=2 * i,
        dcache=NULL,
        clk_domain=system.cpu_clk_domain,
        ruby_system=system.ruby,
    )
    cl.dcache.sequencer = RubySequencer(
        version=2 * i + 1,
        dcache=cl.dcache.cache,
        clk_domain=system.cpu_clk_domain,
        ruby_system=system.ruby,
    )

    cl.icache.ruby_system = system.ruby
    cl.dcache.ruby_system = system.ruby
    cl.l2cache.ruby_system = system.ruby

    # Connect PyMTL3 core RequestPorts directly to Ruby CHI sequencers
    core.imem = cl.icache.sequencer.in_ports
    core.dmem = cl.dcache.sequencer.in_ports

    # Wire CHI downstream routing: L1I/L1D -> L2 -> Directory (HNF)
    cl.icache.downstream_destinations = [cl.l2cache]
    cl.dcache.downstream_destinations = [cl.l2cache]
    cl.l2cache.downstream_destinations = [system.directory]

    clusters.append(cl)
    controllers.extend([cl.icache, cl.dcache, cl.l2cache])

  system.core_clusters = clusters

  # Slave Node Memory Controller (SNF) -> DDR3 DRAM
  system.chi_mem_ctrl = MemoryController(
      system.ruby.network, [mem_range], system.mem_ctrl.port
  )
  system.chi_mem_ctrl.ruby_system = system.ruby
  system.directory.downstream_destinations = [system.chi_mem_ctrl]

  system.ruby.num_of_sequencers = args.num_cores * 2
  system.ruby.network.connectControllers(
      controllers + [system.directory, system.chi_mem_ctrl]
  )
  system.ruby.network.setup_buffers()

  # System functional port proxy
  system.ruby.sys_port_proxy = RubyPortProxy(ruby_system=system.ruby)
  system.system_port = system.ruby.sys_port_proxy.in_ports

  return system


def main():
  parser = argparse.ArgumentParser(
      description="Multicore PyMTL3 RTL RV64GC + gem5 Ruby CHI co-simulation"
  )
  parser.add_argument("--num-cores", type=int, default=4)
  parser.add_argument("--hex-image", required=True)
  parser.add_argument("--expected-json", default="")
  parser.add_argument("--entry-pc", type=lambda x: int(x, 0), default=0x1000)
  parser.add_argument("--cpu-clock", default="2GHz")
  parser.add_argument("--sys-clock", default="2GHz")
  parser.add_argument("--l1i-size", default="32KiB")
  parser.add_argument("--l1d-size", default="32KiB")
  parser.add_argument("--l2-size", default="256KiB")
  parser.add_argument("--max-cycles", type=int, default=200000)
  args = parser.parse_args()

  system = build_multicore_chi_system(args)
  root = Root(full_system=False, system=system)
  m5.instantiate()

  print(
      f"[PyMTL3 + gem5 Ruby CHI] Starting {args.num_cores}-core RV64GC "
      f"co-simulation (image={args.hex_image})..."
  )

  # Run until every core has halted cleanly
  while not all(core.isDone() for core in system.cores):
    ev = m5.simulate()
    cause = ev.getCause()
    print(f"  [tick={m5.curTick()}] Simulation event: {cause}")
    if "limit reached" in cause or "user interrupt" in cause:
      break

  m5.stats.dump()

  # Report per-core metrics and verify outputs
  print("\n=== Per-Core PyMTL3 RV64GC Co-Simulation Summary ===")
  all_ok = True
  for i, core in enumerate(system.cores):
    cyc = core.getCycleCount()
    insts = core.getCommittedInsts()
    ipc = (insts / cyc) if cyc else 0.0
    outs = core.getStreamOutputs("proc2mngr")
    print(
        f"  Core {i}: done={core.isDone()} cycles={cyc} "
        f"insts={insts} IPC={ipc:.3f} proc2mngr={outs}"
    )
    if not core.isDone():
      all_ok = False

  # Functional coherent memory readback from SharedResults @ 0x20000
  c0 = system.cores[0]
  magic = c0.readMemDoubleWord(0x20000)
  ncores_mem = c0.readMemDoubleWord(0x20008)
  lock_sum = c0.readMemDoubleWord(0x20010)
  amo_cnt = c0.readMemDoubleWord(0x20018)
  gdot_int = c0.readMemDoubleWord(0x20020)
  gdot_f64 = struct.unpack("<d", struct.pack("<Q", c0.readMemDoubleWord(0x20028)))[0]
  gsqrt_f64 = struct.unpack("<d", struct.pack("<Q", c0.readMemDoubleWord(0x20030)))[0]

  print("\n=== Coherent Ruby CHI Shared Memory Verification (@ 0x20000) ===")
  print(f"  magic                  = 0x{magic:016x}")
  print(f"  num_cores              = {ncores_mem}")
  print(f"  atomic_lock_sum (LR/SC)= {lock_sum}")
  print(f"  atomic_cnt (AMOADD.D)  = {amo_cnt}")
  print(f"  global_dot (f64 / int) = {gdot_f64:.6f} / {gdot_int}")
  print(f"  global_sqrt (fsqrt.d)  = {gsqrt_f64:.10f}")

  if args.expected_json:
    with open(args.expected_json, "r", encoding="utf-8") as f:
      exp = json.load(f)
    assert magic == exp["magic"], f"Magic mismatch: {magic:#x} != {exp['magic']:#x}"
    assert ncores_mem == exp["num_cores"]
    assert lock_sum == exp["atomic_lock_sum"], (
        f"Spinlock sum mismatch: {lock_sum} != {exp['atomic_lock_sum']}"
    )
    assert amo_cnt == exp["atomic_fetch_add_count"], (
        f"Atomic count mismatch: {amo_cnt} != {exp['atomic_fetch_add_count']}"
    )
    assert gdot_int == exp["global_dot_int"], (
        f"Global dot mismatch: {gdot_int} != {exp['global_dot_int']}"
    )
    assert math.isclose(gdot_f64, exp["global_dot_f64"], rel_tol=1e-12)
    assert math.isclose(gsqrt_f64, exp["global_sqrt_f64"], rel_tol=1e-12)
    for i, core in enumerate(system.cores):
      outs = core.getStreamOutputs("proc2mngr")
      assert outs == [exp["per_core_proc2mngr"][i]], (
          f"Core {i} proc2mngr mismatch: {outs} != {[exp['per_core_proc2mngr'][i]]}"
      )
    print("\nALL MULTICORE RV64GC + GEM5 RUBY CHI CHECKS PASSED BIT-EXACT!")

  if not all_ok:
    sys.exit(1)


if __name__ == "__m5_main__" or __name__ == "__main__":
  main()
