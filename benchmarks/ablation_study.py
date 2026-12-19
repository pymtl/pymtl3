"""
==========================================================================
ablation_study.py
==========================================================================
Quantitative ablation study and design-size scaling benchmark suite for
the ISCA paper on Split-Width SoA Arena + Template-Guided SIMD Compilation
in PyMTL3 (`sim_rust` Cranelift JIT and `sim_cpp` C++17 LLVM AOT).

Collects:
  1. Incremental Rust Cranelift JIT ablation (R0..R5) across all 5 large
     workloads (`large_netlist_1000`, `pipeline_512`, `systolic_16x16`,
     `butterfly_256`, `large_netlist_4000`), recording:
       - Per-cycle `sim_tick()` throughput (cyc/s)
       - Batched `sim_tick_n(N)` throughput (cyc/s)
       - Cold compilation latency `apply_ms` (ms)
       - Exact Cranelift machine-code footprint `jit_code_bytes` (bytes)
  2. C++17 LLVM AOT ablation (C_no_roll, C_no_fuse, C_no_pp, C_no_align64,
     C_full) recording throughput, cold compile latency, and `.text` size.
  3. Design-size scaling sweep `LargeNetlistTop(N)` for
     N in [64, 128, 256, 512, 1000, 2000, 4000] comparing:
       - `verilator-native` (-O3)
       - `rust-baseline` (`arena_opt=False`)
       - `rust-opt` (full SIMD Arena JIT)
       - `cpp-opt` (full Arena LLVM AOT)

Outputs JSON to `benchmarks/ablation_results.json`.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable

LARGE_MODELS = [
    ("large_netlist_1000", 2000),
    ("pipeline_512", 5000),
    ("systolic_16x16", 5000),
    ("butterfly_256", 5000),
    ("large_netlist_4000", 1000),
]

SCALING_NS = [64, 128, 256, 512, 1000, 2000, 4000]


def _run_subprocess_json(code: str, env_extra=None, timeout=180):
  env = os.environ.copy()
  env["PYTHONPATH"] = REPO_ROOT
  if env_extra:
    env.update(env_extra)
  res = subprocess.run(
      [PYTHON, "-c", code],
      cwd=REPO_ROOT,
      env=env,
      capture_output=True,
      text=True,
      timeout=timeout,
  )
  if res.returncode != 0:
    raise RuntimeError(f"Subprocess failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
  for line in reversed(res.stdout.strip().splitlines()):
    if line.startswith("JSON:"):
      return json.loads(line[5:])
  raise RuntimeError(f"No JSON output:\n{res.stdout}\n{res.stderr}")


def measure_rust_ablation(bench_name: str, ncycles: int, cfg_name: str, kw: dict, repeats: int = 3):
  code = f"""
import json, time, statistics
from benchmarks.models import build_benchmark
from pymtl3.passes.sim_rust.RustSchedulePass import RustGenDAGPass, RustSchedulePass
from pymtl3.passes.sim_rust.RustPrepareSimPass import RustPrepareSimPass

_, make_top, _, _, _ = build_benchmark({bench_name!r})
kw = {kw!r}
ncycles = {ncycles}

t0 = time.perf_counter()
m = make_top()
m.elaborate()
m.apply(RustGenDAGPass())
m.apply(RustSchedulePass())
m.apply(RustPrepareSimPass(compile_rtl=True, print_line_trace=False, **kw))
apply_ms = (time.perf_counter() - t0) * 1000.0

# Warmup + steady-state sim_tick() (>= 30 ms window, hoisted tick)
m.sim_reset()
tick = m.sim_tick
tw0 = time.perf_counter()
for _c in range(ncycles):
  tick()
warm_t = time.perf_counter() - tw0
sig_tick = int(m.sig_out)
steady_tick = min(300000, max(ncycles, int(ncycles * (0.040 / max(warm_t, 1e-5))))) if warm_t < 0.030 else ncycles

tick_rates = []
for _ in range({repeats}):
  m.sim_reset()
  t1 = time.perf_counter()
  for _c in range(steady_tick):
    tick()
  dt = time.perf_counter() - t1
  tick_rates.append(steady_tick / dt)

# Warmup + steady-state sim_tick_n(N) (>= 30 ms window)
m.sim_reset()
tw0 = time.perf_counter()
m.sim_tick_n(ncycles)
warm_b = time.perf_counter() - tw0
sig_batch = int(m.sig_out)
assert sig_tick == sig_batch, f"Mismatch {{sig_tick}} vs {{sig_batch}}"
steady_batch = min(500000, max(ncycles, int(ncycles * (0.040 / max(warm_b, 1e-5))))) if warm_b < 0.030 else ncycles

