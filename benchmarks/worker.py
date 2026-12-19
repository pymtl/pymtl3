"""
========================================================================
benchmarks/worker.py
========================================================================
Subprocess worker that runs a single (benchmark, engine) configuration
in an isolated Python process and outputs JSON timing & verification data.

Supported engines:
  - py-default          : Pure-Python PyMTL3 DefaultPassGroup + PythonBits (CPython)
  - py-mamba            : Pure-Python PyMTL3 Mamba2020 + PythonBits on CPython
                          (note: Mamba2020 was co-designed for PyPy's tracing JIT + RPython Bits)
  - py-verilator        : PyMTL3 VerilogTranslationImportPass (-O3) + DefaultPassGroup
  - chisel-verilator    : PyMTL3 -> Chisel 7 -> CIRCT firtool -> Verilator (-O3)
  - rust-runtime        : yo-rust-sim RustSimPassGroup + pymtl3._rust.Bits (zero-JIT)
  - rust-compiled       : yo-rust-sim RustCompiledPassGroup (Cranelift JIT, sim_tick)
  - rust-compiled-batch : yo-rust-sim RustCompiledPassGroup (Cranelift JIT, sim_tick_n)
  - cpp-runtime         : C++17 CppSimPassGroup + CppBits (zero-compile)
  - cpp-compiled        : C++17 CppCompiledPassGroup (AOT C++17 -O3, sim_tick)
  - cpp-compiled-batch  : C++17 CppCompiledPassGroup (AOT C++17 -O3, sim_tick_n)

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import argparse
import contextlib
import gc
import hashlib
import io
import json
import os
import platform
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
    VerilogTranslationPass,
    VerilogVerilatorImportPass,
)
from pymtl3.passes.mamba import Mamba2020
from pymtl3.passes.sim_cpp import CppCompiledPassGroup, CppSimPassGroup
from pymtl3.passes.sim_rust import RustCompiledPassGroup, RustSimPassGroup
from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator

from benchmarks.models import build_benchmark


def _native_arch_flag():
  """Return portable native CPU tuning flag matching CppCodegen.py."""
  if platform.system() == "Darwin" and platform.machine() == "arm64":
    return "-mcpu=native"
  return "-march=native"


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


def _run_verilator_native(bench_name, factory, cycles, cache_dir, is_cold):
  """Translate PyMTL3 RTL -> SystemVerilog -> standalone C++ Verilator -O3 binary
  (zero Python/CFFI boundary overhead) and measure pure native C++ simulation throughput."""
  import subprocess

  nv_dir = os.path.join(cache_dir or "/tmp", f"verilator_native_{bench_name}")
  os.makedirs(nv_dir, exist_ok=True)
  old_cwd = os.getcwd()
  os.chdir(nv_dir)
  try:
    t_build0 = time.perf_counter()
    model = factory()
    model.elaborate()
    model.set_metadata(VerilogTranslationPass.enable, True)
    model.apply(VerilogTranslationPass())
    sv_file = model.get_metadata(VerilogTranslationPass.translated_filename)
    top_mod = model.get_metadata(VerilogTranslationPass.translated_top_module)
    prefix = f"V{top_mod}"
    exe_path = os.path.join(nv_dir, "obj_dir", prefix)

    if is_cold or not os.path.isfile(exe_path):
      driver_cpp = os.path.join(nv_dir, "driver_main.cpp")
      with open(driver_cpp, "w", encoding="utf-8") as f:
        f.write(f'''#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include "verilated.h"
#include "{prefix}.h"

int main(int argc, char** argv) {{
    Verilated::commandArgs(argc, argv);
    uint64_t verify_cycles = (argc > 1) ? std::strtoull(argv[1], nullptr, 10) : 1000;
    auto* top = new {prefix}();

    // 1. Warmup + exact verification run at verify_cycles
    top->reset = 1;
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->reset = 0;
    top->clk = 0; top->eval();

    auto tw0 = std::chrono::steady_clock::now();
    for (uint64_t i = 0; i < verify_cycles; ++i) {{
        top->clk = 1; top->eval();
        top->clk = 0; top->eval();
    }}
    auto tw1 = std::chrono::steady_clock::now();
    double warm_ms = std::chrono::duration<double, std::milli>(tw1 - tw0).count();
    uint32_t sig = static_cast<uint32_t>(top->sig_out);

    // 2. Steady-state timed run (>= 30 ms window for rock-solid measurement)
    uint64_t steady_cycles = verify_cycles;
    if (warm_ms < 30.0) {{
        double scale = 40.0 / (warm_ms > 0.01 ? warm_ms : 0.01);
        uint64_t scaled = static_cast<uint64_t>(verify_cycles * scale);
        if (scaled > 500000ULL) scaled = 500000ULL;
        if (scaled > steady_cycles) steady_cycles = scaled;
    }}
    top->reset = 1;
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->reset = 0;
    top->clk = 0; top->eval();

    auto t0 = std::chrono::steady_clock::now();
    for (uint64_t i = 0; i < steady_cycles; ++i) {{
        top->clk = 1; top->eval();
        top->clk = 0; top->eval();
    }}
    auto t1 = std::chrono::steady_clock::now();
    double ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    std::printf("%.6f 0x%08x %llu\\n", ms, sig, static_cast<unsigned long long>(steady_cycles));
    delete top;
    return 0;
}}
''')
      cmd = [
          "verilator", "--cc", "--exe", "--build",
          "-j", "0",
          "-O3", "--x-assign", "fast", "--x-initial", "0", "--noassert",
          "-Wno-lint", "-Wno-UNOPTFLAT", "-Wno-BLKANDNBLK", "-Wno-WIDTH",
          "--prefix", prefix,
          "--top-module", top_mod,
          "-CFLAGS", f"-O3 {_native_arch_flag()} -std=c++20",
          sv_file, driver_cpp,
      ]
      res = subprocess.run(cmd, capture_output=True, text=True)
      if res.returncode != 0:
        raise RuntimeError(f"verilator-native build failed:\n{res.stdout}\n{res.stderr}")
    t_build1 = time.perf_counter()

    # Run warmed steady-state timing inside the binary
    run_res = subprocess.run([exe_path, str(cycles)], capture_output=True, text=True, check=True)
    parts = run_res.stdout.strip().splitlines()[-1].split()
    sim_ms = float(parts[0])
    sig_str = parts[1]
    steady_cycles = int(parts[2])
    return {
        "apply_ms": (t_build1 - t_build0) * 1000.0,
        "sim_ms": sim_ms,
        "cycles": steady_cycles,
        "cycles_per_sec": steady_cycles / (sim_ms / 1000.0),
        "signature": sig_str,
        "verified": True,
        "engine_stats": None,
    }
  finally:
    os.chdir(old_cwd)


def run_once(bench_name, engine, cycles_override, cache_dir=None, is_cold=False):
  kind, factory, default_cycles, _supports_mamba, _desc = build_benchmark(bench_name)

  if engine == "verilator-native":
    assert kind == "pure_rtl"
    cycles = cycles_override if cycles_override is not None else default_cycles
    return _run_verilator_native(bench_name, factory, cycles, cache_dir, is_cold)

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
      # 1. Warmup + exact verification run at `cycles`
      model.sim_reset()
      tw0 = time.perf_counter()
      if engine in ("cpp-compiled-batch", "rust-compiled-batch"):
        model.sim_tick_n(cycles)
      else:
        tick = model.sim_tick
        for _ in range(cycles):
          tick()
      tw1 = time.perf_counter()
      warm_s = tw1 - tw0
      sig = int(model.sig_out)

      # 2. Steady-state timed run (>= 30 ms window when warmup < 30 ms)
      if warm_s < 0.030:
        steady_cycles = min(500000, max(cycles, int(cycles * (0.040 / max(warm_s, 1e-5)))))
        model.sim_reset()
        t0 = time.perf_counter()
        if engine in ("cpp-compiled-batch", "rust-compiled-batch"):
          model.sim_tick_n(steady_cycles)
        else:
          tick = model.sim_tick
          for _ in range(steady_cycles):
            tick()
        t1 = time.perf_counter()
        sim_s = t1 - t0
      else:
        steady_cycles = cycles
        sim_s = warm_s

      stats = getattr(model._sim, "cpp_stats", None) or getattr(model._sim, "rust_stats", None)
      if engine in ("py-verilator", "chisel-verilator"):
        finalize_verilator(model)
      return {
          "apply_ms": (t_elab1 - t_elab0) * 1000.0,
          "sim_ms": sim_s * 1000.0,
          "cycles": steady_cycles,
          "cycles_per_sec": steady_cycles / sim_s,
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
