# Example 05: PyMTL3 + gem5 Ruby CHI Multicore Co-Simulation (`ex05_gem5_cosim`)

This example demonstrates end-to-end cycle-level co-simulation of PyMTL3 **RTL**
and **CL** processors embedded as native **gem5 `SimObject`s** inside a coherent
**gem5 Ruby CHI** System-on-Chip (SoC) model.

## What Is Included

| File / Directory | Description |
|---|---|
| `rv64gc/` | Clean, modular PyMTL3 RTL **RISC-V RV64GC** (`RV64IMAFDC + Zicsr + Zifencei`) processor core (`RV64GCCoreRTL`, `RvcDecompressorRTL`, `AluMulDivRTL`, `FpuRTL`) that compiles cleanly with `DefaultPassGroup`, standalone `sim_cpp`, and `VerilogTranslationPass` + Verilator. |
| `rv64gc/test/RV64GCCoreRTL_test.py` | Unit tests for RV64IM ALU/Mul/Div, RV64C decompressor, IEEE-754 F/D FPU, real `clang -march=rv64gc` C program execution, and `Gem5SimObjectPass` (`sim_cpp` + `verilator`). |
| `workloads/multicore_dot_product.c` | Real freestanding C11 multithreaded RV64GC workload exercising `mhartid`, RV64C compressed instructions, RV64M, RV64A (`amoadd.d` sense-reversing barrier + `lr.d`/`sc.d` CAS spinlock), RV64FD (`double` SAXPY, dot product, `fsqrt.d`), and cross-core coherent shared-memory reduction. |
| `workloads/build_workload.py` | Compiles `multicore_dot_product.c` with RV64GC `clang` + `ld.lld`, exports a sparse hex image via `elf_to_sparse_mem_image`, and writes golden expected results. |
| `generate_simobjects.py` | Applies `Gem5SimObjectPass` to generate both `PyMTLRV64GCCore` (RTL via `sim_cpp` or `verilator`) and `PyMTLProcCL` (CL via `python_ipc`). |
| `gem5_multicore_chi_config.py` | gem5 configuration wiring `N` `PyMTLRV64GCCore` SimObjects to per-core private L1I + L1D + private inclusive MOESI L2 CHI caches, `SimplePt2Pt` 4-VNet NoC, centralized CHI Home Node directory (HNF with DMT/DCT), CHI Slave Node memory controller (SNF), and DDR3-1600 DRAM. |
| `gem5_singlecore_cl_config.py` | gem5 configuration co-simulating PyMTL3's cycle-level `ProcCL` (`PyMTLProcCL`) with gem5 Ruby CHI. |

---

## Step-by-Step User Guide

### Prerequisites

1. **PyMTL3** (and for `backend="sim_cpp"`, build the C++17 extension once):
   ```bash
   python pymtl3/passes/sim_cpp/build.py
   ```
2. **gem5** (`>= 24.0`, tested with gem5 `26.0`) with `scons`.
3. **RV64GC cross-compiler** (`clang` + `ld.lld` supporting `--target=riscv64-unknown-elf`):
   - macOS: `brew install llvm lld`
   - Ubuntu/Debian: `sudo apt install clang lld`

---

### Step 1: Generate the gem5 SimObjects from PyMTL3

```bash
# Uses PyMTL3's own standalone C++17 pass (sim_cpp) for RV64GCCoreRTL (zero Python,
# zero Verilator at runtime) and python_ipc for ProcCL:
PYMTL_CPP_BITS=1 PYTHONPATH=. python examples/ex05_gem5_cosim/generate_simobjects.py \
    --out-dir build_gem5_cosim \
    --rtl-backend sim_cpp \
    --cl-backend python_ipc
```

> **Tip**: Pass `--rtl-backend verilator` if you want Verilator C++ + VCD waveform
> support instead of `sim_cpp`, or `--rtl-backend python_ipc` for live Python RTL
> line-tracing.

---

### Step 2: Compile the Multithreaded RV64GC Workload

```bash
PYTHONPATH=. python examples/ex05_gem5_cosim/workloads/build_workload.py \
    --out-dir build_gem5_cosim/workload \
    --num-cores 4 \
    --vec-len 64
```