batch_rates = []
for _ in range({repeats}):
  m.sim_reset()
  t1 = time.perf_counter()
  m.sim_tick_n(steady_batch)
  dt = time.perf_counter() - t1
  batch_rates.append(steady_batch / dt)

stats = m._sim.rust_stats
print("JSON:" + json.dumps({{
  "cfg": {cfg_name!r},
  "bench": {bench_name!r},
  "apply_ms": round(apply_ms, 2),
  "tick_cps": statistics.median(tick_rates),
  "batch_cps": statistics.median(batch_rates),
  "code_bytes": stats.get("jit_code_bytes", 0),
  "rolled_batches": stats.get("rolled_batches", 0),
  "fused_pairs": stats.get("fused_pairs", 0),
  "ping_pong": stats.get("ping_pong_safe", False),
  "sig": sig_batch,
}}))
"""
  return _run_subprocess_json(code)


def measure_cpp_ablation(bench_name: str, ncycles: int, cfg_name: str, kw: dict, repeats: int = 3):
  code = f"""
import json, os, shutil, subprocess, tempfile, time, statistics
from benchmarks.models import build_benchmark
from pymtl3.passes.sim_cpp.CppSchedulePass import CppGenDAGPass, CppSchedulePass
from pymtl3.passes.sim_cpp.CppPrepareSimPass import CppPrepareSimPass

_, make_top, _, _, _ = build_benchmark({bench_name!r})
kw = {kw!r}
ncycles = {ncycles}

cdir = tempfile.mkdtemp(prefix="pymtl3_cpp_abl_")
try:
  t0 = time.perf_counter()
  m = make_top()
  m.elaborate()
  m.apply(CppGenDAGPass())
  m.apply(CppSchedulePass())
  m.apply(CppPrepareSimPass(compile_rtl=True, print_line_trace=False, cache_dir=cdir, **kw))
  apply_ms = (time.perf_counter() - t0) * 1000.0

  # Measure exact executable text section bytes of generated .so (Mach-O on macOS, ELF on Linux)
  import platform as _plat
  code_bytes = 0
  for fn in os.listdir(cdir):
    if fn.endswith(".so"):
      p = os.path.join(cdir, fn)
      if _plat.system() == "Darwin":
        out = subprocess.check_output(["otool", "-l", p], text=True)
        lines = out.splitlines()
        for idx, ln in enumerate(lines):
          if "sectname __text" in ln:
            for j in range(idx + 1, min(idx + 6, len(lines))):
              if lines[j].strip().startswith("size "):
                code_bytes = int(lines[j].strip().split()[1], 16)
                break
            break
      else:
        out = subprocess.check_output(["size", "-A", p], text=True)
        for ln in out.splitlines():
          parts = ln.split()
          if len(parts) >= 2 and parts[0].startswith(".text"):
            code_bytes += int(parts[1])
      break

  m.sim_reset()
  tick = m.sim_tick
  tw0 = time.perf_counter()
  for _c in range(ncycles):
    tick()
  warm_t = time.perf_counter() - tw0
  sig_tick = int(m.sig_out)
  steady_tick = min(300000, max(ncycles, int(ncycles * (0.040 / max(warm_t, 1e-5))))) if warm_t < 0.030 else ncycles

  tick_rates = []
  for _ in range({repeats}):
    m.sim_reset()
    t1 = time.perf_counter()
    for _c in range(steady_tick):
      tick()
    dt = time.perf_counter() - t1
    tick_rates.append(steady_tick / dt)

  m.sim_reset()
  tw0 = time.perf_counter()
  m.sim_tick_n(ncycles)
  warm_b = time.perf_counter() - tw0
  sig_batch = int(m.sig_out)
  assert sig_tick == sig_batch
  steady_batch = min(500000, max(ncycles, int(ncycles * (0.040 / max(warm_b, 1e-5))))) if warm_b < 0.030 else ncycles

  batch_rates = []
  for _ in range({repeats}):
    m.sim_reset()
    t1 = time.perf_counter()
    m.sim_tick_n(steady_batch)
    dt = time.perf_counter() - t1
    batch_rates.append(steady_batch / dt)

  print("JSON:" + json.dumps({{
    "cfg": {cfg_name!r},
    "bench": {bench_name!r},
    "apply_ms": round(apply_ms, 2),
    "tick_cps": statistics.median(tick_rates),
    "batch_cps": statistics.median(batch_rates),
    "code_bytes": code_bytes,
    "sig": sig_batch,
  }}))
