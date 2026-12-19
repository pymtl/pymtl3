"""
========================================================================
Gem5Toolchain.py
========================================================================
Toolchain helpers for PyMTL3 -> gem5 SimObject co-simulation:

  - Verilator discovery and invocation (`has_verilator`, `run_verilator`)
  - Sparse memory image & ELF64 export (`write_sparse_mem_image`,
    `elf_to_sparse_mem_image`) for loading programs/data into gem5 memory
  - gem5 installation discovery and `scons EXTRAS=...` build helper

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import os
import shutil
import struct
import subprocess
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


def has_verilator() -> bool:
  """Return True if the `verilator` binary is available on PATH."""
  return shutil.which("verilator") is not None


def get_verilator_include_dirs() -> List[str]:
  """Locate Verilator's C++ header directories via pkg-config or --getenv."""
  dirs: List[str] = []
  try:
    out = subprocess.check_output(
        ["pkg-config", "--cflags-only-I", "verilator"],
        stderr=subprocess.DEVNULL,
        text=True,
    )
    for tok in out.split():
      if tok.startswith("-I"):
        path = tok[2:]
        if os.path.isdir(path) and path not in dirs:
          dirs.append(path)
  except (OSError, subprocess.CalledProcessError):
    pass

  if not dirs:
    try:
      root = subprocess.check_output(
          ["verilator", "--getenv", "VERILATOR_ROOT"],
          stderr=subprocess.DEVNULL,
          text=True,
      ).strip()
      for sub in ("include", os.path.join("include", "vltstd")):
        cand = os.path.join(root, sub)
        if os.path.isdir(cand) and cand not in dirs:
          dirs.append(cand)
    except (OSError, subprocess.CalledProcessError):
      pass

  return dirs


