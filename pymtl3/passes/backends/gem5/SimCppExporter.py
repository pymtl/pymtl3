"""
========================================================================
SimCppExporter.py
========================================================================
Exports a pure-RTL PyMTL3 component directly to a 100% standalone,
zero-Python, zero-Verilator C++17 model class by leveraging PyMTL3's own
`pymtl3.passes.sim_cpp` scheduling and AST-to-C++17 kernel compiler
(`CppGenDAGPass`, `CppSchedulePass`, `CppKernelBuilder`).

The emitted C++17 files (`<prefix>_simcpp.hh` and `<prefix>_simcpp.cc`)
replace `<Python.h>`'s `CppBitsObject` header with a tiny standalone POD
`StandaloneBits` struct implementing the identical `pymtl3_cpp::*` inline
ABI, so every compiled `@update`, `@update_ff`, `NetCopy`, `SCC`, and
`FlipAll` kernel executes natively inside gem5 with zero Python runtime
and zero external EDA tool dependencies. Each gem5 SimObject instance
owns an isolated signal array so multicore systems run N independent
instances concurrently without shared global state.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from pymtl3.datatypes import is_bitstruct_inst
from pymtl3.passes.sim.WrapGreenletPass import WrapGreenletPass
from pymtl3.passes.tracing.CLLineTracePass import CLLineTracePass
from pymtl3.passes.tracing.LineTraceParamPass import LineTraceParamPass

from .InterfaceIntrospector import ComponentInterfaceSpec


@dataclass
class SimCppSlotRef:
  """Slot index and bitwidth of a leaf signal in the exported C++ signal array."""
  slot: int
  nbits: int


@dataclass
class SimCppExportResult:
  """Result of exporting a PyMTL3 RTL component via `sim_cpp`."""
  header_path: str
  source_path: str
  class_name: str
  num_signals: int
  compiled_blocks: int
  # Maps port signal key (e.g. "reset", "imem__req__en", "imem__req__msg__addr")
  # to its SimCppSlotRef in the standalone signal table.
  port_slots: Dict[str, SimCppSlotRef] = field(default_factory=dict)


def can_use_sim_cpp_export(_top=None) -> Tuple[bool, str]:
  """Check whether the standalone `sim_cpp` backend is available."""
  if os.environ.get("PYMTL_CPP_BITS") != "1":
    return (
        False,
        "PYMTL_CPP_BITS=1 must be set before importing pymtl3 to use backend='sim_cpp'",
    )
  try:
    from pymtl3.datatypes._cpp_ext import load_cpp_ext
    load_cpp_ext()
  except Exception as exc:
    return (False, f"_pymtl3_cpp_sim extension unavailable: {exc}")
  return (True, "")


def _standalone_bits_abi_header() -> str:
  """Self-contained zero-Python replacement for `cpp_bits_abi.h` (ABI v1 & v2)."""
  return r"""
// =========================================================================
// Standalone Zero-Python PyMTL3 CppBits ABI (v1 inline & v2 flat-arena)
// =========================================================================
#include <cstdint>
#include <cstring>
#include <vector>

namespace pymtl3_standalone {

struct CppBitsObject {
    uint32_t  nbits;
    uint32_t  nwords;
    uint64_t  val;
    uint64_t  next;
    uint64_t* big_val;
    uint64_t* big_next;
};

// Portable 64-byte-aligned contiguous arena buffer (RAII, zero leaks)
template <typename T>
struct AlignedArena {
    std::vector<uint8_t> raw;
    T* ptr = nullptr;
    size_t count = 0;

    void init(size_t n) {
        count = n;
        const size_t bytes = (n > 0 ? n : 1) * sizeof(T) + 64U;
        raw.assign(bytes, 0);
        const uintptr_t addr = reinterpret_cast<uintptr_t>(raw.data());
        const uintptr_t aligned = (addr + 63ULL) & ~uintptr_t(63);
        ptr = reinterpret_cast<T*>(aligned);
    }
};

inline constexpr uint64_t bit_mask64(uint32_t nbits) noexcept {
    return (nbits >= 64) ? ~uint64_t(0) : ((uint64_t(1) << nbits) - 1ULL);
}

inline uint64_t bits_read_u64(const CppBitsObject* b) noexcept {
    if (__builtin_expect(b->big_val == nullptr, 1)) {
        return b->val;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            return static_cast<uint64_t>(*reinterpret_cast<const uint32_t*>(b->big_val));
        }
        return *b->big_val;
    }
    return b->big_val[0];
}

inline uint64_t bits_read_next_u64(const CppBitsObject* b) noexcept {
    if (__builtin_expect(b->big_next == nullptr, 1)) {
        return b->next;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            return static_cast<uint64_t>(*reinterpret_cast<const uint32_t*>(b->big_next));
        }
        return *b->big_next;
    }
    return b->big_next[0];
}

inline void bits_write_u64(CppBitsObject* b, uint64_t v) noexcept {
    const uint64_t masked = v & bit_mask64(b->nbits);
    if (__builtin_expect(b->big_val == nullptr, 1)) {
        b->val = masked;
        return;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            *reinterpret_cast<uint32_t*>(b->big_val) = static_cast<uint32_t>(masked);
        } else {
            *b->big_val = masked;
        }
        return;
    }
    b->big_val[0] = v;
    for (uint32_t i = 1; i < b->nwords; ++i) {
        b->big_val[i] = 0;
    }
}

inline void bits_write_next_u64(CppBitsObject* b, uint64_t v) noexcept {
    const uint64_t masked = v & bit_mask64(b->nbits);
    if (__builtin_expect(b->big_next == nullptr, 1)) {
        b->next = masked;
        return;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            *reinterpret_cast<uint32_t*>(b->big_next) = static_cast<uint32_t>(masked);
        } else {
            *b->big_next = masked;
        }
        return;
    }
    b->big_next[0] = v;
    for (uint32_t i = 1; i < b->nwords; ++i) {
        b->big_next[i] = 0;
    }
}

inline uint64_t bits_slice_u64(const CppBitsObject* b, uint32_t lo, uint32_t hi) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    if (b->nwords == 1) {
        return (bits_read_u64(b) >> lo) & mask;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t res = b->big_val[widx] >> boff;
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        res |= b->big_val[widx + 1] << (64 - boff);
    }
    return res & mask;
}

inline void bits_set_slice_u64(CppBitsObject* b, uint32_t lo, uint32_t hi, uint64_t v) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    v &= mask;
    if (b->nwords == 1) {
        uint64_t shifted_mask = mask << lo;
        uint64_t cur = bits_read_u64(b);
        bits_write_u64(b, (cur & ~shifted_mask) | (v << lo));
        return;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t lo_mask = mask << boff;
    b->big_val[widx] = (b->big_val[widx] & ~lo_mask) | (v << boff);
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        uint32_t hi_bits = (boff + width) - 64;
        uint64_t hi_mask = bit_mask64(hi_bits);
        b->big_val[widx + 1] = (b->big_val[widx + 1] & ~hi_mask) | (v >> (64 - boff));
    }
}