finally:
  shutil.rmtree(cdir, ignore_errors=True)
"""
  return _run_subprocess_json(code, env_extra={"PYMTL_CPP_BITS": "1"})


def measure_scaling_point(N: int, repeats: int = 3):
  ncycles = 2000 if N <= 2000 else 1000
  out = {"N": N, "ncycles": ncycles}

  # 1. Rust baseline (arena_opt=False) & Rust opt (arena_opt=True)
  for label, kw in [
      ("rust_base", dict(arena_opt=False)),
      ("rust_opt", dict(arena_opt=True)),
  ]:
    code = f"""
import json, time, statistics
from benchmarks.models import LargeNetlistTop
from pymtl3.passes.sim_rust.RustSchedulePass import RustGenDAGPass, RustSchedulePass
from pymtl3.passes.sim_rust.RustPrepareSimPass import RustPrepareSimPass

N = {N}
ncycles = {ncycles}
t0 = time.perf_counter()
m = LargeNetlistTop(N=N)
m.elaborate()
m.apply(RustGenDAGPass())
m.apply(RustSchedulePass())
m.apply(RustPrepareSimPass(compile_rtl=True, print_line_trace=False, **{kw!r}))
apply_ms = (time.perf_counter() - t0) * 1000.0

m.sim_reset()
tick = m.sim_tick
tw0 = time.perf_counter()
for _c in range(ncycles): tick()
warm_t = time.perf_counter() - tw0
sig_v = int(m.sig_out)
steady_t = min(300000, max(ncycles, int(ncycles * (0.040 / max(warm_t, 1e-5))))) if warm_t < 0.030 else ncycles
m.sim_reset()
tw0 = time.perf_counter()
m.sim_tick_n(ncycles)
warm_b = time.perf_counter() - tw0
assert int(m.sig_out) == sig_v
steady_b = min(500000, max(ncycles, int(ncycles * (0.040 / max(warm_b, 1e-5))))) if warm_b < 0.030 else ncycles

tick_rates, batch_rates = [], []
for _ in range({repeats}):
  m.sim_reset()
  t1 = time.perf_counter()
  for _c in range(steady_t): tick()
  tick_rates.append(steady_t / (time.perf_counter() - t1))
for _ in range({repeats}):
  m.sim_reset()
  t1 = time.perf_counter()
  m.sim_tick_n(steady_b)
  batch_rates.append(steady_b / (time.perf_counter() - t1))
print("JSON:" + json.dumps({{
  "apply_ms": round(apply_ms, 2),
  "tick_cps": statistics.median(tick_rates),
  "batch_cps": statistics.median(batch_rates),
  "code_bytes": m._sim.rust_stats.get("jit_code_bytes", 0),
  "sig": sig_v,
}}))
"""
    out[label] = _run_subprocess_json(code)

  # 2. C++ opt (full Arena LLVM AOT)
  code_cpp = f"""
import json, os, shutil, subprocess, tempfile, time, statistics
from benchmarks.models import LargeNetlistTop
from pymtl3.passes.sim_cpp.CppSchedulePass import CppGenDAGPass, CppSchedulePass
from pymtl3.passes.sim_cpp.CppPrepareSimPass import CppPrepareSimPass

