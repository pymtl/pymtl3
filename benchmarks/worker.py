"""
========================================================================
benchmarks/worker.py
========================================================================
Subprocess worker that runs a single (benchmark, engine) configuration
in an isolated Python process and outputs JSON timing & verification data.

Supported engines:
  - py-default          : Pure-Python PyMTL3 DefaultPassGroup + PythonBits
  - py-mamba            : Pure-Python PyMTL3 Mamba2020 + PythonBits
  - py-verilator        : PyMTL3 VerilogTranslationImportPass (-O3) + DefaultPassGroup
  - chisel-verilator    : PyMTL3 -> Chisel 7 -> CIRCT firtool -> Verilator (-O3)
  - rust-runtime        : yo-rust-sim RustSimPassGroup + pymtl3._rust.Bits (zero-JIT)
  - rust-compiled       : yo-rust-sim RustCompiledPassGroup (Cranelift JIT, sim_tick)
  - rust-compiled-batch : yo-rust-sim RustCompiledPassGroup (Cranelift JIT, sim_tick_n)
  - cpp-runtime         : C++17 CppSimPassGroup + CppBits (zero-compile)
  - cpp-compiled        : C++17 CppCompiledPassGroup (AOT C++17 -O3, sim_tick)
  - cpp-compiled-batch  : C++17 CppCompiledPassGroup (AOT C++17 -O3, sim_tick_n)
"""
import argparse
import contextlib
import gc
import hashlib
import io
import json
import os
import statistics
import sys
import time

# Ensure repo root is on sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
  sys.path.insert(0, REPO_ROOT)

from pymtl3 import DefaultPassGroup
from pymtl3.passes.backends.chisel import translate_chisel_and_import_verilator
from pymtl3.passes.backends.verilog import (
    VerilogTranslationImportPass,
    VerilogVerilatorImportPass,
)
from pymtl3.passes.mamba import Mamba2020
from pymtl3.passes.sim_cpp import CppCompiledPassGroup, CppSimPassGroup
from pymtl3.passes.sim_rust import RustCompiledPassGroup, RustSimPassGroup
from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator

from benchmarks.models import build_benchmark


def get_pass_group(engine, cache_dir=None):
  if engine in ("py-default", "py-verilator", "chisel-verilator"):
    return DefaultPassGroup(linetrace=False)
  if engine == "py-mamba":
    return Mamba2020(print_line_trace=False)
  if engine == "rust-runtime":
    return RustSimPassGroup(linetrace=False)
  if engine in ("rust-compiled", "rust-compiled-batch"):
    return RustCompiledPassGroup(linetrace=False)
  if engine == "cpp-runtime":
    return CppSimPassGroup(linetrace=False)
  if engine in ("cpp-compiled", "cpp-compiled-batch"):
    return CppCompiledPassGroup(linetrace=False, cache_dir=cache_dir)
  raise ValueError(f"Unknown engine: {engine}")