inline void bits_set_next_slice_u64(CppBitsObject* b, uint32_t lo, uint32_t hi, uint64_t v) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    v &= mask;
    if (b->nwords == 1) {
        uint64_t shifted_mask = mask << lo;
        uint64_t cur = bits_read_next_u64(b);
        bits_write_next_u64(b, (cur & ~shifted_mask) | (v << lo));
        return;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t lo_mask = mask << boff;
    b->big_next[widx] = (b->big_next[widx] & ~lo_mask) | (v << boff);
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        uint32_t hi_bits = (boff + width) - 64;
        uint64_t hi_mask = bit_mask64(hi_bits);
        b->big_next[widx + 1] = (b->big_next[widx + 1] & ~hi_mask) | (v >> (64 - boff));
    }
}

inline uint64_t sext_u64(uint64_t v, uint32_t from_bits, uint32_t to_bits) noexcept {
    uint64_t sign_bit = uint64_t(1) << (from_bits - 1);
    uint64_t res = v & bit_mask64(from_bits);
    if (res & sign_bit) {
        res |= ~bit_mask64(from_bits);
    }
    return res & bit_mask64(to_bits);
}

inline uint64_t lshift_u64(uint64_t v, uint64_t shamt, uint32_t nbits) noexcept {
    if (shamt >= nbits) return 0ULL;
    return (v << shamt) & bit_mask64(nbits);
}

inline uint64_t rshift_u64(uint64_t v, uint64_t shamt) noexcept {
    if (shamt >= 64) return 0ULL;
    return v >> shamt;
}

inline uint32_t lshift_u32(uint32_t v, uint32_t shamt, uint32_t nbits) noexcept {
    uint32_t m = (nbits >= 32) ? ~uint32_t(0) : ((uint32_t(1) << nbits) - 1U);
    return (shamt < nbits) ? ((v << (shamt & 31U)) & m) : 0U;
}

inline uint32_t rshift_u32(uint32_t v, uint32_t shamt) noexcept {
    return (shamt < 32U) ? (v >> (shamt & 31U)) : 0U;
}

inline uint64_t reduce_and_u64(uint64_t v, uint32_t nbits) noexcept {
    return ((v & bit_mask64(nbits)) == bit_mask64(nbits)) ? 1ULL : 0ULL;
}

inline uint64_t reduce_or_u64(uint64_t v, uint32_t nbits) noexcept {
    return ((v & bit_mask64(nbits)) != 0ULL) ? 1ULL : 0ULL;
}

inline uint64_t reduce_xor_u64(uint64_t v, uint32_t nbits) noexcept {
    return static_cast<uint64_t>(__builtin_parityll(v & bit_mask64(nbits)));
}