N = {N}
ncycles = {ncycles}
cdir = tempfile.mkdtemp(prefix="pymtl3_scale_cpp_")
try:
  t0 = time.perf_counter()
  m = LargeNetlistTop(N=N)
  m.elaborate()
  m.apply(CppGenDAGPass())
  m.apply(CppSchedulePass())
  m.apply(CppPrepareSimPass(compile_rtl=True, print_line_trace=False, cache_dir=cdir))
  apply_ms = (time.perf_counter() - t0) * 1000.0
  import platform as _plat
  code_bytes = 0
  for fn in os.listdir(cdir):
    if fn.endswith(".so"):
      p = os.path.join(cdir, fn)
      if _plat.system() == "Darwin":
        out = subprocess.check_output(["otool", "-l", p], text=True)
        lines = out.splitlines()
        for idx, ln in enumerate(lines):
          if "sectname __text" in ln:
            for j in range(idx + 1, min(idx + 6, len(lines))):
              if lines[j].strip().startswith("size "):
                code_bytes = int(lines[j].strip().split()[1], 16)
                break
            break
      else:
        out = subprocess.check_output(["size", "-A", p], text=True)
        for ln in out.splitlines():
          parts = ln.split()
          if len(parts) >= 2 and parts[0].startswith(".text"):
            code_bytes += int(parts[1])
      break
  m.sim_reset()
  tick = m.sim_tick
  tw0 = time.perf_counter()
  for _c in range(ncycles): tick()
  warm_t = time.perf_counter() - tw0
  sig_v = int(m.sig_out)
  steady_t = min(300000, max(ncycles, int(ncycles * (0.040 / max(warm_t, 1e-5))))) if warm_t < 0.030 else ncycles
  m.sim_reset()
  tw0 = time.perf_counter()
  m.sim_tick_n(ncycles)
  warm_b = time.perf_counter() - tw0
  assert int(m.sig_out) == sig_v
  steady_b = min(500000, max(ncycles, int(ncycles * (0.040 / max(warm_b, 1e-5))))) if warm_b < 0.030 else ncycles

  tick_rates, batch_rates = [], []
  for _ in range({repeats}):
    m.sim_reset()
    t1 = time.perf_counter()
    for _c in range(steady_t): tick()
    tick_rates.append(steady_t / (time.perf_counter() - t1))
  for _ in range({repeats}):
    m.sim_reset()
    t1 = time.perf_counter()
    m.sim_tick_n(steady_b)
    batch_rates.append(steady_b / (time.perf_counter() - t1))
  print("JSON:" + json.dumps({{
    "apply_ms": round(apply_ms, 2),
    "tick_cps": statistics.median(tick_rates),
    "batch_cps": statistics.median(batch_rates),
    "code_bytes": code_bytes,
    "sig": sig_v,
  }}))
finally:
  shutil.rmtree(cdir, ignore_errors=True)
"""
  out["cpp_opt"] = _run_subprocess_json(code_cpp, env_extra={"PYMTL_CPP_BITS": "1"})

  # 3. Verilator-native (standalone zero-Python C++ -O3)
  code_ver = f"""
import json, os, shutil, subprocess, tempfile, time, statistics
from benchmarks.models import LargeNetlistTop
from pymtl3.passes.backends.verilog import VerilogTranslationPass

