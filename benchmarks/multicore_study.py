#!/usr/bin/env python3
"""
========================================================================
benchmarks/multicore_study.py
========================================================================
Reproduces the classic Mamba (DAC 2018, Section 5 & Figure 4) RISC-V
Multicore scalability case study across 1, 2, 4, 8, 16, and 32 five-stage
pipelined RTL RISC-V cores (`ProcRTL` + `NullXcelRTL` + `SimpleMemRTL`)
running a parallel integer matrix multiplication kernel.

Measures for every core count C in {1, 2, 4, 8, 16, 32} and every engine:
  - Elaboration time (`elab_ms`) and cold pass/compile time (`cold_apply_ms`)
  - Steady-state simulation throughput (`cycles_per_sec`, median of 3 runs,
    each >= 30 ms after explicit warmup)
  - Scaled throughput (`core_cycles_per_sec = cycles_per_sec * C`) matching
    Mamba DAC 2018 Figure 4(c)
  - Bit-exact verification of `sig_out` and `total_commits` at `verify_cycles`
  - Model kernel code footprint (`code_bytes`) and rolled batch counts

Usage:
  .venv/bin/python benchmarks/multicore_study.py

Author : Moyang Wang
  Date : Dec 16, 2026
"""
import argparse
import glob
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
  sys.path.insert(0, REPO_ROOT)


CORE_COUNTS = [1, 2, 4, 8, 16, 32]