This emits:
- `build_gem5_cosim/workload/multicore_dot_product.elf`
- `build_gem5_cosim/workload/multicore_dot_product.hex`
- `build_gem5_cosim/workload/multicore_dot_product_expected.json`

---

### Step 3: Build gem5 with `EXTRAS=` and Ruby CHI

Because PyMTL3 provides the RISC-V processor cores, you can use gem5's fast
`NULL` ISA build with **Ruby CHI** enabled (about 3× faster to compile than a
full gem5 `RISCV` ISA build):

```bash
export EXTRAS_DIR="$(pwd)/build_gem5_cosim/pymtl_rv64gc_core:$(pwd)/build_gem5_cosim/pymtl_proc_cl"
cd /path/to/gem5

scons defconfig build/NULL_PYMTL3_CHI build_opts/NULL EXTRAS="$EXTRAS_DIR"
scons setconfig build/NULL_PYMTL3_CHI RUBY_PROTOCOL_MI_example=n RUBY_PROTOCOL_CHI=y PROTOCOL=\"CHI\"
scons build/NULL_PYMTL3_CHI/gem5.opt -j$(nproc) EXTRAS="$EXTRAS_DIR"
```

> **macOS note**: If multiple Homebrew Pythons are installed, pass
> `PYTHON_CONFIG=/opt/homebrew/bin/python3.12-config` to `scons`.

---

### Step 4: Run 4-Core PyMTL3 RTL RV64GC + gem5 Ruby CHI Co-Simulation

```bash
/path/to/gem5/build/NULL_PYMTL3_CHI/gem5.opt \
    examples/ex05_gem5_cosim/gem5_multicore_chi_config.py \
    --num-cores 4 \
    --hex-image build_gem5_cosim/workload/multicore_dot_product.hex \
    --expected-json build_gem5_cosim/workload/multicore_dot_product_expected.json
```

The script automatically:
1. Loads the ELF hex image into coherent Ruby CHI memory via functional writes.
2. Runs all 4 PyMTL3 RTL RV64GC cores cycle-by-cycle through gem5's timing event
   queue and Ruby CHI L1I/L1D/L2/HNF/SNF/DDR3 hierarchy until every core halts.
3. Reads back `SharedResults` at `0x20000` functionally across all dirty CHI
   caches and DRAM and asserts bit-exact agreement on:
   - `atomic_lock_sum` (LR.D / SC.D CAS spinlock)
   - `atomic_fetch_add_count` (AMOADD.D)
   - `global_dot_f64` & `global_sqrt_f64` (IEEE-754 double SAXPY + dot + `fsqrt.d`)
   - Per-core `proc2mngr` outputs (`[49568, 5896, 14792, 27784]`)
4. Dumps full per-core and Ruby CHI statistics into `m5out/stats.txt`.

---

### Step 5: Run PyMTL3 CL (`ProcCL`) + gem5 Ruby CHI Co-Simulation

```bash
# Export a TinyRV0 program image
PYTHONPATH=. python -c '
from examples.ex03_proc.tinyrv0_encoding import assemble
from pymtl3.passes.backends.gem5 import pymtl_mem_image_to_file
asm = """
    csrr x1, mngr2proc < 27
    addi x2, x1, 10
    addi x3, x0, 0x200
    addi x4, x0, 4
    sll  x3, x3, x4
    sw   x2, 0(x3)
    lw   x5, 0(x3)
    addi x5, x5, 5
    csrw proc2mngr, x5 > 42
    nop
    nop
"""
pymtl_mem_image_to_file(assemble(asm), "build_gem5_cosim/tinyrv0_cl.hex")
'

/path/to/gem5/build/NULL_PYMTL3_CHI/gem5.opt \
    examples/ex05_gem5_cosim/gem5_singlecore_cl_config.py \
    --hex-image build_gem5_cosim/tinyrv0_cl.hex \
    --mngr-in 27 --mngr-expected 42
```

Notice that `PyMTLProcCL` runs PyMTL3's live Python CL simulator (`@update_once`,
`DelayPipeDeqCL`, `PipeQueueCL`) inside gem5 even when gem5 was built against a
different Python version than your PyMTL3 virtualenv!
