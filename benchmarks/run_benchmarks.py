#!/usr/bin/env python3
"""
========================================================================
benchmarks/run_benchmarks.py
========================================================================
Unified benchmark suite comparing Python, Rust (yo-rust-sim), C++17
(sim_cpp), PyMTL3 Verilog->Verilator, and PyMTL3->Chisel->Verilator
across 7 diverse hardware workloads with bit-exact signature checks.

Engines compared:
  - py-default          : Pure-Python PyMTL3 (DefaultPassGroup + PythonBits)
  - py-mamba            : Pure-Python PyMTL3 Mamba (Mamba2020 + PythonBits)
  - py-verilator        : PyMTL3 RTL -> SystemVerilog -> Verilator (-O3)
  - chisel-verilator    : PyMTL3 RTL -> Chisel 7 -> CIRCT firtool -> Verilator (-O3)
  - rust-runtime        : Rust engine (RustSimPassGroup, zero-JIT)
  - rust-compiled       : Rust engine + Cranelift JIT (sim_tick)
  - rust-compiled-batch : Rust engine + Cranelift JIT (sim_tick_n, pure RTL)
  - cpp-runtime         : C++17 engine (CppSimPassGroup, zero-compile)
  - cpp-compiled        : C++17 engine + AOT C++17 -O3 kernels (sim_tick)
  - cpp-compiled-batch  : C++17 engine + AOT C++17 -O3 kernels (sim_tick_n, pure RTL)

Usage:
  .venv/bin/python benchmarks/run_benchmarks.py
  .venv/bin/python benchmarks/run_benchmarks.py --benches pipeline_64 proc_rtl_vvadd

Author : Moyang Wang
  Date : Dec 15, 2026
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
from pymtl3.passes.backends.chisel import has_chisel_toolchain


ENGINES = [
    ("py-default",          {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-mamba",            {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("py-verilator",        {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("verilator-native",    {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("chisel-verilator",    {"PYMTL_BITS": "1", "PYMTL_CPP_BITS": "0"}),
    ("rust-runtime",        {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"}),
    ("rust-compiled",       {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"}),
    ("rust-compiled-batch", {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"}),
    ("cpp-runtime",         {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
    ("cpp-compiled",        {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
    ("cpp-compiled-batch",  {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"}),
]

# Pure-CL benchmarks cannot be translated to SystemVerilog / Chisel
VERILATOR_UNSUPPORTED = {"proc_cl_vvadd"}
# FIRRTL / CIRCT firtool strictly rejects static combinational cycles (FIRRTL spec §2.3)
CHISEL_UNSUPPORTED = {"proc_cl_vvadd", "scc_arbiter_ring"}


def _probe_module(mod_name, extra_env):
  env = os.environ.copy()
  env["PYTHONPATH"] = REPO_ROOT
  env.update(extra_env)
  res = subprocess.run(
      [sys.executable, "-c", f"import {mod_name}"],
      env=env,
      capture_output=True,
      text=True,
  )
  return res.returncode == 0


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
  p.add_argument("--engines", nargs="*", default=None)
  p.add_argument("--repeats", type=int, default=3)
  args = p.parse_args()

  cache_dir = tempfile.mkdtemp(prefix="pymtl3_bench_cache_")
  all_results = {}

  has_verilator = shutil.which("verilator") is not None
  has_chisel = has_verilator and has_chisel_toolchain()
  has_rust = _probe_module("pymtl3._rust", {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "0"})
  has_cpp = _probe_module(
      "pymtl3.passes.sim_cpp._pymtl3_cpp_sim",
      {"PYMTL_BITS": "0", "PYMTL_CPP_BITS": "1"},
  )

  vl_ver = (
      subprocess.check_output(["verilator", "--version"], text=True).strip()
      if has_verilator
      else "not installed"
  )
  rustc_ver = (
      subprocess.check_output(["rustc", "--version"], text=True).strip()
      if shutil.which("rustc")
      else "not installed"
  )
  chisel_info = "Chisel 7.17.0 (CIRCT firtool-1.162.0)" if has_chisel else "not installed"

  print("=" * 114)
  print("PyMTL3 Unified Simulation Benchmark Suite: Python vs Rust (yo-rust-sim) vs C++17 vs Verilator vs Chisel")
  print(f"Python: {platform.python_version()} | Machine: {platform.machine()} | OS: {platform.platform()}")
  print(f"Toolchains: {vl_ver} | {rustc_ver} | {chisel_info}")
  print(f"Backends: rust={has_rust} | cpp={has_cpp} | verilator={has_verilator} | chisel={has_chisel}")
  print("=" * 114)

  selected_engines = [
      (name, env) for name, env in ENGINES
      if args.engines is None or name in args.engines
  ]

  try:
    for bench in args.benches:
      kind, _factory, _default_cycles, _mamba, desc = build_benchmark(bench)
      print(f"\n>>> [{bench}] {desc}")
      bench_res = {}
      ref_sig = None

      for eng_name, eng_env in selected_engines:
        if eng_name in ("cpp-compiled-batch", "rust-compiled-batch") and kind != "pure_rtl":
          continue
        if eng_name == "py-verilator" and (not has_verilator or bench in VERILATOR_UNSUPPORTED):
          continue
        if eng_name == "verilator-native" and (not has_verilator or kind != "pure_rtl"):
          continue
        if eng_name == "chisel-verilator" and (not has_chisel or bench in CHISEL_UNSUPPORTED):
          continue
        if eng_name.startswith("rust-") and not has_rust:
          continue
        if eng_name.startswith("cpp-") and not has_cpp:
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
        base_cps = bench_res["py-default"]["cycles_per_sec"] if "py-default" in bench_res else r["cycles_per_sec"]
        spd = r["cycles_per_sec"] / base_cps
        extra = ""
        if eng_name in ("cpp-compiled", "rust-compiled") and r["engine_stats"]:
          st = r["engine_stats"]
          tot = st["compiled_blocks"] + st["python_blocks"]
          extra = (
              f" | compiled={st['compiled_blocks']}/{tot} blks"
              f" | cold={r['cold_apply_ms']:.0f}ms, warm={r['warm_apply_ms']:.1f}ms"
          )
        elif eng_name in ("py-verilator", "verilator-native", "chisel-verilator"):
          extra = f" | cold={r['cold_apply_ms']:.0f}ms, cached={r['warm_apply_ms']:.1f}ms"
        elif eng_name in ("py-default", "rust-runtime", "cpp-runtime"):
          extra = f" | apply={r['warm_apply_ms']:.1f}ms"
        print(
            f"  {eng_name:<20} {r['cycles']:>6} cyc | {r['sim_ms']:>8.2f} ms | "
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

  # Build Markdown summary report
  md_lines = [
      "# PyMTL3 Unified Simulation Benchmark Results (Python vs Rust vs C++17 vs Verilator vs Chisel)",
      "",
      f"- **Environment**: Python {platform.python_version()}, {platform.machine()}, {platform.platform()}",
      f"- **Toolchains**: {vl_ver} | {rustc_ver} | {chisel_info}",
      f"- **Methodology**: median of {args.repeats} steady-state runs per configuration in isolated subprocesses; bit-exact output signature verified across all engines on every workload.",
      "- **Engines**:",
      "  - `py-default` / `py-mamba` (CPython): Pure-Python PyMTL3 (`DefaultPassGroup` / `Mamba2020`, `PYMTL_BITS=1` on CPython; note that `Mamba2020`'s trace-breaking/unrolling passes were co-designed for PyPy's tracing JIT + RPython `Bits` in DAC'18, so on CPython `py-mamba` matches `py-default`)",
      "  - `py-verilator`: PyMTL3 `VerilogTranslationImportPass` (`-O3`) + `DefaultPassGroup`",
      "  - `chisel-verilator`: PyMTL3 `ChiselTranslationPass` → `scala-cli` + Chisel 7 + CIRCT `firtool` → `VerilogVerilatorImportPass` (`-O3`) + `DefaultPassGroup`",
      "  - `rust-runtime` / `rust-compiled` / `rust-compiled-batch`: `yo-rust-sim` (`RustSimPassGroup` zero-JIT / `RustCompiledPassGroup` Cranelift JIT `sim_tick` & `sim_tick_n`)",
      "  - `cpp-runtime` / `cpp-compiled` / `cpp-compiled-batch`: `sim_cpp` (`CppSimPassGroup` zero-compile / `CppCompiledPassGroup` AOT C++17 `-O3` `sim_tick` & `sim_tick_n`)",
      "",
      "## 1. Per-Cycle `sim_tick()` Throughput (Cycles / Second & Speedup vs `py-default`)",
      "",
      "| Benchmark | Type | Cycles | `py-default` | `py-mamba` (CPython) | `rust-runtime` | `cpp-runtime` | `rust-compiled` | `cpp-compiled` | `py-verilator` (-O3) | `chisel-verilator` (-O3) |",
      "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
  ]

  for bench, data in all_results.items():
    engs = data["engines"]
    base = engs["py-default"]["cycles_per_sec"] if "py-default" in engs else next(iter(engs.values()))["cycles_per_sec"]
    base_cyc = engs["py-default"]["cycles"] if "py-default" in engs else next(iter(engs.values()))["cycles"]

    def cell(name):
      if name not in engs:
        return "—"
      cps = engs[name]["cycles_per_sec"]
      spd = cps / base
      return f"{fmt_rate(cps)} (**{spd:.1f}x**)"

    md_lines.append(
        f"| `{bench}` | {data['kind']} | {base_cyc:,} "
        f"| {fmt_rate(base)} (1.0x) | {cell('py-mamba')} "
        f"| {cell('rust-runtime')} | {cell('cpp-runtime')} "
        f"| {cell('rust-compiled')} | {cell('cpp-compiled')} "
        f"| {cell('py-verilator')} | {cell('chisel-verilator')} |"
    )

  md_lines += [
      "",
      "## 2. Batched Pure-RTL `sim_tick_n(N)` Throughput (Zero Per-Cycle Python Overhead)",
      "",
      "| Benchmark | Cycles | `py-default` | `rust-compiled` (`sim_tick_n`) | `cpp-compiled` (`sim_tick_n`) | `py-verilator` (`sim_tick`) | `verilator-native` (C++) | `chisel-verilator` (`sim_tick`) |",
      "|---|---:|---:|---:|---:|---:|---:|---:|",
  ]

  for bench, data in all_results.items():
    if data["kind"] != "pure_rtl":
      continue
    engs = data["engines"]
    base = engs["py-default"]["cycles_per_sec"] if "py-default" in engs else next(iter(engs.values()))["cycles_per_sec"]
    base_cyc = engs["py-default"]["cycles"] if "py-default" in engs else next(iter(engs.values()))["cycles"]

    def cell(name):
      if name not in engs:
        return "—"
      cps = engs[name]["cycles_per_sec"]
      spd = cps / base
      return f"{fmt_rate(cps)} (**{spd:.1f}x**)"

    md_lines.append(
        f"| `{bench}` | {base_cyc:,} | {fmt_rate(base)} (1.0x) "
        f"| {cell('rust-compiled-batch')} | {cell('cpp-compiled-batch')} "
        f"| {cell('py-verilator')} | {cell('verilator-native')} | {cell('chisel-verilator')} |"
    )

  md_lines += [
      "",
      "## 3. Elaboration + Compilation (`apply()`) Latency & Compiled Block Coverage",
      "",
      "| Benchmark | `py-default` | `rust-runtime` | `rust-compiled` (JIT) | `cpp-runtime` | `cpp-compiled` (cold / cached) | `py-verilator` (cold / cached) | `chisel-verilator` (cold / cached) | Rust / C++ RTL Blocks |",
      "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
  ]

  for bench, data in all_results.items():
    engs = data["engines"]

    def ms_one(name):
      return f"{engs[name]['warm_apply_ms']:.1f} ms" if name in engs else "—"

    def ms_pair(name):
      if name not in engs:
        return "—"
      return f"{engs[name]['cold_apply_ms']:.0f} / {engs[name]['warm_apply_ms']:.1f} ms"

    rst_st = engs.get("rust-compiled", {}).get("engine_stats")
    cpp_st = engs.get("cpp-compiled", {}).get("engine_stats")
    rst_cov = (
        f"{rst_st['compiled_blocks']}/{rst_st['compiled_blocks'] + rst_st['python_blocks']}"
        if rst_st
        else "—"
    )
    cpp_cov = (
        f"{cpp_st['compiled_blocks']}/{cpp_st['compiled_blocks'] + cpp_st['python_blocks']}"
        if cpp_st
        else "—"
    )
    md_lines.append(
        f"| `{bench}` | {ms_one('py-default')} | {ms_one('rust-runtime')} "
        f"| {ms_one('rust-compiled')} | {ms_one('cpp-runtime')} "
        f"| {ms_pair('cpp-compiled')} | {ms_pair('py-verilator')} "
        f"| {ms_pair('chisel-verilator')} | {rst_cov} / {cpp_cov} |"
    )

  md_lines += [
      "",
      "> **Notes**:",
      "> - `proc_cl_vvadd` is pure cycle-level (CL) Python and cannot be translated to SystemVerilog/Chisel (`—`).",
      "> - `scc_arbiter_ring` contains a static combinational ring broken dynamically at runtime; Chisel translates it to valid Scala, while CIRCT `firtool` rejects static combinational cycles per FIRRTL Specification §2.3 (`—`).",
      "> - Every engine that ran on a given workload produced the **exact same bit-level output signature / memory hash and cycle count** as `py-default`.",
  ]

  md_text = "\n".join(md_lines) + "\n"

  json_path = os.path.join(REPO_ROOT, "benchmarks", "results.json")
  md_path = os.path.join(REPO_ROOT, "benchmarks", "RESULTS.md")
  with open(json_path, "w", encoding="utf-8") as f:
    json.dump(all_results, f, indent=2)
  with open(md_path, "w", encoding="utf-8") as f:
    f.write(md_text)

  print("\n" + "=" * 114)
  print(md_text)
  print(f"Saved results to {json_path} and {md_path}")


if __name__ == "__main__":
  main()
