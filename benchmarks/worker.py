"""
========================================================================
benchmarks/worker.py
========================================================================
Subprocess worker that runs a single (benchmark, engine) configuration
in an isolated Python process and outputs JSON timing & verification data.
"""
import argparse
import gc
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
from pymtl3.passes.backends.verilog import (
    VerilogTranslationImportPass,
    VerilogVerilatorImportPass,
)
from pymtl3.passes.mamba import Mamba2020
from pymtl3.passes.sim_cpp import CppCompiledPassGroup, CppSimPassGroup
from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator

from benchmarks.models import build_benchmark


def get_pass_group(engine, cache_dir=None):
  if engine in ("py-default", "py-verilator"):
    return DefaultPassGroup(linetrace=False)
  if engine == "py-mamba":
    return Mamba2020(print_line_trace=False)
  if engine == "cpp-runtime":
    return CppSimPassGroup(linetrace=False)
  if engine in ("cpp-compiled", "cpp-compiled-batch"):
    return CppCompiledPassGroup(linetrace=False, cache_dir=cache_dir)
  raise ValueError(f"Unknown engine: {engine}")


def run_once(bench_name, engine, cycles_override, cache_dir=None):
  kind, factory, default_cycles, _supports_mamba, _desc = build_benchmark(bench_name)

  gc.collect()
  old_cwd = os.getcwd()
  if engine == "py-verilator":
    vl_dir = os.path.join(cache_dir or "/tmp", f"verilator_{bench_name}")
    os.makedirs(vl_dir, exist_ok=True)
    os.chdir(vl_dir)

  try:
    t_elab0 = time.perf_counter()
    if kind == "pure_rtl":
      model = factory()
      if engine == "py-verilator":
        model.elaborate()
        model.set_metadata(VerilogTranslationImportPass.enable, True)
        model.set_metadata(VerilogVerilatorImportPass.fast, True)
        model = VerilogTranslationImportPass()(model)
      pg = get_pass_group(engine, cache_dir=cache_dir)
      model.apply(pg)
      t_elab1 = time.perf_counter()

      cycles = cycles_override if cycles_override is not None else default_cycles
      model.sim_reset()

      t0 = time.perf_counter()
      if engine == "cpp-compiled-batch":
        model.sim_tick_n(cycles)
      else:
        tick = model.sim_tick
        for _ in range(cycles):
          tick()
      t1 = time.perf_counter()

      sig = int(model.sig_out)
      stats = getattr(model._sim, "cpp_stats", None)
      if engine == "py-verilator":
        finalize_verilator(model)
      return {
          "apply_ms": (t_elab1 - t_elab0) * 1000.0,
          "sim_ms": (t1 - t0) * 1000.0,
          "cycles": cycles,
          "cycles_per_sec": cycles / (t1 - t0),
          "signature": f"0x{sig:08x}",
          "verified": True,
          "cpp_stats": stats,
      }

    elif kind == "proc":
      model, ubmark = factory()
      mem_image = ubmark.gen_mem_image()
      if engine == "py-verilator":
        model.elaborate()
        model.proc.set_metadata(VerilogTranslationImportPass.enable, True)
        model.proc.set_metadata(VerilogVerilatorImportPass.fast, True)
        model = VerilogTranslationImportPass()(model)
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
      # Suppress ubmark.verify stdout
      import io, contextlib
      with contextlib.redirect_stdout(io.StringIO()):
        ok = bool(ubmark.verify(model.mem.mem.mem))
      # Compute deterministic memory hash for cross-engine signature check
      import hashlib
      raw_mem = model.mem.mem.mem
      if isinstance(raw_mem, (bytes, bytearray, memoryview)):
        sig_hex = hashlib.sha256(bytes(raw_mem)).hexdigest()[:16]
      else:
        sig_val = 0
        for addr, val in sorted(raw_mem.items()):
          sig_val = ((sig_val * 1315423911) ^ (int(addr) << 8) ^ int(val)) & 0xffffffff
        sig_hex = f"{sig_val:08x}"
      stats = getattr(model._sim, "cpp_stats", None)
      if engine == "py-verilator":
        finalize_verilator(model)
      return {
          "apply_ms": (t_elab1 - t_elab0) * 1000.0,
          "sim_ms": (t1 - t0) * 1000.0,
          "cycles": cycles,
          "cycles_per_sec": cycles / (t1 - t0),
          "signature": f"0x{sig_hex}:{cycles}",
          "verified": ok,
          "cpp_stats": stats,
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

  # First run (also measures cold compile time for cpp-compiled)
  first = run_once(args.bench, args.engine, args.cycles, cache_dir=args.cache_dir)

  # Steady-state timed repeats
  sim_times = []
  apply_times = []
  for _ in range(args.repeats):
    r = run_once(args.bench, args.engine, args.cycles, cache_dir=args.cache_dir)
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
      "cpp_stats": first["cpp_stats"],
  }
  print(json.dumps(out))


if __name__ == "__main__":
  main()