N = {N}
ncycles = {ncycles}
wdir = tempfile.mkdtemp(prefix="pymtl3_scale_ver_")
old_cwd = os.getcwd()
try:
  os.chdir(wdir)
  t0 = time.perf_counter()
  m = LargeNetlistTop(N=N)
  m.elaborate()
  m.set_metadata(VerilogTranslationPass.enable, True)
  m.apply(VerilogTranslationPass())
  vfile = m.get_metadata(VerilogTranslationPass.translated_filename)
  top_name = m.get_metadata(VerilogTranslationPass.translated_top_module)
  driver = f'''
#include "V{{top_name}}.h"
#include "verilated.h"
#include <chrono>
#include <cstdio>
#include <cstdint>
int main(int argc, char** argv) {{{{
  Verilated::commandArgs(argc, argv);
  V{{top_name}}* top = new V{{top_name}}();
  // Warmup + exact verification run at {ncycles}
  top->reset = 1;
  top->clk = 0; top->eval();
  top->clk = 1; top->eval();
  top->clk = 0; top->eval();
  top->clk = 1; top->eval();
  top->reset = 0;
  top->clk = 0; top->eval();
  auto tw0 = std::chrono::steady_clock::now();
  for (int i = 0; i < {ncycles}; ++i) {{{{
    top->clk = 1; top->eval();
    top->clk = 0; top->eval();
  }}}}
  auto tw1 = std::chrono::steady_clock::now();
  double warm_ms = std::chrono::duration<double, std::milli>(tw1 - tw0).count();
  uint32_t sig = static_cast<uint32_t>(top->sig_out);
  int steady = {ncycles};
  if (warm_ms < 30.0) {{{{
    double scale = 40.0 / (warm_ms > 0.01 ? warm_ms : 0.01);
    int sc = static_cast<int>({ncycles} * scale);
    if (sc > 500000) sc = 500000;
    if (sc > steady) steady = sc;
  }}}}
  double rates[{repeats}];
  for (int rep = 0; rep < {repeats}; ++rep) {{{{
    top->reset = 1;
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->clk = 0; top->eval();
    top->clk = 1; top->eval();
    top->reset = 0;
    top->clk = 0; top->eval();
    auto t1 = std::chrono::steady_clock::now();
    for (int i = 0; i < steady; ++i) {{{{
      top->clk = 1; top->eval();
      top->clk = 0; top->eval();
    }}}}
    auto t2 = std::chrono::steady_clock::now();
    double sec = std::chrono::duration<double>(t2 - t1).count();
    rates[rep] = steady / sec;
  }}}}
  printf("RATES:%f,%f,%f:%u\\\\n", rates[0], rates[1], rates[2], sig);
  delete top;
  return 0;
}}}}
'''
  with open("sim_main.cpp", "w") as f:
    f.write(driver)
  import platform as _plat
  arch_flag = "-mcpu=native" if (_plat.system() == "Darwin" and _plat.machine() == "arm64") else "-march=native"
  subprocess.run(
    ["verilator", "--cc", "--exe", "--build", "-j", "0",
     "-O3", "--x-assign", "fast", "--x-initial", "0", "--noassert",
     "-Wno-lint", "-Wno-UNOPTFLAT", "-Wno-BLKANDNBLK", "-Wno-WIDTH",
     "--prefix", f"V{{top_name}}",
     "--top-module", top_name,
     "-CFLAGS", f"-O3 {{arch_flag}} -std=c++20",
     vfile, "sim_main.cpp"],
    check=True, capture_output=True, text=True
  )
  cold_ms = (time.perf_counter() - t0) * 1000.0
  exe = os.path.join("obj_dir", f"V{{top_name}}")
  def _obj_text_bytes(path):
    if _plat.system() == "Darwin":
      out_ot = subprocess.check_output(["otool", "-l", path], text=True)
      lines = out_ot.splitlines()
      for idx, ln in enumerate(lines):
        if "sectname __text" in ln:
          for j in range(idx + 1, min(idx + 6, len(lines))):
            if lines[j].strip().startswith("size "):
              return int(lines[j].strip().split()[1], 16)
      return 0
    out_sz = subprocess.check_output(["size", "-A", path], text=True)
    tot = 0
    for ln in out_sz.splitlines():
      parts = ln.split()
      if len(parts) >= 2 and parts[0].startswith(".text"):
        tot += int(parts[1])
    return tot
  total_exe_bytes = _obj_text_bytes(exe)
  # Apples-to-apples: sum text bytes of Verilator-generated model object files ONLY
  # (excluding cold statically linked verilated*.o runtime and sim_main.o).
  eval_code_bytes = 0
  for fn in os.listdir("obj_dir"):
    if fn.endswith(".o") and fn.startswith(f"V{{top_name}}") and "sim_main" not in fn:
      eval_code_bytes += _obj_text_bytes(os.path.join("obj_dir", fn))
  code_bytes = eval_code_bytes if eval_code_bytes > 0 else total_exe_bytes
  run_out = subprocess.check_output([exe], text=True)
  for ln in run_out.splitlines():
    if ln.startswith("RATES:"):
      parts = ln.split(":")
      rs = [float(x) for x in parts[1].split(",")]
      sig = int(parts[2])
      print("JSON:" + json.dumps({{
        "apply_ms": round(cold_ms, 2),
        "batch_cps": statistics.median(rs),
        "code_bytes": code_bytes,
        "total_exe_bytes": total_exe_bytes,
        "sig": sig,
      }}))
      break
finally:
  os.chdir(old_cwd)
  shutil.rmtree(wdir, ignore_errors=True)