def run_verilator(
    verilog_file: str,
    top_module: str,
    prefix: str,
    mdir: str,
    enable_vcd: bool = False,
    extra_flags: Optional[Sequence[str]] = None,
) -> List[str]:
  """Run `verilator --cc` on *verilog_file* and return generated .cpp paths."""
  if not has_verilator():
    raise RuntimeError(
        "Verilator binary not found on PATH. Install Verilator or select "
        "backend='python_ipc' / backend='python_embed'."
    )

  os.makedirs(mdir, exist_ok=True)
  cmd = [
      "verilator",
      "--cc",
      "--threads", "1",
      "--prefix", prefix,
      "--top-module", top_module,
      "-Mdir", mdir,
      "-Wno-WIDTH",
      "-Wno-UNUSED",
      "-Wno-UNOPTFLAT",
      "-Wno-BLKSEQ",
      "-Wno-LITENDIAN",
      "-Wno-CASEINCOMPLETE",
      "-Wno-PINMISSING",
      "-Wno-PINCONNECTEMPTY",
      "-Wno-DECLFILENAME",
      "-Wno-SYNCASYNCNET",
      "-Wno-UNSIGNED",
      "-Wno-LATCH",
  ]
  if enable_vcd:
    cmd.append("--trace")
  if extra_flags:
    cmd.extend(extra_flags)
  cmd.append(verilog_file)

  proc = subprocess.run(
      cmd,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
  )
  if proc.returncode != 0:
    raise RuntimeError(
        f"Verilator failed (exit {proc.returncode}) for {verilog_file}:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )

  # Collect the single unified compilation unit V<prefix>__ALL.cpp if generated,
  # otherwise all generated .cpp files in mdir.
  all_cpp = os.path.join(mdir, f"{prefix}__ALL.cpp")
  if os.path.isfile(all_cpp):
    return [all_cpp]

  return sorted(
      os.path.join(mdir, f)
      for f in os.listdir(mdir)
      if f.endswith(".cpp")
  )


# ------------------------------------------------------------------------
# Memory image export utilities (PyMTL3 SparseMemoryImage & ELF64 -> .vmem)
# ------------------------------------------------------------------------

def write_sparse_mem_image(
    sections: Iterable[Tuple[int, bytes]],
    output_path: str,
) -> str:
  """Write sparse `(base_addr, data_bytes)` sections into a simple hex file.

  File format (`.hex` / `.vmem`, parsed directly by generated gem5 SimObjects):
    Lines starting with `#` are comments.
    Each data line has the form:
      `<hex_addr> <hex_bytes>`
    representing a contiguous little-endian byte chunk at `<hex_addr>`.
  """
  out_dir = os.path.dirname(output_path)
  if out_dir:
    os.makedirs(out_dir, exist_ok=True)

  with open(output_path, "w", encoding="utf-8") as f:
    f.write("# PyMTL3-gem5 sparse memory image\n")
    f.write("# Format: <hex_byte_addr> <hex_bytes>\n")
    for base_addr, raw in sections:
      data = bytes(raw)
      if not data:
        continue
      # Emit in 64-byte chunks for human readability and easy parsing.
      chunk_size = 64
      for off in range(0, len(data), chunk_size):
        chunk = data[off : off + chunk_size]
        f.write(f"{base_addr + off:016x} {chunk.hex()}\n")

  return output_path


def pymtl_mem_image_to_file(mem_image, output_path: str) -> Dict[str, List[int]]:
  """Export a PyMTL3 `SparseMemoryImage` to a gem5 SimObject hex image file.

  Returns a dictionary with any extracted ``mngr2proc`` and ``proc2mngr``
  32-bit word lists (matching `examples/ex03_proc/test/harness.py`).
  """
  sections: List[Tuple[int, bytes]] = []
  meta: Dict[str, List[int]] = {"mngr2proc": [], "proc2mngr": []}

  for sec in mem_image.get_sections():
    if sec.name == ".mngr2proc":
      meta["mngr2proc"].extend(
          val[0] for val in struct.iter_unpack("<I", sec.data)
      )
    elif sec.name == ".proc2mngr":
      meta["proc2mngr"].extend(
          val[0] for val in struct.iter_unpack("<I", sec.data)
      )
    else:
      sections.append((int(sec.addr), bytes(sec.data)))

  write_sparse_mem_image(sections, output_path)
  return meta


def elf_to_sparse_mem_image(
    elf_path: str, output_path: str
) -> Tuple[int, List[Tuple[int, int]]]:
  """Parse a little-endian ELF64 (e.g. RV64GC) binary and write a hex image.

  Returns ``(entry_point, [(paddr, memsz), ...])``. Zero-initializes BSS
  segments (`memsz > filesz`) so C global variables start cleanly at 0.
  """
  with open(elf_path, "rb") as f:
    blob = f.read()

  if len(blob) < 64 or blob[:4] != b"\x7fELF":
    raise ValueError(f"{elf_path} is not a valid 64-bit ELF binary")
  ei_class = blob[4]
  ei_data = blob[5]
  if ei_class != 2 or ei_data != 1:
    raise ValueError(
        f"Expected 64-bit little-endian ELF (class=2, data=1), "
        f"got class={ei_class}, data={ei_data}"
    )

  # ELF64 header fields
  e_entry = struct.unpack_from("<Q", blob, 24)[0]
  e_phoff = struct.unpack_from("<Q", blob, 32)[0]
  e_phentsize = struct.unpack_from("<H", blob, 54)[0]
  e_phnum = struct.unpack_from("<H", blob, 56)[0]

  if e_phentsize < 56 or e_phoff + e_phnum * e_phentsize > len(blob):
    raise ValueError(f"{elf_path}: truncated ELF64 program header table")

  PT_LOAD = 1
  sections: List[Tuple[int, bytes]] = []
  ranges: List[Tuple[int, int]] = []

  for i in range(e_phnum):
    off = e_phoff + i * e_phentsize
    p_type, _p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz = (
        struct.unpack_from("<IIQQQQQ", blob, off)
    )
    if p_type != PT_LOAD or p_memsz == 0:
      continue
    if p_offset + p_filesz > len(blob):
      raise ValueError(
          f"{elf_path}: PT_LOAD segment {i} exceeds file length "
          f"(offset={p_offset:#x}, filesz={p_filesz:#x}, len={len(blob):#x})"
      )
    if p_memsz < p_filesz:
      raise ValueError(
          f"{elf_path}: PT_LOAD segment {i} has memsz ({p_memsz:#x}) < filesz ({p_filesz:#x})"
      )
    load_addr = p_paddr if p_paddr != 0 else p_vaddr
    seg_bytes = bytearray(blob[p_offset : p_offset + p_filesz])
    if p_memsz > p_filesz:
      seg_bytes.extend(b"\x00" * (p_memsz - p_filesz))
    sections.append((load_addr, bytes(seg_bytes)))
    ranges.append((load_addr, p_memsz))

  write_sparse_mem_image(sections, output_path)
  return e_entry, ranges


# ------------------------------------------------------------------------
# gem5 discovery and build helpers
# ------------------------------------------------------------------------

def find_gem5_root() -> Optional[str]:
  """Locate a gem5 source tree via GEM5_ROOT env var or common paths."""
  candidates = [
      os.environ.get("GEM5_ROOT", ""),
      os.path.expanduser("~/github/gem5"),
      os.path.expanduser("~/gem5"),
  ]
  for cand in candidates:
    if cand and os.path.isfile(os.path.join(cand, "SConstruct")):
      return os.path.abspath(cand)
  return None


def build_gem5_with_extras(
    gem5_root: str,
    extras_dirs: Sequence[str],
    build_target: str = "build/RISCV/gem5.opt",
    jobs: Optional[int] = None,
    scons_args: Optional[Sequence[str]] = None,
) -> str:
  """Invoke `scons` in *gem5_root* with `EXTRAS=...` and return binary path."""
  scons_bin = shutil.which("scons")
  if not scons_bin:
    raise RuntimeError("`scons` not found on PATH; required to build gem5.")

  extras_str = ":".join(os.path.abspath(d) for d in extras_dirs)
  njobs = jobs or (os.cpu_count() or 4)
  cmd = [
      scons_bin,
      build_target,
      f"-j{njobs}",
      f"EXTRAS={extras_str}",
  ]
  if scons_args:
    cmd.extend(scons_args)

  proc = subprocess.run(cmd, cwd=gem5_root)
  if proc.returncode != 0:
    raise RuntimeError(
        f"gem5 scons build failed (exit {proc.returncode}): {' '.join(cmd)}"
    )

  return os.path.join(gem5_root, build_target)