def run_once(bench_name, engine, cycles_override, cache_dir=None, is_cold=False):
  kind, factory, default_cycles, _supports_mamba, _desc = build_benchmark(bench_name)

  gc.collect()
  old_cwd = os.getcwd()
  if engine == "py-verilator":
    vl_dir = os.path.join(cache_dir or "/tmp", f"verilator_{bench_name}")
    os.makedirs(vl_dir, exist_ok=True)
    os.chdir(vl_dir)
  chisel_dir = os.path.join(cache_dir or "/tmp", f"chisel_{bench_name}")

  try:
    t_elab0 = time.perf_counter()
    if kind == "pure_rtl":
      model = factory()
      if engine == "py-verilator":
        model.elaborate()
        model.set_metadata(VerilogTranslationImportPass.enable, True)
        model.set_metadata(VerilogVerilatorImportPass.fast, True)
        model = VerilogTranslationImportPass()(model)
      elif engine == "chisel-verilator":
        model.elaborate()
        model, _sv, _sc = translate_chisel_and_import_verilator(
            model, work_dir=chisel_dir, fast=True, reuse_sv=(not is_cold)
        )
      pg = get_pass_group(engine, cache_dir=cache_dir)
      model.apply(pg)
      t_elab1 = time.perf_counter()

      cycles = cycles_override if cycles_override is not None else default_cycles
      model.sim_reset()

      t0 = time.perf_counter()
      if engine in ("cpp-compiled-batch", "rust-compiled-batch"):
        model.sim_tick_n(cycles)
      else:
        tick = model.sim_tick
        for _ in range(cycles):
          tick()
      t1 = time.perf_counter()

      sig = int(model.sig_out)
      stats = getattr(model._sim, "cpp_stats", None) or getattr(model._sim, "rust_stats", None)
      if engine in ("py-verilator", "chisel-verilator"):
        finalize_verilator(model)
      return {
          "apply_ms": (t_elab1 - t_elab0) * 1000.0,
          "sim_ms": (t1 - t0) * 1000.0,
          "cycles": cycles,
          "cycles_per_sec": cycles / (t1 - t0),
          "signature": f"0x{sig:08x}",
          "verified": True,
          "engine_stats": stats,
      }

    elif kind == "proc":
      model, ubmark = factory()
      mem_image = ubmark.gen_mem_image()
      if engine == "py-verilator":
        model.elaborate()
        model.proc.set_metadata(VerilogTranslationImportPass.enable, True)
        model.proc.set_metadata(VerilogVerilatorImportPass.fast, True)
        model = VerilogTranslationImportPass()(model)
      elif engine == "chisel-verilator":
        model.elaborate()
        model, _sv, _sc = translate_chisel_and_import_verilator(
            model, target_comp=model.proc, work_dir=chisel_dir, fast=True,
            reuse_sv=(not is_cold),
        )
      pg = get_pass_group(engine, cache_dir=cache_dir)
      model.apply(pg)
      t_elab1 = time.perf_counter()

      model.load(mem_image)
      model.sim_reset()

      t0 = time.perf_counter()
      tick = model.sim_tick
      done = model.done
      cyc_fn = model.sim_cycle_count
      while not done() and cyc_fn() < 20000:
        tick()
      t1 = time.perf_counter()

      cycles = cyc_fn()
      with contextlib.redirect_stdout(io.StringIO()):
        ok = bool(ubmark.verify(model.mem.mem.mem))
      # Compute deterministic memory hash for cross-engine signature check
      raw_mem = model.mem.mem.mem
      if isinstance(raw_mem, (bytes, bytearray, memoryview)):
        sig_hex = hashlib.sha256(bytes(raw_mem)).hexdigest()[:16]
      else:
        sig_val = 0
        for addr, val in sorted(raw_mem.items()):
          sig_val = ((sig_val * 1315423911) ^ (int(addr) << 8) ^ int(val)) & 0xffffffff
        sig_hex = f"{sig_val:08x}"
      stats = getattr(model._sim, "cpp_stats", None) or getattr(model._sim, "rust_stats", None)
      if engine in ("py-verilator", "chisel-verilator"):
        finalize_verilator(model)
      return {
          "apply_ms": (t_elab1 - t_elab0) * 1000.0,
          "sim_ms": (t1 - t0) * 1000.0,
          "cycles": cycles,
          "cycles_per_sec": cycles / (t1 - t0),
          "signature": f"0x{sig_hex}:{cycles}",
          "verified": ok,
          "engine_stats": stats,
      }

    raise ValueError(f"Unknown benchmark kind: {kind}")
  finally:
    os.chdir(old_cwd)


def main():
  p = argparse.ArgumentParser()
  p.add_argument("--bench", required=True)
  p.add_argument("--engine", required=True)
  p.add_argument("--repeats", type=int, default=3)
  p.add_argument("--cycles", type=int, default=None)
  p.add_argument("--cache-dir", default=None)
  args = p.parse_args()

  # First run (also measures cold compile / elaboration time)
  first = run_once(
      args.bench, args.engine, args.cycles, cache_dir=args.cache_dir, is_cold=True
  )

  # Steady-state timed repeats
  sim_times = []
  apply_times = []
  for _ in range(args.repeats):
    r = run_once(
        args.bench, args.engine, args.cycles, cache_dir=args.cache_dir, is_cold=False
    )
    assert r["signature"] == first["signature"], (
        f"Non-deterministic signature: {r['signature']} != {first['signature']}"
    )
    sim_times.append(r["sim_ms"])
    apply_times.append(r["apply_ms"])

  med_sim_ms = statistics.median(sim_times)
  med_apply_ms = statistics.median(apply_times)
  cycles = first["cycles"]

  out = {
      "bench": args.bench,
      "engine": args.engine,
      "cycles": cycles,
      "cold_apply_ms": round(first["apply_ms"], 2),
      "warm_apply_ms": round(med_apply_ms, 2),
      "sim_ms": round(med_sim_ms, 3),
      "cycles_per_sec": round(cycles / (med_sim_ms / 1000.0), 1),
      "signature": first["signature"],
      "verified": first["verified"],
      "engine_stats": first["engine_stats"],
  }
  print(json.dumps(out))


if __name__ == "__main__":
  main()
