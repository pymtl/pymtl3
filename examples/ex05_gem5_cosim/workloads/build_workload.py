#!/usr/bin/env python3
"""
========================================================================
build_workload.py
========================================================================
Compiles `multicore_dot_product.c` with RV64GC clang + lld into a
freestanding ELF64 binary and exports a PyMTL3-gem5 sparse hex memory
image (`multicore_dot_product.hex`), plus computes exact golden reference
results for automated verification.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import argparse
import json
import math
import os
import shutil
import subprocess
from typing import Dict, List, Optional

from pymtl3.passes.backends.gem5 import elf_to_sparse_mem_image


def find_rv64_clang() -> Optional[str]:
  for cand in ("/opt/homebrew/opt/llvm/bin/clang", shutil.which("clang")):
    if cand and os.path.isfile(cand):
      r = subprocess.run(
          [cand, "--target=riscv64-unknown-elf", "-march=rv64gc",
           "-S", "-x", "c", "-", "-o", "/dev/null"],
          input="int f(void){return 0;}\n",
          capture_output=True,
          text=True,
      )
      if r.returncode == 0:
        return cand
  return None


def find_lld() -> Optional[str]:
  candidates = [
      shutil.which("ld.lld"),
      "/opt/homebrew/opt/lld/bin/ld.lld",
      "/opt/homebrew/opt/llvm/bin/ld.lld",
  ]
  cellar = "/opt/homebrew/Cellar"
  if os.path.isdir(cellar):
    for d in sorted(os.listdir(cellar), reverse=True):
      if d.startswith("lld"):
        for ver in sorted(os.listdir(os.path.join(cellar, d)), reverse=True):
          candidates.append(os.path.join(cellar, d, ver, "bin", "ld.lld"))
  for c in candidates:
    if c and os.path.isfile(c):
      return c
  return None


def compute_expected_results(num_cores: int = 4, vec_len: int = 64) -> Dict:
  """Compute exact mathematical golden values matching multicore_dot_product.c."""
  chunk = vec_len // num_cores
  partials: List[float] = []
  for hid in range(num_cores):
    start = hid * chunk
    end = vec_len if hid == (num_cores - 1) else (start + chunk)
    s = 0.0
    for i in range(start, end):
      a = float(i + 1) * 0.5
      b = float((i % 8) + 1)
      c = 2.0 * a + b
      s += a * c
    partials.append(s)

  total_dot = sum(partials)
  lock_sum = sum((k + 1) * 100 for k in range(num_cores))
  per_core_proc2mngr = [int(total_dot)] + [int(p) for p in partials[1:]]

  return {
      "magic": 0xCAFEBABE12345678,
      "num_cores": num_cores,
      "vec_len": vec_len,
      "atomic_lock_sum": lock_sum,
      "atomic_fetch_add_count": num_cores,
      "global_dot_f64": total_dot,
      "global_sqrt_f64": math.sqrt(total_dot),
      "global_dot_int": int(total_dot),
      "partial_ints": [int(p) for p in partials],
      "per_core_proc2mngr": per_core_proc2mngr,
  }


def build_multicore_workload(
    out_dir: str,
    num_cores: int = 4,
    vec_len: int = 64,
) -> Dict:
  clang = find_rv64_clang()
  lld = find_lld()
  if not clang or not lld:
    raise RuntimeError(
        "RV64GC clang and ld.lld are required to compile multicore_dot_product.c. "
        "On macOS: `brew install llvm lld`; on Linux: `apt install clang lld`."
    )

  here = os.path.dirname(os.path.abspath(__file__))
  c_file = os.path.join(here, "multicore_dot_product.c")
  ld_file = os.path.join(here, "link.ld")
  os.makedirs(out_dir, exist_ok=True)

  obj_file = os.path.join(out_dir, "multicore_dot_product.o")
  elf_file = os.path.join(out_dir, "multicore_dot_product.elf")
  hex_file = os.path.join(out_dir, "multicore_dot_product.hex")
  meta_file = os.path.join(out_dir, "multicore_dot_product_expected.json")

  subprocess.check_call([
      clang,
      "--target=riscv64-unknown-elf",
      "-march=rv64gc",
      "-mabi=lp64d",
      "-ffreestanding",
      "-nostdlib",
      "-fno-math-errno",
      "-O2",
      f"-DNUM_CORES={num_cores}",
      f"-DVEC_LEN={vec_len}",
      "-c", c_file,
      "-o", obj_file,
  ])
  subprocess.check_call([lld, "-T", ld_file, obj_file, "-o", elf_file])
  entry_pc, segs = elf_to_sparse_mem_image(elf_file, hex_file)

  SHARED_RESULTS_ADDR = 0x20000
  for paddr, memsz in segs:
    if paddr + memsz > SHARED_RESULTS_ADDR:
      raise RuntimeError(
          f"ELF load segment [{paddr:#x}, {paddr + memsz:#x}) overlaps "
          f"SHARED_RESULTS region at {SHARED_RESULTS_ADDR:#x}"
      )

  expected = compute_expected_results(num_cores=num_cores, vec_len=vec_len)
  expected["entry_pc"] = entry_pc
  expected["elf_file"] = elf_file
  expected["hex_file"] = hex_file
  expected["segments"] = segs

  with open(meta_file, "w", encoding="utf-8") as f:
    json.dump(expected, f, indent=2)

  return expected


def main():
  parser = argparse.ArgumentParser(description="Build RV64GC multicore workload")
  parser.add_argument("--out-dir", default="build_gem5_cosim/workload")
  parser.add_argument("--num-cores", type=int, default=4)
  parser.add_argument("--vec-len", type=int, default=64)
  args = parser.parse_args()

  meta = build_multicore_workload(args.out_dir, args.num_cores, args.vec_len)
  print(f"Built RV64GC multicore workload ({args.num_cores} cores, len={args.vec_len}):")
  print(f"  ELF      : {meta['elf_file']}")
  print(f"  Hex image: {meta['hex_file']} (entry=0x{meta['entry_pc']:x})")
  print(f"  Expected global_dot = {meta['global_dot_f64']} (int={meta['global_dot_int']})")
  print(f"  Expected lock_sum   = {meta['atomic_lock_sum']}")
  print(f"  Expected proc2mngr  = {meta['per_core_proc2mngr']}")


if __name__ == "__main__":
  main()
