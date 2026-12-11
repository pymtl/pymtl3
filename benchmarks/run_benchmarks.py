#!/usr/bin/env python3
"""
========================================================================
benchmarks/run_benchmarks.py
========================================================================
Comprehensive benchmark suite comparing original Python PyMTL3 against
the C++17 simulation engine across 7 diverse hardware workloads.

Engines compared:
  - py-default        : Original PyMTL3 (DefaultPassGroup + PythonBits)
  - py-mamba          : Original PyMTL3 Mamba (Mamba2020 + PythonBits)
  - py-verilator      : Original PyMTL3 RTL->SystemVerilog->Verilator (-O3)
  - cpp-runtime       : C++17 runtime engine + CppBits (zero compile latency)
  - cpp-compiled      : C++17 runtime + native compiled RTL kernels (sim_tick)
  - cpp-compiled-batch: C++17 compiled kernels via sim_tick_n(N) (pure RTL)

Usage:
  .venv/bin/python benchmarks/run_benchmarks.py
  .venv/bin/python benchmarks/run_benchmarks.py --benches pipeline_64 proc_rtl_vvadd
"""
import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
  sys.path.insert(0, REPO_ROOT)

from benchmarks.models import ALL_BENCHMARKS, build_benchmark


ENGINES = [
    ("py-default",         {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-mamba",           {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-verilator",       {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("cpp-runtime",        {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
    ("cpp-compiled",       {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
    ("cpp-compiled-batch", {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
]

# Pure-CL benchmarks cannot be translated to SystemVerilog/Verilator
VERILATOR_UNSUPPORTED = {"proc_cl_vvadd"}


def run_worker(bench, engine, extra_env, repeats, cache_dir):
  worker_path = os.path.join(REPO_ROOT, "benchmarks", "worker.py")
  env = os.environ.copy()
  env["PYTHONPATH"] = REPO_ROOT
  env.update(extra_env)

  cmd = [
      sys.executable,
      worker_path,
      "--bench", bench,
      "--engine", engine,
      "--repeats", str(repeats),
      "--cache-dir", cache_dir,
  ]
  res = subprocess.run(cmd, env=env, capture_output=True, text=True)
  if res.returncode != 0:
    raise RuntimeError(
        f"Benchmark failed ({bench} / {engine}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
  # Parse last JSON line
  lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
  return json.loads(lines[-1])


def fmt_rate(cps):
  if cps >= 1_000_000:
    return f"{cps / 1_000_000:.2f}M/s"
  if cps >= 1_000:
    return f"{cps / 1_000:.1f}K/s"
  return f"{cps:.0f}/s"


def main():
  p = argparse.ArgumentParser()
  p.add_argument("--benches", nargs="*", default=ALL_BENCHMARKS)
  p.add_argument("--repeats", type=int, default=3)
  args = p.parse_args()

  # Use a fresh temporary cache dir so cold compile times are genuinely measured!
  cache_dir = tempfile.mkdtemp(prefix="pymtl3_bench_cache_")
  all_results = {}
  has_verilator = shutil.which("verilator") is not None
  vl_ver = ""
  if has_verilator:
    vl_ver = subprocess.check_output(["verilator", "--version"], text=True).strip()

  print("=" * 108)
  print("PyMTL3 Simulation Engine Benchmark Suite: Original Python + Verilator vs C++17 Engine")
  print(
      f"Python: {platform.python_version()} | Machine: {platform.machine()} | OS: {platform.platform()}"
      + (f" | {vl_ver}" if vl_ver else " | Verilator: not installed")
  )
  print("=" * 108)

  try:
    for bench in args.benches:
      kind, _factory, _default_cycles, _mamba, desc = build_benchmark(bench)
      print(f"\n>>> [{bench}] {desc}")
      bench_res = {}
      ref_sig = None

      for eng_name, eng_env in ENGINES:
        if eng_name == "cpp-compiled-batch" and kind != "pure_rtl":
          continue
        if eng_name == "py-verilator" and (not has_verilator or bench in VERILATOR_UNSUPPORTED):
          continue
        r = run_worker(bench, eng_name, eng_env, args.repeats, cache_dir)
        assert r["verified"], f"Verification failed for {bench} / {eng_name}"
        if ref_sig is None:
          ref_sig = r["signature"]
        else:
          assert r["signature"] == ref_sig, (
              f"SIGNATURE MISMATCH on {bench}: {eng_name} got {r['signature']} != ref {ref_sig}"
          )
        bench_res[eng_name] = r
        base_cps = bench_res["py-default"]["cycles_per_sec"]
        spd = r["cycles_per_sec"] / base_cps
        extra = ""
        if eng_name == "cpp-compiled" and r["cpp_stats"]:
          st = r["cpp_stats"]
          extra = (
              f" | compiled={st['compiled_blocks']}/{st['compiled_blocks'] + st['python_blocks']} blks"
              f" | cold={r['cold_apply_ms']:.0f}ms, cached={r['warm_apply_ms']:.1f}ms"
          )
        elif eng_name == "py-verilator":
          extra = f" | cold={r['cold_apply_ms']:.0f}ms, cached={r['warm_apply_ms']:.1f}ms"
        elif eng_name in ("py-default", "cpp-runtime"):
          extra = f" | apply={r['warm_apply_ms']:.1f}ms"
        print(
            f"  {eng_name:<19} {r['cycles']:>6} cyc | {r['sim_ms']:>8.2f} ms | "
            f"{fmt_rate(r['cycles_per_sec']):>9} | {spd:>7.2f}x{extra}"
        )

      all_results[bench] = {
          "description": desc,
          "kind": kind,
          "signature": ref_sig,
          "engines": bench_res,
      }
  finally:
    shutil.rmtree(cache_dir, ignore_errors=True)

  # Build Markdown summary table
  md_lines = [
      "# PyMTL3 C++ Simulation Engine Benchmark Results",
      "",
      f"- **Environment**: Python {platform.python_version()}, {platform.machine()}, {platform.platform()}"
      + (f", {vl_ver}" if vl_ver else ""),
      f"- **Repeats**: median of {args.repeats} runs per configuration (isolated subprocesses, bit-exact signature verified across all engines)",
      "- **Verilator path (`py-verilator`)**: original PyMTL3 `VerilogTranslationImportPass` (`fast=True`, `-O3`) + `DefaultPassGroup` + `PythonBits`",
      "",
      "## Simulation Throughput (Cycles / Second & Speedup vs `py-default`)",
      "",
      "| Benchmark | Type | Cycles | `py-default` | `py-mamba` | `py-verilator` (-O3) | `cpp-runtime` (zero-JIT) | `cpp-compiled` (`sim_tick`) | `cpp-compiled` (`sim_tick_n`) |",
      "|---|---|---:|---:|---:|---:|---:|---:|---:|",
  ]

  for bench, data in all_results.items():
    engs = data["engines"]
    base = engs["py-default"]["cycles_per_sec"]

    def cell(name):
      if name not in engs:
        return "—"
      cps = engs[name]["cycles_per_sec"]
      spd = cps / base
      return f"{fmt_rate(cps)} (**{spd:.1f}x**)"

    md_lines.append(
        f"| `{bench}` | {data['kind']} | {engs['py-default']['cycles']:,} "
        f"| {fmt_rate(base)} (1.0x) | {cell('py-mamba')} | {cell('py-verilator')} "
        f"| {cell('cpp-runtime')} | {cell('cpp-compiled')} | {cell('cpp-compiled-batch')} |"
    )

  md_lines += [
      "",
      "## Elaboration + Scheduling + Compilation (`apply()`) Latency",
      "",
      "| Benchmark | `py-default` | `py-verilator` (cold) | `py-verilator` (cached) | `cpp-runtime` | `cpp-compiled` (cold) | `cpp-compiled` (cached) | RTL Blocks Compiled |",
      "|---|---:|---:|---:|---:|---:|---:|---:|",
  ]

  for bench, data in all_results.items():
    engs = data["engines"]
    st = engs["cpp-compiled"]["cpp_stats"]
    tot_b = st["compiled_blocks"] + st["python_blocks"]
    vl_cold = f"{engs['py-verilator']['cold_apply_ms']:.0f} ms" if "py-verilator" in engs else "—"
    vl_warm = f"{engs['py-verilator']['warm_apply_ms']:.1f} ms" if "py-verilator" in engs else "—"
    md_lines.append(
        f"| `{bench}` | {engs['py-default']['warm_apply_ms']:.1f} ms "
        f"| {vl_cold} | {vl_warm} "
        f"| {engs['cpp-runtime']['warm_apply_ms']:.1f} ms "
        f"| {engs['cpp-compiled']['cold_apply_ms']:.1f} ms "
        f"| {engs['cpp-compiled']['warm_apply_ms']:.1f} ms "
        f"| {st['compiled_blocks']}/{tot_b} |"
    )

  md_text = "\n".join(md_lines) + "\n"

  json_path = os.path.join(REPO_ROOT, "benchmarks", "results.json")
  md_path = os.path.join(REPO_ROOT, "benchmarks", "RESULTS.md")
  with open(json_path, "w", encoding="utf-8") as f:
    json.dump(all_results, f, indent=2)
  with open(md_path, "w", encoding="utf-8") as f:
    f.write(md_text)

  print("\n" + "=" * 98)
  print(md_text)
  print(f"Saved results to {json_path} and {md_path}")


if __name__ == "__main__":
  main()