ENGINES = [
    ("py-default",          {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-mamba",            {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-verilator",        {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("verilator-native",    {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("rust-compiled",       {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"}),
    ("rust-compiled-batch", {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"}),
    ("cpp-compiled",        {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
    ("cpp-compiled-batch",  {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
]


def _native_arch_flag():
  """Return portable native CPU tuning flag matching CppCodegen.py."""
  if platform.system() == "Darwin" and platform.machine() == "arm64":
    return "-mcpu=native"
  return "-march=native"


def _get_text_bytes(paths):
  """Sum executable text section bytes across Mach-O (macOS) or ELF (Linux) object files."""
  total = 0
  is_darwin = platform.system() == "Darwin"
  for p in paths:
    if not os.path.isfile(p):
      continue
    try:
      if is_darwin:
        out = subprocess.check_output(["size", "-m", p], text=True, stderr=subprocess.DEVNULL)
        for ln in out.splitlines():
          if "Section __text:" in ln:
            total += int(ln.split("Section __text:")[1].strip().split()[0])
      else:
        out = subprocess.check_output(["size", "-A", p], text=True, stderr=subprocess.DEVNULL)
        for ln in out.splitlines():
          parts = ln.split()
          if len(parts) >= 2 and parts[0].startswith(".text"):
            total += int(parts[1])
    except Exception:
      pass
  return total


def _worker_main(num_cores, engine, repeats, cache_dir, verify_cycles):
  import gc
  from pymtl3 import DefaultPassGroup
  from pymtl3.passes.backends.verilog import (
      VerilogTranslationImportPass,
      VerilogTranslationPass,
  )
  from pymtl3.passes.mamba import Mamba2020
  from pymtl3.passes.sim_cpp import CppCompiledPassGroup
  from pymtl3.passes.sim_rust import RustCompiledPassGroup
  from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator
  from benchmarks.multicore_riscv import MultiCoreRiscvTop

  # Measure elaboration latency cleanly
  t_e0 = time.perf_counter()
  m_elab = MultiCoreRiscvTop(num_cores=num_cores)
  m_elab.elaborate()
  elab_ms = (time.perf_counter() - t_e0) * 1000.0
  del m_elab
  gc.collect()

  if engine == "verilator-native":
    nv_dir = os.path.join(cache_dir, f"vn_mc_{num_cores}")
    os.makedirs(nv_dir, exist_ok=True)
    old_cwd = os.getcwd()
    os.chdir(nv_dir)
    try:
      t0 = time.perf_counter()
      m = MultiCoreRiscvTop(num_cores=num_cores)
      m.elaborate()
      m.set_metadata(VerilogTranslationPass.enable, True)
      m.apply(VerilogTranslationPass())
      sv_file = m.get_metadata(VerilogTranslationPass.translated_filename)
      top_mod = m.get_metadata(VerilogTranslationPass.translated_top_module)
      prefix = f"V{top_mod}"
      exe_path = os.path.join(nv_dir, "obj_dir", prefix)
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
    uint32_t commits = static_cast<uint32_t>(top->total_commits);

    uint64_t steady_cycles = verify_cycles;
    if (warm_ms < 40.0) {{
        double scale = 55.0 / (warm_ms > 0.01 ? warm_ms : 0.01);
        uint64_t scaled = static_cast<uint64_t>(verify_cycles * scale);
        if (scaled > 2000000ULL) scaled = 2000000ULL;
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
    std::printf("%.6f 0x%08x %u %llu\\n", ms, sig, commits,
                static_cast<unsigned long long>(steady_cycles));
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
      subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
      cold_apply_ms = (time.perf_counter() - t0) * 1000.0 - elab_ms
      if cold_apply_ms < 0:
        cold_apply_ms = 0.0

      # Measure eval-only text size (excluding Verilator runtime verilated.o)
      root_objs = glob.glob(os.path.join(nv_dir, "obj_dir", f"{prefix}___024root*.o"))
      code_bytes = _get_text_bytes(root_objs)

      rates = []
      sig = None
      commits = None
      steady_n = verify_cycles
      for _ in range(repeats):
        out = subprocess.check_output([exe_path, str(verify_cycles)], text=True).strip()
        parts = out.split()
        ms = float(parts[0])
        sig = parts[1]
        commits = int(parts[2])
        steady_n = int(parts[3])
        rates.append(steady_n / (ms / 1000.0))

      med_cps = statistics.median(rates)
      return {
          "num_cores": num_cores,
          "engine": engine,
          "elab_ms": round(elab_ms, 2),
          "cold_apply_ms": round(cold_apply_ms, 2),
          "total_setup_ms": round(elab_ms + cold_apply_ms, 2),
          "cycles_per_sec": round(med_cps, 2),
          "core_cycles_per_sec": round(med_cps * num_cores, 2),
          "verify_cycles": verify_cycles,
          "steady_cycles": steady_n,
          "signature": sig,
          "total_commits": commits,
          "code_bytes": code_bytes,
          "rolled_batches": 0,
      }
    finally:
      os.chdir(old_cwd)

  # Python / py-verilator / Rust / C++ engines
  old_cwd = os.getcwd()
  work_dir = os.path.join(cache_dir, f"{engine}_mc_{num_cores}")
  os.makedirs(work_dir, exist_ok=True)
  if engine == "py-verilator":
    os.chdir(work_dir)
  try:
    t0 = time.perf_counter()
    m = MultiCoreRiscvTop(num_cores=num_cores)
    m.elaborate()
    t_after_elab = time.perf_counter()
    elab_ms = (t_after_elab - t0) * 1000.0

    if engine == "py-default":
      m.apply(DefaultPassGroup(linetrace=False))
    elif engine == "py-mamba":
      m.apply(Mamba2020(print_line_trace=False))
    elif engine == "py-verilator":
      m.set_metadata(VerilogTranslationImportPass.enable, True)
      from pymtl3.passes.backends.verilog import VerilogVerilatorImportPass
      m.set_metadata(VerilogVerilatorImportPass.vl_W_lint, False)
      m.set_metadata(VerilogVerilatorImportPass.vl_W_style, False)
      m.set_metadata(VerilogVerilatorImportPass.vl_W_fatal, False)
      m.set_metadata(VerilogVerilatorImportPass.vl_xinit, "zeros")
      m.set_metadata(VerilogVerilatorImportPass.c_flags, f"-O3 {_native_arch_flag()}")
      m = VerilogTranslationImportPass()(m)
      m.apply(DefaultPassGroup(linetrace=False))
    elif engine in ("rust-compiled", "rust-compiled-batch"):
      m.apply(RustCompiledPassGroup(linetrace=False))
    elif engine in ("cpp-compiled", "cpp-compiled-batch"):
      m.apply(CppCompiledPassGroup(linetrace=False, cache_dir=work_dir))
    else:
      raise ValueError(engine)

    cold_apply_ms = (time.perf_counter() - t_after_elab) * 1000.0

    use_batch = engine.endswith("-batch")

    def _run_n(n):
      m.sim_reset()
      t_s = time.perf_counter()
      if use_batch:
        m.sim_tick_n(n)
      else:
        tick = m.sim_tick
        for _ in range(n):
          tick()
      return time.perf_counter() - t_s

    # 1. Warmup + exact verification run at verify_cycles
    dt_warm = _run_n(verify_cycles)
    sig = f"0x{int(m.sig_out):08x}"
    commits = int(m.total_commits)

    # 2. Scale steady-state cycle count so each timed repeat takes >= 40 ms
    # (cap py-default/py-mamba on 32 cores so total study finishes in minutes)
    steady_n = verify_cycles
    warm_ms = dt_warm * 1000.0
    if warm_ms < 40.0:
      scale = 55.0 / max(warm_ms, 0.01)
      steady_n = min(int(verify_cycles * scale), 500_000)
      steady_n = max(steady_n, verify_cycles)
    elif engine in ("py-default", "py-mamba") and warm_ms > 500.0:
      # Already > 500 ms for verify_cycles; keep verify_cycles for steady-state
      steady_n = verify_cycles

    rates = []
    for _ in range(repeats):
      gc.collect()
      dt = _run_n(steady_n)
      rates.append(steady_n / dt)

    med_cps = statistics.median(rates)

    code_bytes = 0
    rolled_batches = 0
    if engine.startswith("rust-"):
      st = getattr(m._sim, "rust_stats", {})
      code_bytes = int(st.get("jit_code_bytes", 0))
      rolled_batches = int(st.get("rolled_batches", 0))
    elif engine.startswith("cpp-"):
      st = getattr(m._sim, "cpp_stats", {})
      rolled_batches = int(st.get("rolled_batches", 0))
      sos = glob.glob(os.path.join(work_dir, "*.so"))
      code_bytes = _get_text_bytes(sos)

    if engine == "py-verilator":
      finalize_verilator(m)

    return {
        "num_cores": num_cores,
        "engine": engine,
        "elab_ms": round(elab_ms, 2),
        "cold_apply_ms": round(cold_apply_ms, 2),
        "total_setup_ms": round(elab_ms + cold_apply_ms, 2),
        "cycles_per_sec": round(med_cps, 2),
        "core_cycles_per_sec": round(med_cps * num_cores, 2),
        "verify_cycles": verify_cycles,
        "steady_cycles": steady_n,
        "signature": sig,
        "total_commits": commits,
        "code_bytes": code_bytes,
        "rolled_batches": rolled_batches,
    }
  finally:
    os.chdir(old_cwd)


def fmt_rate(cps):
  if cps >= 1_000_000:
    return f"{cps / 1_000_000:.2f}M/s"
  if cps >= 1_000:
    return f"{cps / 1_000:.1f}K/s"
  return f"{cps:.0f}/s"


def main():
  p = argparse.ArgumentParser()
  p.add_argument("--cores", type=int, nargs="*", default=CORE_COUNTS)
  p.add_argument("--engines", nargs="*", default=None)
  p.add_argument("--repeats", type=int, default=3)
  p.add_argument("--verify-cycles", type=int, default=1000)
  p.add_argument("--out", default=os.path.join(REPO_ROOT, "benchmarks", "multicore_results.json"))
  # Internal single-worker mode
  p.add_argument("--_worker", action="store_true")
  p.add_argument("--_nc", type=int, default=1)
  p.add_argument("--_eng", type=str, default="")
  p.add_argument("--_cache", type=str, default="")
  args = p.parse_args()

  if args._worker:
    res = _worker_main(args._nc, args._eng, args.repeats, args._cache, args.verify_cycles)
    print(json.dumps(res))
    return

  cache_dir = tempfile.mkdtemp(prefix="pymtl3_mc_study_")
  selected = [
      (name, env) for name, env in ENGINES
      if args.engines is None or name in args.engines
  ]

  vl_ver = subprocess.check_output(["verilator", "--version"], text=True).strip()
  print("=" * 110)
  print("Mamba (DAC 2018) RISC-V Multicore Scalability Study (1..32 Five-Stage RTL Cores, Parallel Matmul)")
  print(f"Python {platform.python_version()} | {platform.machine()} | {vl_ver}")
  print("=" * 110)

  results = {
      "meta": {
          "python": platform.python_version(),
          "machine": platform.machine(),
          "platform": platform.platform(),
          "verilator": vl_ver,
          "verify_cycles": args.verify_cycles,
          "repeats": args.repeats,
          "cores": args.cores,
      },
      "runs": {},
  }

  try:
    for nc in args.cores:
      print(f"\n>>> num_cores = {nc}")
      results["runs"][str(nc)] = {}
      ref_sig = None
      ref_commits = None
      # Use fewer verify cycles on py-default/py-mamba at C>=16? No, keep exact 1000
      # cycles on <=8 and 500 cycles on >=16 so EVERY engine verifies the exact same state!
      v_cyc = args.verify_cycles if nc <= 8 else 500
      for eng_name, eng_env in selected:
        env = os.environ.copy()
        env["PYTHONPATH"] = REPO_ROOT
        env.update(eng_env)
        cmd = [
            sys.executable, os.path.abspath(__file__),
            "--_worker",
            "--_nc", str(nc),
            "--_eng", eng_name,
            "--_cache", cache_dir,
            "--repeats", str(args.repeats),
            "--verify-cycles", str(v_cyc),
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if proc.returncode != 0:
          print(f"  {eng_name:<20} FAILED:\n{proc.stderr[-600:]}")
          continue
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        r = json.loads(lines[-1])
        if ref_sig is None:
          ref_sig = r["signature"]
          ref_commits = r["total_commits"]
        else:
          assert r["signature"] == ref_sig and r["total_commits"] == ref_commits, (
              f"PARITY MISMATCH C={nc} {eng_name}: ({r['signature']}, {r['total_commits']}) != ({ref_sig}, {ref_commits})"
          )
        results["runs"][str(nc)][eng_name] = r
        print(
            f"  {eng_name:<20} | elab={r['elab_ms']:6.1f}ms | build={r['cold_apply_ms']:7.1f}ms | "
            f"CPS={fmt_rate(r['cycles_per_sec']):>9} | CPS*C={fmt_rate(r['core_cycles_per_sec']):>9} | "
            f"code={r['code_bytes']//1024:>4}KB | rolled={r['rolled_batches']:>2} | "
            f"sig={r['signature']} commits={r['total_commits']}"
        )

    with open(args.out, "w", encoding="utf-8") as f:
      json.dump(results, f, indent=2)
    print(f"\nSaved multicore results to {args.out}")
  finally:
    shutil.rmtree(cache_dir, ignore_errors=True)


if __name__ == "__main__":
  main()