"""
  out["verilator_native"] = _run_subprocess_json(code_ver, timeout=300)

  # Bit-exact verification across all 4 engines at every scale point!
  sigs = {k: out[k]["sig"] for k in ("rust_base", "rust_opt", "cpp_opt", "verilator_native")}
  assert len(set(sigs.values())) == 1, f"Scaling signature mismatch at N={N}: {sigs}"
  return out


def main():
  results = {"rust_ablation": {}, "cpp_ablation": {}, "scaling": []}

  rust_configs = [
      ("R0_baseline", dict(arena_opt=False)),
      ("R1_soa_arena", dict(arena_opt=True, enable_rolling=False, enable_fusion=False,
                            enable_observer_elision=False, enable_ping_pong=False, enable_align64=False)),
      ("R2_rolling_simd", dict(arena_opt=True, enable_rolling=True, enable_fusion=False,
                               enable_observer_elision=False, enable_ping_pong=False, enable_align64=False)),
      ("R3_fusion_obs", dict(arena_opt=True, enable_rolling=True, enable_fusion=True,
                             enable_observer_elision=True, enable_ping_pong=False, enable_align64=False)),
      ("R4_ping_pong", dict(arena_opt=True, enable_rolling=True, enable_fusion=True,
                            enable_observer_elision=True, enable_ping_pong=True, enable_align64=False)),
      ("R5_align64_full", dict(arena_opt=True, enable_rolling=True, enable_fusion=True,
                               enable_observer_elision=True, enable_ping_pong=True, enable_align64=True)),
  ]

  print("=== 1. Rust Cranelift JIT Incremental Ablation ===")
  for bname, ncyc in LARGE_MODELS:
    results["rust_ablation"][bname] = []
    ref_sig = None
    for cname, kw in rust_configs:
      r = measure_rust_ablation(bname, ncyc, cname, kw, repeats=3)
      if ref_sig is None:
        ref_sig = r["sig"]
      else:
        assert r["sig"] == ref_sig, f"Rust ablation mismatch on {bname} {cname}"
      results["rust_ablation"][bname].append(r)
      print(
          f"  {bname:20s} | {cname:16s} | tick={r['tick_cps']/1e6:6.2f}M/s | "
          f"batch={r['batch_cps']/1e6:6.2f}M/s | apply={r['apply_ms']:6.1f}ms | "
          f"code={r['code_bytes']:7d}B"
      )

  cpp_configs = [
      ("C1_soa_no_roll", dict(enable_rolling=False, enable_fusion=False,
                              enable_observer_elision=False, enable_ping_pong=False, enable_align64=False)),
      ("C2_rolling_simd", dict(enable_rolling=True, enable_fusion=False,
                               enable_observer_elision=False, enable_ping_pong=False, enable_align64=False)),
      ("C3_fusion_obs", dict(enable_rolling=True, enable_fusion=True,
                             enable_observer_elision=True, enable_ping_pong=False, enable_align64=False)),
      ("C4_ping_pong", dict(enable_rolling=True, enable_fusion=True,
                            enable_observer_elision=True, enable_ping_pong=True, enable_align64=False)),
      ("C5_align64_full", dict(enable_rolling=True, enable_fusion=True,
                               enable_observer_elision=True, enable_ping_pong=True, enable_align64=True)),
  ]

  print("\n=== 2. C++17 LLVM AOT Incremental Ablation ===")
  for bname, ncyc in LARGE_MODELS:
    results["cpp_ablation"][bname] = []
    for cname, kw in cpp_configs:
      # Skip unrolled C++ clang++ on N=4000 if slow (takes ~15s); actually 15s is totally fine!
      r = measure_cpp_ablation(bname, ncyc, cname, kw, repeats=3)
      results["cpp_ablation"][bname].append(r)
      print(
          f"  {bname:20s} | {cname:16s} | tick={r['tick_cps']/1e6:6.2f}M/s | "
          f"batch={r['batch_cps']/1e6:6.2f}M/s | apply={r['apply_ms']:6.1f}ms | "
          f"code={r['code_bytes']:7d}B"
      )

  print("\n=== 3. Design-Size Scaling Sweep (LargeNetlistTop N=64..4000) ===")
  for N in SCALING_NS:
    sp = measure_scaling_point(N, repeats=3)
    results["scaling"].append(sp)
    print(
        f"  N={N:4d} | ver={sp['verilator_native']['batch_cps']/1e6:6.2f}M/s ({sp['verilator_native']['apply_ms']:6.0f}ms, {sp['verilator_native']['code_bytes']:7d}B) | "
        f"rust_base={sp['rust_base']['batch_cps']/1e6:5.2f}M/s ({sp['rust_base']['apply_ms']:5.0f}ms, {sp['rust_base']['code_bytes']:7d}B) | "
        f"rust_opt={sp['rust_opt']['batch_cps']/1e6:6.2f}M/s ({sp['rust_opt']['apply_ms']:5.0f}ms, {sp['rust_opt']['code_bytes']:6d}B) | "
        f"cpp_opt={sp['cpp_opt']['batch_cps']/1e6:6.2f}M/s ({sp['cpp_opt']['apply_ms']:5.0f}ms, {sp['cpp_opt']['code_bytes']:6d}B)"
    )

  out_path = os.path.join(REPO_ROOT, "benchmarks", "ablation_results.json")
  with open(out_path, "w") as f:
    json.dump(results, f, indent=2)
  print(f"\nSaved ablation & scaling results to {out_path}")


if __name__ == "__main__":
  main()