inline void bits_copy_val(CppBitsObject* dst, const CppBitsObject* src) noexcept {
    if (dst->nwords == 1) {
        bits_write_u64(dst, bits_read_u64(src));
    } else {
        std::memcpy(dst->big_val, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

inline void bits_copy_to_next(CppBitsObject* dst, const CppBitsObject* src) noexcept {
    if (dst->nwords == 1) {
        bits_write_next_u64(dst, bits_read_u64(src));
    } else {
        std::memcpy(dst->big_next, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

inline void bits_flip(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_u64(b, bits_read_next_u64(b));
    } else {
        std::memcpy(b->big_val, b->big_next, b->nwords * sizeof(uint64_t));
    }
}

inline void bits_copy_slice(
    CppBitsObject* dst, uint32_t dst_lo,
    const CppBitsObject* src, uint32_t src_lo,
    uint32_t width) noexcept
{
    if (width <= 64) {
        uint64_t v = bits_slice_u64(src, src_lo, src_lo + width);
        bits_set_slice_u64(dst, dst_lo, dst_lo + width, v);
        return;
    }
    if (src_lo == 0 && dst_lo == 0 && width == src->nbits && width == dst->nbits) {
        bits_copy_val(dst, src);
        return;
    }
    uint32_t rem = width;
    uint32_t slo = src_lo;
    uint32_t dlo = dst_lo;
    while (rem > 0) {
        uint32_t chunk = (rem >= 64) ? 64 : rem;
        uint64_t v = bits_slice_u64(src, slo, slo + chunk);
        bits_set_slice_u64(dst, dlo, dlo + chunk, v);
        slo += chunk;
        dlo += chunk;
        rem -= chunk;
    }
}

inline bool bits_equal_val(const CppBitsObject* a, const CppBitsObject* b) noexcept {
    if (a->nwords == 1) {
        return bits_read_u64(a) == bits_read_u64(b);
    }
    return std::memcmp(a->big_val, b->big_val, a->nwords * sizeof(uint64_t)) == 0;
}

inline void bits_zero_val(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_u64(b, 0ULL);
    } else {
        std::memset(b->big_val, 0, b->nwords * sizeof(uint64_t));
    }
}

inline void bits_zero_next(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_next_u64(b, 0ULL);
    } else {
        std::memset(b->big_next, 0, b->nwords * sizeof(uint64_t));
    }
}

} // namespace pymtl3_standalone
"""


def _register_port_slots(
    top,
    spec: ComponentInterfaceSpec,
    builder,
    CppBitsCls,
) -> Dict[str, SimCppSlotRef]:
  """Intern all top-level port leaves in *builder* and return their slot map."""
  slots: Dict[str, SimCppSlotRef] = {}

  def intern_leaf(key: str, obj: Any):
    if isinstance(obj, CppBitsCls):
      slot = builder.intern_signal(obj)
      slots[key] = SimCppSlotRef(slot=slot, nbits=int(obj.nbits))
    elif is_bitstruct_inst(obj):
      for fname in obj.__bitstruct_fields__:
        intern_leaf(f"{key}__{fname}", getattr(obj, fname))

  if spec.has_clk and hasattr(top, "clk"):
    intern_leaf("clk", top.clk)
  if spec.has_reset and hasattr(top, "reset"):
    intern_leaf("reset", top.reset)

  for s in spec.scalar_ins:
    intern_leaf(s.name, getattr(top, s.name))
  for s in spec.scalar_outs:
    intern_leaf(s.name, getattr(top, s.name))

  for p in spec.mem_masters:
    ctrl = "en" if p.protocol == "enrdy" else "val"
    base_attr = getattr(top, p.name)
    for v in range(p.vector_size):
      ifc = base_attr[v] if p.is_vector else base_attr
      pfx = f"{p.name}__{v}" if p.is_vector else p.name
      intern_leaf(f"{pfx}__req__{ctrl}", getattr(ifc.req, ctrl))
      intern_leaf(f"{pfx}__req__rdy", ifc.req.rdy)
      intern_leaf(f"{pfx}__req__msg", ifc.req.msg)
      intern_leaf(f"{pfx}__resp__{ctrl}", getattr(ifc.resp, ctrl))
      intern_leaf(f"{pfx}__resp__rdy", ifc.resp.rdy)
      intern_leaf(f"{pfx}__resp__msg", ifc.resp.msg)

  for p in spec.mem_minions:
    ctrl = "en" if p.protocol == "enrdy" else "val"
    base_attr = getattr(top, p.name)
    for v in range(p.vector_size):
      ifc = base_attr[v] if p.is_vector else base_attr
      pfx = f"{p.name}__{v}" if p.is_vector else p.name
      intern_leaf(f"{pfx}__req__{ctrl}", getattr(ifc.req, ctrl))
      intern_leaf(f"{pfx}__req__rdy", ifc.req.rdy)
      intern_leaf(f"{pfx}__req__msg", ifc.req.msg)
      intern_leaf(f"{pfx}__resp__{ctrl}", getattr(ifc.resp, ctrl))
      intern_leaf(f"{pfx}__resp__rdy", ifc.resp.rdy)
      intern_leaf(f"{pfx}__resp__msg", ifc.resp.msg)

  for s in spec.stream_ins + spec.stream_outs:
    ctrl = "en" if s.protocol == "enrdy" else "val"
    ifc = getattr(top, s.name)
    intern_leaf(f"{s.name}__{ctrl}", getattr(ifc, ctrl))
    intern_leaf(f"{s.name}__rdy", ifc.rdy)
    intern_leaf(f"{s.name}__msg", ifc.msg)

  for x in spec.xcel_masters:
    ctrl = "en" if x.protocol == "enrdy" else "val"
    ifc = getattr(top, x.name)
    intern_leaf(f"{x.name}__req__{ctrl}", getattr(ifc.req, ctrl))
    intern_leaf(f"{x.name}__req__rdy", ifc.req.rdy)
    intern_leaf(f"{x.name}__req__msg", ifc.req.msg)
    intern_leaf(f"{x.name}__resp__{ctrl}", getattr(ifc.resp, ctrl))
    intern_leaf(f"{x.name}__resp__rdy", ifc.resp.rdy)
    intern_leaf(f"{x.name}__resp__msg", ifc.resp.msg)

  return slots


def export_sim_cpp_standalone(
    top,
    spec: ComponentInterfaceSpec,
    out_dir: str,
    simobj_name: str,
    snake_name: str,
) -> SimCppExportResult:
  """Export *top* to a standalone C++17 model class via `pymtl3.passes.sim_cpp`.

  Raises RuntimeError if any update/update_ff block cannot be compiled to
  pure C++17 (e.g. if the model uses CL constructs or unsupported Python).
  """
  ok, reason = can_use_sim_cpp_export(top)
  if not ok:
    raise RuntimeError(reason)

  from pymtl3.datatypes._cpp_ext import load_cpp_ext
  from pymtl3.passes.BasePass import PassMetadata
  from pymtl3.passes.sim.PrepareSimPass import PrepareSimPass
  from pymtl3.passes.sim_cpp.CppCodegen import (
      CppKernelBuilder,
      _flatten_bitstruct_leaves,
  )
  from pymtl3.passes.sim_cpp.CppPrepareSimPass import (
      _extract_native_net_copies,
      _resolve_live_signal,
  )
  from pymtl3.passes.sim_cpp.CppSchedulePass import CppGenDAGPass, CppSchedulePass

  cpp_ext = load_cpp_ext()
  CppBitsCls = cpp_ext.Bits

  # Run PyMTL3's C++17 DAG + Kosaraju SCC schedule passes
  LineTraceParamPass()(top)
  CppGenDAGPass()(top)
  WrapGreenletPass()(top)
  CLLineTracePass()(top)
  CppSchedulePass()(top)

  # Lock signals in place so every signal maps to a live CppBits object,
  # ensuring we always unlock even if codegen fails (so backend='auto' can
  # cleanly fall back to Verilator or python_ipc).
  top._sim = PassMetadata()
  PrepareSimPass().create_lock_unlock_simulation(top)
  top.lock_in_simulation()
  try:
    return _export_sim_cpp_locked(
        top,
        spec,
        simobj_name,
        snake_name,
        out_dir,
        CppBitsCls,
        CppKernelBuilder,
        _flatten_bitstruct_leaves,
        _extract_native_net_copies,
        _resolve_live_signal,
    )
  finally:
    top.unlock_simulation()


def _emit_simcpp_header(guard: str, ns_name: str, model_cls: str) -> str:
  return f"""// Auto-generated standalone C++17 RTL model from PyMTL3 sim_cpp pass.
#ifndef {guard}
#define {guard}

#include <cstdint>
#include <memory>
#include <vector>

namespace {ns_name} {{

class {model_cls}
{{
  public:
    {model_cls}();
    ~{model_cls}();

    // Evaluate all combinational @update blocks and nets (with SCC convergence).
    int evalComb();

    // Execute all @update_ff blocks and flip next -> val registers.
    void tickFf();

    // Direct slot accessors for top-level ports (zero Python overhead).
    uint64_t readU64(size_t slot) const;
    void writeU64(size_t slot, uint64_t val);
    void readBytes(size_t slot, size_t nbytes, std::vector<uint8_t> &out) const;
    void writeBytes(size_t slot, const std::vector<uint8_t> &bytes);

  private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
}};

}} // namespace {ns_name}

#endif // {guard}
"""


def _export_sim_cpp_locked(
    top,
    spec: ComponentInterfaceSpec,
    simobj_name: str,
    snake_name: str,
    out_dir: str,
    CppBitsCls,
    CppKernelBuilder,
    _flatten_bitstruct_leaves,
    _extract_native_net_copies,
    _resolve_live_signal,
) -> SimCppExportResult:
  signal_object_mapping = top._sim.signal_object_mapping

  # Collect double-buffered flip-flop target signals (shared by v1 & v2)
  flip_bits = []
  flip_bits_seen = set()
  for sig in top._sched.cpp_double_buffer_signals:
    live_obj, lo, _hi = _resolve_live_signal(sig, signal_object_mapping)
    if lo is not None:
      continue
    if isinstance(live_obj, CppBitsCls):
      if id(live_obj) not in flip_bits_seen:
        flip_bits_seen.add(id(live_obj))
        flip_bits.append(live_obj)
    elif is_bitstruct_inst(live_obj):
      for lf in _flatten_bitstruct_leaves(live_obj, CppBitsCls):
        if id(lf) not in flip_bits_seen:
          flip_bits_seen.add(id(lf))
          flip_bits.append(lf)
    else:
      raise RuntimeError(
          f"Standalone sim_cpp export requires all @update_ff targets to be Bits/BitStruct, "
          f"got {type(live_obj).__name__}"
      )

  # Dispatch automatically to PR #299's v2 ArenaLayout pipeline when installed,
  # or to the v1 CppBitsObject** pipeline on earlier sim_cpp versions.
  if hasattr(CppKernelBuilder, "try_compile_block_ir"):
    return _export_sim_cpp_v2_arena(
        top,
        spec,
        simobj_name,
        snake_name,
        out_dir,
        signal_object_mapping,
        flip_bits,
        CppBitsCls,
        CppKernelBuilder,
        _flatten_bitstruct_leaves,
        _extract_native_net_copies,
        _resolve_live_signal,
    )

  if not hasattr(CppKernelBuilder, "try_compile_block"):
    raise RuntimeError(
        "Installed sim_cpp CppKernelBuilder uses an unrecognized internal API; "
        "use backend='verilator' or 'python_ipc'."
    )

  return _export_sim_cpp_v1(
      top,
      spec,
      simobj_name,
      snake_name,
      out_dir,
      signal_object_mapping,
      flip_bits,
      CppBitsCls,
      CppKernelBuilder,
      _flatten_bitstruct_leaves,
      _extract_native_net_copies,
      _resolve_live_signal,
  )


def _export_sim_cpp_v2_arena(
    top,
    spec: ComponentInterfaceSpec,
    simobj_name: str,
    snake_name: str,
    out_dir: str,
    signal_object_mapping,
    flip_bits,
    CppBitsCls,
    CppKernelBuilder,
    _flatten_bitstruct_leaves,
    _extract_native_net_copies,
    _resolve_live_signal,
) -> SimCppExportResult:
  """Export standalone C++17 model using sim_cpp v2 Split-Width Flat Arena ABI.

  Automatically inherits PR #299's optimizations:
    - Split-width 64B-aligned flat SoA arenas (F32I/F32O/C32/F64I/F64O/C64)
    - Leaf/statement-level SCC de-cycling (`decycle_and_group_sccs`)
    - Template-guided loop rolling for SIMD vectorization (`discover_rolled_batches`)
    - Producer-consumer comb->FF loop fusion (`find_fusable_comb_ff_pairs`)
    - 32-bit native lowering + branchless SSA predication + ROM constant folding
    - Dynamic FF array promotion to contiguous in-place C32 slabs + bulk memcpy flip
  """
  from pymtl3.datatypes import Bits
  from pymtl3.dsl.Connectable import Const
  from pymtl3.passes.sim_cpp.CppArenaOpt import (
      ArenaLayout,
      decycle_and_group_sccs,
      discover_rolled_batches,
      find_fusable_comb_ff_pairs,
  )
  from pymtl3.passes.sim_cpp.CppCodegen import ARENA_ARGS, ARENA_SIG

  # Collect compile-time constant signals (never folding flip_bits or top-level ports)
  const_sig_vals: Dict[int, int] = {}
  flip_id_set_all = {id(b) for b in flip_bits}
  if hasattr(top, "get_all_value_nets"):
    non_const_written = set()
    for writer, sigs in top.get_all_value_nets():
      if not isinstance(writer, Const):
        for sg in sigs:
          if sg is not writer and sg in signal_object_mapping:
            lv = signal_object_mapping[sg][3]
            if isinstance(lv, CppBitsCls):
              non_const_written.add(id(lv))
    for sig, (_c, _i, _il, val) in signal_object_mapping.items():
      if sig.is_top_level_signal() and sig.get_host_component() is top:
        if isinstance(val, CppBitsCls):
          non_const_written.add(id(val))
        elif is_bitstruct_inst(val):
          for lf in _flatten_bitstruct_leaves(val, CppBitsCls):
            non_const_written.add(id(lf))
    for writer, sigs in top.get_all_value_nets():
      if isinstance(writer, Const):
        cobj = writer._dsl.const
        if isinstance(cobj, (Bits, int)) and (isinstance(cobj, int) or cobj.nbits <= 32):
          cval = int(cobj)
          if 0 <= cval <= 0xFFFFFFFF:
            for sg in sigs:
              if sg is not writer and sg in signal_object_mapping:
                lv = signal_object_mapping[sg][3]
                if isinstance(lv, CppBitsCls) and lv.nbits <= 32:
                  oid = id(lv)
                  if oid not in flip_id_set_all and oid not in non_const_written:
                    const_sig_vals[oid] = cval

  builder = CppKernelBuilder(
      top, signal_object_mapping, flip_bits=flip_bits, const_sig_vals=const_sig_vals
  )

  # Phase 1: Lower update & FF blocks into symbolic CompiledBlockIR
  def lower_ir_phase1(ir_items):
    tokens = []
    for item in ir_items:
      kind = item[0]
      if kind == "blk":
        blk = item[1]
        ir = builder.try_compile_block_ir(blk, is_ff=False)
        if ir is None:
          err = builder.failed_blks.get(blk, "unsupported Python construct")
          raise RuntimeError(
              f"sim_cpp v2 standalone export failed on @update block '{blk.__name__}': {err}"
          )
        tokens.append(("block_ir", ir))
      elif kind == "net":
        _, blk, writer, readers = item
        copies = _extract_native_net_copies(
            writer, readers, signal_object_mapping, CppBitsCls
        )
        if copies is None:
          raise RuntimeError(
              f"sim_cpp v2 standalone export failed on non-Bits net '{blk.__name__}'"
          )
        if copies:
          for src, _slo, dst, _dlo, _w in copies:
            if src is not None:
              builder.register_ref_bits(src)
            builder.register_ref_bits(dst)
          tokens.append(("net", copies))
      elif kind == "scc":
        _, sub_ir, watch_vars, err_msg = item
        sub_tokens = lower_ir_phase1(sub_ir)
        watch_bits = []
        watch_seen = set()
        for var in watch_vars:
          live, lo, _hi = _resolve_live_signal(var, signal_object_mapping)
          if isinstance(live, CppBitsCls) and lo is None:
            if id(live) not in watch_seen:
              watch_seen.add(id(live))
              watch_bits.append(live)
              builder.register_ref_bits(live)
          elif is_bitstruct_inst(live) and lo is None:
            for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
              if id(lf) not in watch_seen:
                watch_seen.add(id(lf))
                watch_bits.append(lf)
                builder.register_ref_bits(lf)
          else:
            raise RuntimeError(
                f"sim_cpp v2 standalone export cannot watch non-Bits SCC signal {var!r}"
            )
        scc_reads = {id(b) for b in watch_bits}
        for st in sub_tokens:
          if st[0] == "block_ir":
            scc_reads.update(st[1].read_ids)
          elif st[0] == "net":
            for src, _slo, _dst, _dlo, _w in st[1]:
              if src is not None:
                scc_reads.add(id(src))
        tokens.append(("scc_ir", sub_tokens, watch_bits, err_msg, scc_reads))
    return tokens

  up_p1 = lower_ir_phase1(top._sched.cpp_update_ir)
  ff_p1 = []
  for blk in top._sched.schedule_ff:
    ir = builder.try_compile_block_ir(blk, is_ff=True)
    if ir is None:
      err = builder.failed_blks.get(blk, "unsupported Python construct")
      raise RuntimeError(
          f"sim_cpp v2 standalone export failed on @update_ff block '{blk.__name__}': {err}"
      )
    ff_p1.append(("block_ir", ir))

  # Intern all top-level ports and mark them as external_reads so fusion never
  # elides writes to signals observable by the gem5 SimObject.
  port_slots = _register_port_slots(top, spec, builder, CppBitsCls)
  external_reads = set()
  for b in builder.signal_list:
    builder.register_ref_bits(b)
    external_reads.add(id(b))
  for sig, (_c, _i, _il, val) in signal_object_mapping.items():
    if sig.is_top_level_signal() and sig.get_host_component() is top:
      if isinstance(val, CppBitsCls):
        external_reads.add(id(val))
      elif is_bitstruct_inst(val):
        for lf in _flatten_bitstruct_leaves(val, CppBitsCls):
          external_reads.add(id(lf))

  # Phase 2: SCC de-cycling, template loop rolling, comb->FF fusion, and arena layout
  up_p1 = decycle_and_group_sccs(up_p1, top=top)
  up_p2, comb_batches, bid = discover_rolled_batches(
      up_p1, is_ff=False, batch_counter_start=0, top=top
  )
  ff_p2, ff_batches, _bid = discover_rolled_batches(
      ff_p1, is_ff=True, batch_counter_start=bid, top=top
  )

  fused_pairs = find_fusable_comb_ff_pairs(up_p2, ff_p2, external_reads)
  fused_comb_ids = {cb.batch_id for cb, _fb, _m in fused_pairs}
  ff_to_fused = {fb.batch_id: (cb, m) for cb, fb, m in fused_pairs}

  # Promote safe in-place contiguous C32 slabs for dynamic FF arrays with zero FF readers
  static_scalar_ids = set(external_reads)
  for tok in up_p2 + ff_p2:
    if tok[0] == "block_ir":
      for obj, _nb, _h in tok[1].sig_params:
        static_scalar_ids.add(id(obj))
    elif tok[0] == "rolled":
      for bir in tok[1].blocks:
        for obj, _nb, _h in bir.sig_params:
          static_scalar_ids.add(id(obj))
    elif tok[0] == "net":
      for src, _slo, dst, _dlo, _w in tok[1]:
        if src is not None:
          static_scalar_ids.add(id(src))
        static_scalar_ids.add(id(dst))

  promoted_arr_keys = []
  promoted_elem_ids = set()
  for arr_key, (_aid, objs, nbits) in getattr(builder, "scalar_dyn_arrays", {}).items():
    if len(objs) < 8 or nbits > 32 or arr_key in builder.dyn_arr_non_nb_writes:
      continue
    eids = set(arr_key)
    if not eids.issubset(flip_id_set_all):
      continue
    if not eids.isdisjoint(static_scalar_ids) or not eids.isdisjoint(promoted_elem_ids):
      continue
    wr_set = builder.dyn_arr_writes.get(arr_key, set())
    rd_set = builder.dyn_arr_reads.get(arr_key, set())
    if not wr_set or any(not is_f for (_b, is_f) in wr_set):
      continue
    ff_readers = {b for (b, is_f) in rd_set if is_f}
    if not ff_readers:
      promoted_arr_keys.append(arr_key)
      promoted_elem_ids.update(eids)

  arena_flip_bits = [b for b in flip_bits if id(b) not in promoted_elem_ids]
  arena = ArenaLayout(arena_flip_bits, CppBitsCls, align64=True)
  promoted_bases = {}
  for arr_key in promoted_arr_keys:
    _aid, objs, _nb = builder.scalar_dyn_arrays[arr_key]
    promoted_bases[arr_key] = arena.place_contiguous_comb32_slab(objs)
  arena.plan_from_batches(
      ff_batches, comb_batches, fused_pairs, builder.all_referenced_bits, arena_flip_bits
  )
  # Ensure every interned S[] signal (including top-level ports) has an arena location
  for b in builder.signal_list:
    arena.get_loc(b)

  if hasattr(builder, "emit_scalar_dyn_array_accessors"):
    builder.emit_scalar_dyn_array_accessors(promoted_bases)

  # Phase 3: Emit Arena C++ Functions
  def emit_tokens(toks, fused_ff_mode=False, skip_comb_ids=None) -> List[Tuple[str, bool]]:
    calls: List[Tuple[str, bool]] = []
    for tok in toks:
      kind = tok[0]
      if kind == "block_ir":
        calls.append((builder.emit_block_fn(tok[1], arena), False))
      elif kind == "rolled":
        rb = tok[1]
        if skip_comb_ids and rb.batch_id in skip_comb_ids:
          continue
        if fused_ff_mode and rb.batch_id in ff_to_fused:
          cb, cmap = ff_to_fused[rb.batch_id]
          fn = builder.emit_rolled_batch_fn(rb, arena, fused_comb=cb, comb_to_ff_map=cmap)
        else:
          fn = builder.emit_rolled_batch_fn(rb, arena)
        if fn is not None:
          calls.append((fn, False))
        else:
          for bir in rb.blocks:
            calls.append((builder.emit_block_fn(bir, arena), False))
      elif kind == "net":
        calls.append((builder.emit_net_copy_fn(tok[1], arena), False))
      elif kind == "scc_ir":
        _, sub_toks, watch_bits, _err_msg, _reads = tok
        sub_calls = emit_tokens(sub_toks)
        scc_fn = builder.emit_scc_fn([fn for fn, _ in sub_calls], watch_bits, arena)
        calls.append((scc_fn, True))
    return calls

  up_calls = emit_tokens(up_p2, fused_ff_mode=False, skip_comb_ids=fused_comb_ids)
  ff_calls = emit_tokens(ff_p2, fused_ff_mode=True)
  if arena_flip_bits:
    ff_calls.append((builder.emit_flip_all_fn(arena_flip_bits, arena), False))

  # Emit header + standalone arena-backed C++17 source
  model_cls = f"{simobj_name}SimCppModel"
  ns_name = f"pymtl_simcpp_{snake_name}"
  header_path = os.path.join(out_dir, f"{snake_name}_simcpp.hh")
  source_path = os.path.join(out_dir, f"{snake_name}_simcpp.cc")
  guard = f"__PYMTL3_SIMCPP_{snake_name.upper()}_HH__"

  hh_src = _emit_simcpp_header(guard, ns_name, model_cls)

  up_body = "\n".join(
      f"    if ({fn}({ARENA_ARGS})) return 1;" if ret_int else f"    {fn}({ARENA_ARGS});"
      for fn, ret_int in up_calls
  )
  ff_body = "\n".join(f"    {fn}({ARENA_ARGS});" for fn, _ in ff_calls)

  n_ff32 = len(arena.ff32_objs)
  n_comb32 = len(arena.comb32_objs)
  n_ff64 = len(arena.ff64_objs)
  n_comb64 = len(arena.comb64_objs)

  # Initialize non-zero initial values directly in arena arrays (both In & Out for FFs)
  arena_inits: List[str] = []
  for idx, obj in enumerate(arena.ff32_objs):
    if obj is not None:
      v = int(obj) & 0xFFFFFFFF
      if v != 0:
        arena_inits.append(f"        ff32In.ptr[{idx}] = {v}U; ff32Out.ptr[{idx}] = {v}U;")
  for idx, obj in enumerate(arena.comb32_objs):
    if obj is not None:
      v = int(obj) & 0xFFFFFFFF
      if v != 0:
        arena_inits.append(f"        comb32.ptr[{idx}] = {v}U;")
  for idx, obj in enumerate(arena.ff64_objs):
    if obj is not None:
      v = int(obj) & 0xFFFFFFFFFFFFFFFF
      if v != 0:
        arena_inits.append(f"        ff64In.ptr[{idx}] = {v}ULL; ff64Out.ptr[{idx}] = {v}ULL;")
  for idx, obj in enumerate(arena.comb64_objs):
    if obj is not None:
      v = int(obj) & 0xFFFFFFFFFFFFFFFF
      if v != 0:
        arena_inits.append(f"        comb64.ptr[{idx}] = {v}ULL;")

  # Attach S[] narrow slots directly to arena pointers and initialize wide signals
  num_signals = len(builder.signal_list)
  init_nbits = [int(b.nbits) for b in builder.signal_list]
  nbits_init_str = ", ".join(str(x) for x in init_nbits)

  slot_binds: List[str] = []
  for sidx, b in enumerate(builder.signal_list):
    nb = int(b.nbits)
    nwords = (nb + 63) // 64
    if nwords == 1:
      loc = arena.loc.get(id(b))
      if loc is not None:
        reg, aidx, _anb = loc
        if reg == "ff32":
          slot_binds.append(
              f"        storage[{sidx}].big_val = reinterpret_cast<uint64_t*>(&ff32In.ptr[{aidx}]);"
          )
          slot_binds.append(
              f"        storage[{sidx}].big_next = reinterpret_cast<uint64_t*>(&ff32Out.ptr[{aidx}]);"
          )
        elif reg == "comb32":
          slot_binds.append(
              f"        storage[{sidx}].big_val = reinterpret_cast<uint64_t*>(&comb32.ptr[{aidx}]);"
          )
          slot_binds.append(
              f"        storage[{sidx}].big_next = reinterpret_cast<uint64_t*>(&comb32.ptr[{aidx}]);"
          )
        elif reg == "ff64":
          slot_binds.append(f"        storage[{sidx}].big_val = &ff64In.ptr[{aidx}];")
          slot_binds.append(f"        storage[{sidx}].big_next = &ff64Out.ptr[{aidx}];")
        elif reg == "comb64":
          slot_binds.append(f"        storage[{sidx}].big_val = &comb64.ptr[{aidx}];")
          slot_binds.append(f"        storage[{sidx}].big_next = &comb64.ptr[{aidx}];")
      else:
        v = int(b)
        if v != 0:
          slot_binds.append(f"        storage[{sidx}].val = {v}ULL; storage[{sidx}].next = {v}ULL;")
    else:
      v = int(b)
      for wi in range(nwords):
        wv = (v >> (64 * wi)) & 0xFFFFFFFFFFFFFFFF
        if wv != 0:
          slot_binds.append(
              f"        storage[{sidx}].big_val[{wi}] = {wv}ULL; storage[{sidx}].big_next[{wi}] = {wv}ULL;"
          )

  cc_lines = [
      "// Auto-generated standalone C++17 Arena-Accelerated RTL model (sim_cpp v2).",
      f'#include "{os.path.basename(header_path)}"',
      _standalone_bits_abi_header(),
      f"namespace {ns_name} {{",
      "using namespace pymtl3_standalone;",
      "",
      "// ----------------------------------------------------------------------",
      "// Compiled PyMTL3 sim_cpp v2 static arrays and Arena kernels",
      "// ----------------------------------------------------------------------",
      "\n".join(builder.static_decls),
      "",
      "\n\n".join(builder.func_defs),
      "",
      f"static int _pymtl_eval_comb_all({ARENA_SIG}) {{",
      "    (void)F32I; (void)F32O; (void)C32; (void)F64I; (void)F64O; (void)C64; (void)S;",
      up_body,
      "    return 0;",
      "}",
      "",
      f"static void _pymtl_tick_ff_all({ARENA_SIG}) {{",
      "    (void)F32I; (void)F32O; (void)C32; (void)F64I; (void)F64O; (void)C64; (void)S;",
      ff_body,
      "}",
      "",
      f"static constexpr uint32_t kSignalNbits[{max(1, num_signals)}] = {{",
      f"    {nbits_init_str or '1'}",
      "};",
      "",
      f"struct {model_cls}::Impl {{",
      "    AlignedArena<uint32_t> ff32In;",
      "    AlignedArena<uint32_t> ff32Out;",
      "    AlignedArena<uint32_t> comb32;",
      "    AlignedArena<uint64_t> ff64In;",
      "    AlignedArena<uint64_t> ff64Out;",
      "    AlignedArena<uint64_t> comb64;",
      "    std::vector<CppBitsObject> storage;",
      "    std::vector<CppBitsObject*> slots;",
      "    std::vector<std::vector<uint64_t>> widePool;",
      "",
      "    Impl() {",
      f"        ff32In.init({n_ff32});",
      f"        ff32Out.init({n_ff32});",
      f"        comb32.init({n_comb32});",
      f"        ff64In.init({n_ff64});",
      f"        ff64Out.init({n_ff64});",
      f"        comb64.init({n_comb64});",
      "\n".join(arena_inits),
      f"        constexpr size_t N = {num_signals};",
      "        storage.resize(N);",
      "        slots.resize(N);",
      "        widePool.reserve(N);",
      "        for (size_t i = 0; i < N; ++i) {",
      "            uint32_t nb = kSignalNbits[i];",
      "            uint32_t nw = (nb + 63U) / 64U;",
      "            storage[i].nbits = nb;",
      "            storage[i].nwords = nw;",
      "            storage[i].val = 0;",
      "            storage[i].next = 0;",
      "            if (nw > 1) {",
      "                widePool.emplace_back(2 * nw, 0ULL);",
      "                storage[i].big_val = widePool.back().data();",
      "                storage[i].big_next = widePool.back().data() + nw;",
      "            } else {",
      "                storage[i].big_val = nullptr;",
      "                storage[i].big_next = nullptr;",
      "            }",
      "            slots[i] = &storage[i];",
      "        }",
      "\n".join(slot_binds),
      "    }",
      "};",
      "",
      f"{model_cls}::{model_cls}() : impl_(std::make_unique<Impl>()) {{}}",
      f"{model_cls}::~{model_cls}() = default;",
      "",
      f"int {model_cls}::evalComb() {{",
      "    return _pymtl_eval_comb_all(",
      "        impl_->ff32In.ptr, impl_->ff32Out.ptr, impl_->comb32.ptr,",
      "        impl_->ff64In.ptr, impl_->ff64Out.ptr, impl_->comb64.ptr,",
      "        impl_->slots.data());",
      "}",
      "",
      f"void {model_cls}::tickFf() {{",
      "    _pymtl_tick_ff_all(",
      "        impl_->ff32In.ptr, impl_->ff32Out.ptr, impl_->comb32.ptr,",
      "        impl_->ff64In.ptr, impl_->ff64Out.ptr, impl_->comb64.ptr,",
      "        impl_->slots.data());",
      "}",
      "",
      f"uint64_t {model_cls}::readU64(size_t slot) const {{",
      "    return bits_read_u64(impl_->slots[slot]);",
      "}",
      "",
      f"void {model_cls}::writeU64(size_t slot, uint64_t val) {{",
      "    bits_write_u64(impl_->slots[slot], val);",
      "}",
      "",
      f"void {model_cls}::readBytes(size_t slot, size_t nbytes, std::vector<uint8_t> &out) const {{",
      "    out.assign(nbytes, 0);",
      "    const CppBitsObject *b = impl_->slots[slot];",
      "    for (size_t i = 0; i < nbytes; ++i) {",
      "        uint32_t lo = static_cast<uint32_t>(i * 8);",
      "        if (lo < b->nbits) {",
      "            uint32_t hi = (lo + 8 <= b->nbits) ? (lo + 8) : b->nbits;",
      "            out[i] = static_cast<uint8_t>(bits_slice_u64(b, lo, hi));",
      "        }",
      "    }",
      "}",
      "",
      f"void {model_cls}::writeBytes(size_t slot, const std::vector<uint8_t> &bytes) {{",
      "    CppBitsObject *b = impl_->slots[slot];",
      "    bits_zero_val(b);",
      "    for (size_t i = 0; i < bytes.size(); ++i) {",
      "        uint32_t lo = static_cast<uint32_t>(i * 8);",
      "        if (lo < b->nbits) {",
      "            uint32_t hi = (lo + 8 <= b->nbits) ? (lo + 8) : b->nbits;",
      "            bits_set_slice_u64(b, lo, hi, bytes[i]);",
      "        }",
      "    }",
      "}",
      "",
      f"}} // namespace {ns_name}",
      "",
  ]

  with open(header_path, "w", encoding="utf-8") as f:
    f.write(hh_src)
  with open(source_path, "w", encoding="utf-8") as f:
    f.write("\n".join(cc_lines))

  return SimCppExportResult(
      header_path=header_path,
      source_path=source_path,
      class_name=f"{ns_name}::{model_cls}",
      num_signals=num_signals,
      compiled_blocks=len(builder.compiled_blks),
      port_slots=port_slots,
  )


def _export_sim_cpp_v1(
    top,
    spec: ComponentInterfaceSpec,
    simobj_name: str,
    snake_name: str,
    out_dir: str,
    signal_object_mapping,
    flip_bits,
    CppBitsCls,
    CppKernelBuilder,
    _flatten_bitstruct_leaves,
    _extract_native_net_copies,
    _resolve_live_signal,
) -> SimCppExportResult:
  """Export standalone C++17 model using sim_cpp v1 CppBitsObject** ABI."""
  builder = CppKernelBuilder(top, signal_object_mapping)

  # Lower update IR (combinational blocks, nets, and SCC fixed-point loops)
  def lower_ir(ir_items) -> List[Tuple[str, bool]]:
    calls: List[Tuple[str, bool]] = []
    for item in ir_items:
      kind = item[0]
      if kind == "blk":
        blk = item[1]
        c_fn = builder.try_compile_block(blk, is_ff=False)
        if c_fn is None:
          err = builder.failed_blks.get(blk, "unsupported Python construct")
          raise RuntimeError(
              f"sim_cpp standalone export failed on @update block '{blk.__name__}': {err}"
          )
        calls.append((c_fn, False))
      elif kind == "net":
        _, blk, writer, readers = item
        copies = _extract_native_net_copies(
            writer, readers, signal_object_mapping, CppBitsCls
        )
        if copies is None:
          raise RuntimeError(
              f"sim_cpp standalone export failed on non-Bits net '{blk.__name__}'"
          )
        if copies:
          calls.append((builder.emit_net_copy_fn(copies), False))
      elif kind == "scc":
        _, sub_ir, watch_vars, _err_msg = item
        sub_calls = lower_ir(sub_ir)
        watch_bits = []
        watch_seen = set()
        for var in watch_vars:
          live, lo, _hi = _resolve_live_signal(var, signal_object_mapping)
          if isinstance(live, CppBitsCls) and lo is None:
            if id(live) not in watch_seen:
              watch_seen.add(id(live))
              watch_bits.append(live)
          elif is_bitstruct_inst(live) and lo is None:
            for lf in _flatten_bitstruct_leaves(live, CppBitsCls):
              if id(lf) not in watch_seen:
                watch_seen.add(id(lf))
                watch_bits.append(lf)
          else:
            raise RuntimeError(
                f"sim_cpp standalone export cannot watch non-Bits SCC signal {var!r}"
            )
        scc_fn = builder.emit_scc_fn([fn for fn, _ in sub_calls], watch_bits)
        calls.append((scc_fn, True))
    return calls

  up_calls = lower_ir(top._sched.cpp_update_ir)

  ff_calls: List[Tuple[str, bool]] = []
  for blk in top._sched.schedule_ff:
    c_fn = builder.try_compile_block(blk, is_ff=True)
    if c_fn is None:
      err = builder.failed_blks.get(blk, "unsupported Python construct")
      raise RuntimeError(
          f"sim_cpp standalone export failed on @update_ff block '{blk.__name__}': {err}"
      )
    ff_calls.append((c_fn, False))

  if flip_bits:
    flip_fn = builder.emit_flip_all_fn(flip_bits)
    ff_calls.append((flip_fn, False))

  # Intern all top-level ports so gem5 SimObject can read/write them directly
  port_slots = _register_port_slots(top, spec, builder, CppBitsCls)

  # Emit two clean C++ entrypoints inside the model namespace: evalComb & tickFf
  model_cls = f"{simobj_name}SimCppModel"
  ns_name = f"pymtl_simcpp_{snake_name}"

  num_signals = len(builder.signal_list)
  init_nbits = [int(b.nbits) for b in builder.signal_list]
  init_vals_hex = []
  for b in builder.signal_list:
    nb = int(b.nbits)
    nwords = (nb + 63) // 64
    v = int(b)
    words = [(v >> (64 * w)) & 0xFFFFFFFFFFFFFFFF for w in range(nwords)]
    init_vals_hex.append(words)

  header_path = os.path.join(out_dir, f"{snake_name}_simcpp.hh")
  source_path = os.path.join(out_dir, f"{snake_name}_simcpp.cc")
  guard = f"__PYMTL3_SIMCPP_{snake_name.upper()}_HH__"

  hh_src = _emit_simcpp_header(guard, ns_name, model_cls)

  # Build source file
  up_body = "\n".join(
      f"    if ({fn}(S)) return 1;" if ret_int else f"    {fn}(S);"
      for fn, ret_int in up_calls
  )
  ff_body = "\n".join(f"    {fn}(S);" for fn, _ in ff_calls)

  nbits_init_str = ", ".join(str(x) for x in init_nbits)
  val_inits = []
  for idx, words in enumerate(init_vals_hex):
    if len(words) == 1 and words[0] != 0:
      val_inits.append(f"        storage[{idx}].val = {words[0]}ULL;")
      val_inits.append(f"        storage[{idx}].next = {words[0]}ULL;")
    elif len(words) > 1:
      for wi, wv in enumerate(words):
        if wv != 0:
          val_inits.append(f"        storage[{idx}].big_val[{wi}] = {wv}ULL;")
          val_inits.append(f"        storage[{idx}].big_next[{wi}] = {wv}ULL;")

  cc_lines = [
      "// Auto-generated standalone C++17 RTL model from PyMTL3 sim_cpp pass.",
      f'#include "{os.path.basename(header_path)}"',
      _standalone_bits_abi_header(),
      f"namespace {ns_name} {{",
      "using namespace pymtl3_standalone;",
      "",
      "// ----------------------------------------------------------------------",
      "// Compiled PyMTL3 sim_cpp static arrays and kernels",
      "// ----------------------------------------------------------------------",
      "\n".join(builder.static_decls),
      "",
      "\n\n".join(builder.func_defs),
      "",
      "static int _pymtl_eval_comb_all(CppBitsObject** __restrict S) {",
      up_body or "    (void)S;",
      "    return 0;",
      "}",
      "",
      "static void _pymtl_tick_ff_all(CppBitsObject** __restrict S) {",
      ff_body or "    (void)S;",
      "}",
      "",
      f"static constexpr uint32_t kSignalNbits[{max(1, num_signals)}] = {{",
      f"    {nbits_init_str or '1'}",
      "};",
      "",
      f"struct {model_cls}::Impl {{",
      "    std::vector<CppBitsObject> storage;",
      "    std::vector<CppBitsObject*> slots;",
      "    std::vector<std::vector<uint64_t>> widePool;",
      "",
      "    Impl() {",
      f"        constexpr size_t N = {num_signals};",
      "        storage.resize(N);",
      "        slots.resize(N);",
      "        widePool.reserve(N);",
      "        for (size_t i = 0; i < N; ++i) {",
      "            uint32_t nb = kSignalNbits[i];",
      "            uint32_t nw = (nb + 63U) / 64U;",
      "            storage[i].nbits = nb;",
      "            storage[i].nwords = nw;",
      "            storage[i].val = 0;",
      "            storage[i].next = 0;",
      "            if (nw > 1) {",
      "                widePool.emplace_back(2 * nw, 0ULL);",
      "                storage[i].big_val = widePool.back().data();",
      "                storage[i].big_next = widePool.back().data() + nw;",
      "            } else {",
      "                storage[i].big_val = nullptr;",
      "                storage[i].big_next = nullptr;",
      "            }",
      "            slots[i] = &storage[i];",
      "        }",
      "\n".join(val_inits),
      "    }",
      "};",
      "",
      f"{model_cls}::{model_cls}() : impl_(std::make_unique<Impl>()) {{}}",
      f"{model_cls}::~{model_cls}() = default;",
      "",
      f"int {model_cls}::evalComb() {{",
      "    return _pymtl_eval_comb_all(impl_->slots.data());",
      "}",
      "",
      f"void {model_cls}::tickFf() {{",
      "    _pymtl_tick_ff_all(impl_->slots.data());",
      "}",
      "",
      f"uint64_t {model_cls}::readU64(size_t slot) const {{",
      "    return bits_read_u64(impl_->slots[slot]);",
      "}",
      "",
      f"void {model_cls}::writeU64(size_t slot, uint64_t val) {{",
      "    bits_write_u64(impl_->slots[slot], val);",
      "}",
      "",
      f"void {model_cls}::readBytes(size_t slot, size_t nbytes, std::vector<uint8_t> &out) const {{",
      "    out.assign(nbytes, 0);",
      "    const CppBitsObject *b = impl_->slots[slot];",
      "    for (size_t i = 0; i < nbytes; ++i) {",
      "        uint32_t lo = static_cast<uint32_t>(i * 8);",
      "        if (lo < b->nbits) {",
      "            uint32_t hi = (lo + 8 <= b->nbits) ? (lo + 8) : b->nbits;",
      "            out[i] = static_cast<uint8_t>(bits_slice_u64(b, lo, hi));",
      "        }",
      "    }",
      "}",
      "",
      f"void {model_cls}::writeBytes(size_t slot, const std::vector<uint8_t> &bytes) {{",
      "    CppBitsObject *b = impl_->slots[slot];",
      "    bits_zero_val(b);",
      "    for (size_t i = 0; i < bytes.size(); ++i) {",
      "        uint32_t lo = static_cast<uint32_t>(i * 8);",
      "        if (lo < b->nbits) {",
      "            uint32_t hi = (lo + 8 <= b->nbits) ? (lo + 8) : b->nbits;",
      "            bits_set_slice_u64(b, lo, hi, bytes[i]);",
      "        }",
      "    }",
      "}",
      "",
      f"}} // namespace {ns_name}",
      "",
  ]

  with open(header_path, "w", encoding="utf-8") as f:
    f.write(hh_src)
  with open(source_path, "w", encoding="utf-8") as f:
    f.write("\n".join(cc_lines))

  return SimCppExportResult(
      header_path=header_path,
      source_path=source_path,
      class_name=f"{ns_name}::{model_cls}",
      num_signals=num_signals,
      compiled_blocks=len(builder.compiled_blks),
      port_slots=port_slots,
  )
