#!/usr/bin/env python3
"""
========================================================================
generate_simobjects.py
========================================================================
Generates gem5 EXTRAS SimObject packages for:
  1. `PyMTLRV64GCCore` - PyMTL3 RTL RV64GC processor (using PyMTL3's own
                         `sim_cpp` standalone C++17 pass by default, or
                         `verilator` / `python_ipc`).
  2. `PyMTLProcCL`     - PyMTL3 CL TinyRV0 processor (using `python_ipc`,
                         demonstrating live CL co-simulation with gem5).

Usage:
  PYMTL_CPP_BITS=1 python examples/ex05_gem5_cosim/generate_simobjects.py \
      --out-dir build_gem5_cosim --rtl-backend sim_cpp

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import argparse
import os

from examples.ex03_proc.ProcCL import ProcCL
from examples.ex05_gem5_cosim.rv64gc import RV64GCCoreRTL
from pymtl3.passes.backends.gem5 import Gem5SimObjectPass


def generate_all(out_dir: str, rtl_backend: str = "auto", cl_backend: str = "python_ipc"):
  out_dir = os.path.abspath(out_dir)
  os.makedirs(out_dir, exist_ok=True)

  # 1. Generate PyMTLRV64GCCore (RTL RV64GC -> gem5 SimObject)
  rv64_dir = os.path.join(out_dir, "pymtl_rv64gc_core")
  rv64 = RV64GCCoreRTL(default_reset_pc=0x1000)
  rv64.elaborate()
  rv64.set_metadata(Gem5SimObjectPass.enable, True)
  rv64.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLRV64GCCore")
  rv64.set_metadata(Gem5SimObjectPass.output_dir, rv64_dir)
  rv64.set_metadata(Gem5SimObjectPass.backend, rtl_backend)
  rv64.apply(Gem5SimObjectPass())
  rv64_backend_used = rv64.get_metadata(Gem5SimObjectPass.backend_used)

  # 2. Generate PyMTLProcCL (CL TinyRV0 -> gem5 SimObject)
  cl_dir = os.path.join(out_dir, "pymtl_proc_cl")
  proc_cl = ProcCL()
  proc_cl.elaborate()
  proc_cl.set_metadata(Gem5SimObjectPass.enable, True)
  proc_cl.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcCL")
  proc_cl.set_metadata(Gem5SimObjectPass.output_dir, cl_dir)
  proc_cl.set_metadata(Gem5SimObjectPass.backend, cl_backend)
  proc_cl.apply(Gem5SimObjectPass())
  cl_backend_used = proc_cl.get_metadata(Gem5SimObjectPass.backend_used)

  print(f"[PyMTL3 -> gem5] Generated PyMTLRV64GCCore (backend={rv64_backend_used}) -> {rv64_dir}")
  print(f"[PyMTL3 -> gem5] Generated PyMTLProcCL     (backend={cl_backend_used}) -> {cl_dir}")
  print(f"\nCompile into gem5 (NULL ISA + Ruby CHI) with:")
  print(f"  scons defconfig build/NULL_PYMTL3_CHI build_opts/NULL EXTRAS={rv64_dir}:{cl_dir}")
  print(f"  scons setconfig build/NULL_PYMTL3_CHI RUBY_PROTOCOL_MI_example=n RUBY_PROTOCOL_CHI=y PROTOCOL=\\\"CHI\\\"")
  print(f"  scons build/NULL_PYMTL3_CHI/gem5.opt -j$(nproc) EXTRAS={rv64_dir}:{cl_dir}")
  return rv64_dir, cl_dir


def main():
  parser = argparse.ArgumentParser(description="Generate PyMTL3 gem5 SimObjects")
  parser.add_argument("--out-dir", default="build_gem5_cosim")
  parser.add_argument(
      "--rtl-backend",
      default="auto",
      choices=("auto", "sim_cpp", "verilator", "python_ipc", "python_embed"),
  )
  parser.add_argument(
      "--cl-backend",
      default="python_ipc",
      choices=("python_ipc", "python_embed"),
  )
  args = parser.parse_args()
  generate_all(args.out_dir, args.rtl_backend, args.cl_backend)


if __name__ == "__main__":
  main()
