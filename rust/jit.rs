//========================================================================
// jit.rs
//========================================================================
// In-process Cranelift JIT compiler for PyMTL3 RTL simulation segments.
//
// Compiles eligible pure-RTL `@update` and `@update_ff` blocks — together
// with fused `NetCopy`, `FlipAll`, and `SccLoop` steps — directly into
// native machine code operating zero-copy in place on the live `Bits`
// storage (`val` / `next` pointers) shared with Python.
//
// Design overview for non-Rust readers:
// - `SignalPtrs` (16 bytes: `{ val: *mut u64, next: *mut u64 }`) gives
//   each JIT-compiled function direct pointer access to every `Bits`
//   signal in the design with zero marshaling between Python and native
//   code. Any non-RTL Python block (CL, FL, greenlets, VCD, line_trace)
//   runs in the same `RustSimEngine` schedule and sees live values
//   immediately.
// - Narrow (`<= 64`-bit) operations, shifts, slices, flips, and copies
//   are emitted inline as native CPU instructions with intra-block
//   register forwarding (`val_cache` / `next_cache`) to avoid redundant
//   memory loads across fused stages. Because every distinct `slot`
//   maps to a unique live `Bits` object (interned by Python `id()`),
//   distinct slots cannot alias; caches conservatively clear at every
//   branch merge, SCC loop, or dynamic array write.
// - Wide (`65..=1023`-bit) copies, flips, and slices call compact
//   `extern "C"` Rust helpers registered as Cranelift symbols.
// - Block-boundary segment chunking (in `RustPrepareSimPass.py`) keeps
//   Cranelift compilation strictly linear on 2,000+ block netlists while
//   ensuring local variables never span two JIT functions.
//
// Quick Cranelift glossary for Python/C++ hardware engineers:
// - `JITModule`: Owns executable memory pages holding compiled machine
//   code; kept alive inside `JitStorage` until the engine is dropped.
// - `FunctionBuilder` / `Variable`: Emits SSA IR; `declare_var` /
//   `def_var` / `use_var` automatically insert phi nodes at CFG joins.
// - `MachMemFlags::trusted()`: Tells Cranelift a pointer load/store is
//   aligned and non-trapping; `.with_readonly(true)` enables hoisting
//   invariant signal-table pointer loads across a fused kernel.
// - `StackSlot`: Explicit stack buffer inside a JIT function frame
//   (used to snapshot wide > 64-bit signals in native SCC loops).
// - `Box<[T]>`: Fixed-length heap-allocated slice (like C++
//   `std::unique_ptr<T[]>` with known length) whose address never moves.
//
// Author : Yanghui Ou
//   Date : Dec 11, 2026

use std::collections::HashMap;

use cranelift::codegen::ir::{
  MachMemFlags, StackSlot, StackSlotData, StackSlotKind,
};
use cranelift::prelude::*;
use cranelift_jit::{JITBuilder, JITModule};
use cranelift_module::{FuncId, Linkage, Module};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyList, PyTuple};

use crate::bits::MAX_LIMBS;

//------------------------------------------------------------------------
// Public Zero-Copy Signal Tables & Kernel Type
//------------------------------------------------------------------------

// Power-of-two 16-byte entry so `ptrs[slot]` compiles to a single shift
// or scaled-immediate load on ARM64 / x86-64.
#[repr(C)]
#[derive(Clone, Copy)]
pub(crate) struct SignalPtrs {
  pub val: *mut u64,
  pub next: *mut u64,
}

// `load_sig_ptr` / `load_sig_ptr_dyn` index `SignalPtrs` with stride 16
// (`slot << 4`, `.next` at offset 8). Enforce layout at compile time.
const _: () = assert!(std::mem::size_of::<SignalPtrs>() == 16);

// Companion metadata table consulted only by wide (`> 64`-bit) helpers.
#[repr(C)]
#[derive(Clone, Copy)]
pub(crate) struct SignalMeta {
  pub nbits: u32,
  pub nwords: u32,
}

// Compiled segment entry point: returns `0` on success, `1` on SCC loop
// non-convergence (> 100 iterations).
// SAFETY: Callers pass valid `SignalPtrs`/`SignalMeta` owned by engine.
pub(crate) type NativeKernelFn =
  unsafe extern "C" fn(*const SignalPtrs, *const SignalMeta) -> i32;

// Owns the finalized Cranelift `JITModule` (executable code pages) plus
// any read-only constant tables baked into the generated machine code.
pub(crate) struct JitStorage {
  _modules: Vec<JITModule>,
  _u32_tables: Vec<Box<[u32]>>,
  _u64_consts: Vec<Box<[u64]>>,
  pub total_code_bytes: usize,
}

impl JitStorage {
  pub(crate) fn new() -> Self {
    Self {
      _modules: Vec::new(),
      _u32_tables: Vec::new(),
      _u64_consts: Vec::new(),
      total_code_bytes: 0,
    }
  }
}

// SAFETY: Finalized Cranelift code pages and boxed read-only tables are
// immutable after creation and only used while holding the Python GIL.
unsafe impl Send for JitStorage {}

// SAFETY: Same as `Send` above — immutable code/tables, GIL-guarded.
unsafe impl Sync for JitStorage {}

//------------------------------------------------------------------------
// Bitmask Helper
//------------------------------------------------------------------------

#[inline(always)]
fn mask64(nbits: u32) -> u64 {
  if nbits >= 64 {
    u64::MAX
  } else if nbits == 0 {
    0
  } else {
    (1u64 << nbits) - 1
  }
}

//------------------------------------------------------------------------
// Compact Runtime Helpers Called by JIT Code for Wide (> 64b) Signals
//------------------------------------------------------------------------

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slots.
unsafe extern "C" fn jit_wide_copy_val(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
  src_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).val;
  let s = (*ptrs.add(src_slot as usize)).val;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(s, d, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slots.
unsafe extern "C" fn jit_wide_copy_to_next(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
  src_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).next;
  let s = (*ptrs.add(src_slot as usize)).val;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(s, d, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slot.
unsafe extern "C" fn jit_wide_zero_val(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).val;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::write_bytes(d, 0, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slot.
unsafe extern "C" fn jit_wide_zero_next(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).next;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::write_bytes(d, 0, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slot.
unsafe extern "C" fn jit_wide_flip(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
) {
  let p = &*ptrs.add(slot as usize);
  let nw = (*meta.add(slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(p.next, p.val, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slot.
unsafe extern "C" fn jit_get_slice_u64(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  lo: u32,
  width: u32,
) -> u64 {
  let src = (*ptrs.add(slot as usize)).val;
  let nw = (*meta.add(slot as usize)).nwords as usize;
  let w = (lo / 64) as usize;
  let o = lo % 64;
  if w >= nw {
    return 0;
  }
  let lo_part = *src.add(w) >> o;
  let hi_part =
    if o != 0 && w + 1 < nw { *src.add(w + 1) << (64 - o) } else { 0 };
  (lo_part | hi_part) & mask64(width)
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slot.
unsafe extern "C" fn jit_set_slice_u64(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  lo: u32,
  width: u32,
  val: u64,
) {
  let dst = (*ptrs.add(slot as usize)).val;
  let m = &*meta.add(slot as usize);
  let nw = m.nwords as usize;
  let v = val & mask64(width);
  let w = (lo / 64) as usize;
  let o = lo % 64;
  if w >= nw {
    return;
  }
  let lo_bits = width.min(64 - o);
  let lo_mask = mask64(lo_bits) << o;
  let cur = *dst.add(w);
  *dst.add(w) = (cur & !lo_mask) | ((v & mask64(lo_bits)) << o);
  if lo_bits < width && w + 1 < nw {
    let hi_bits = width - lo_bits;
    let hi_mask = mask64(hi_bits);
    let hi_cur = *dst.add(w + 1);
    *dst.add(w + 1) = (hi_cur & !hi_mask) | ((v >> lo_bits) & hi_mask);
  }

  // Keep top word masked to `nbits`.
  let top = m.nbits % 64;
  if top != 0 {
    *dst.add(nw - 1) &= mask64(top);
  }
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and in-bounds slots.
unsafe extern "C" fn jit_copy_slice(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
  dst_lo: u32,
  src_slot: u32,
  src_lo: u32,
  width: u32,
) {
  let mut buf = [0u64; MAX_LIMBS];
  let n_chunks = width.div_ceil(64) as usize;
  let mut rem = width;
  let mut slo = src_lo;
  for slot_buf in buf.iter_mut().take(n_chunks) {
    let chunk = rem.min(64);
    *slot_buf = jit_get_slice_u64(ptrs, meta, src_slot, slo, chunk);
    slo += chunk;
    rem -= chunk;
  }
  let mut rem = width;
  let mut dlo = dst_lo;
  for &word in buf.iter().take(n_chunks) {
    let chunk = rem.min(64);
    jit_set_slice_u64(ptrs, meta, dst_slot, dlo, chunk, word);
    dlo += chunk;
    rem -= chunk;
  }
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and `words_ptr` slice.
unsafe extern "C" fn jit_write_const_wide(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
  dst_lo: u32,
  width: u32,
  words_ptr: *const u64,
  num_words: u32,
) {
  let mut rem = width;
  let mut dlo = dst_lo;
  for i in 0..(num_words as usize) {
    if rem == 0 {
      break;
    }
    let chunk = rem.min(64);
    jit_set_slice_u64(
      ptrs,
      meta,
      dst_slot,
      dlo,
      chunk,
      *words_ptr.add(i),
    );
    dlo += chunk;
    rem -= chunk;
  }
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and stack `dst_words`.
unsafe extern "C" fn jit_scc_snap_wide(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  dst_words: *mut u64,
) {
  let src = (*ptrs.add(slot as usize)).val;
  let nw = (*meta.add(slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(src, dst_words, nw);
}

// SAFETY: Called by JIT with valid `ptrs`/`meta` and stack `snap_words`.
unsafe extern "C" fn jit_scc_eq_wide(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  snap_words: *const u64,
) -> u32 {
  let cur = (*ptrs.add(slot as usize)).val;
  let nw = (*meta.add(slot as usize)).nwords as usize;
  for i in 0..nw {
    if *cur.add(i) != *snap_words.add(i) {
      return 0;
    }
  }
  1
}

//------------------------------------------------------------------------
// Compact AST / IR Deserialized from Python Tuples
//------------------------------------------------------------------------
// Tuple schema shared with `pymtl3/passes/sim_rust/RustCodegen.py`:
//
// Expressions (all evaluate to a masked `I64` scalar):
//   ("c", u64)                      Constant 64-bit integer
//   ("v", var_id)                   Local Cranelift SSA `Variable`
//   ("s", slot)                     Read narrow `S[slot].val`
//   ("a", tid, len, idx_expr)       Dynamic array read `S[T[tid][idx]]`
//   ("slc", slot, lo, width)        Constant-offset bit slice read
//   ("sld", slot, idx_expr, width)  Dynamic-offset bit/slice read
//   ("un", op, expr, nbits)         Unary / reduction op
//   ("bin", op, lhs, rhs, nbits)    Binary arithmetic / bitwise / cmp op
//   ("sext", expr, from_w, to_w)    Sign-extension
//   ("ite", cond, then_e, else_e)   Short-circuiting ternary expression
//
// Statements:
//   ("vs", var_id, expr)            Assign local `Variable`
//   ("ss", slot, nb, nbits, expr)   Narrow `@=` (`nb=False`) / `<<=`
//   ("as", tid, len, idx, nb, w, e) Dynamic array element store
//   ("slc", slot, lo, width, expr)  Constant-offset bit slice store
//   ("sld", slot, idx, width, expr) Dynamic-offset bit slice store
//   ("wc", dst, src, nb)            Wide (> 64b) whole-signal copy
//   ("wcar", dst, tid, len, i, nb)  Wide copy from dynamic array element
//   ("wcaw", tid, len, i, src, nb)  Wide copy into dynamic array element
//   ("wz", dst, nb)                 Zero wide signal `.val` / `.next`
//   ("wza", tid, len, idx, nb)      Zero dynamic wide array element
//   ("ncs", d, dlo, s, slo, w)      General net slice copy (inlined/wide)
//   ("ncw", dst, dlo, w, words)     Wide constant net write
//   ("flip", [slot, ...])           Posedge `val = next` flip batch
//   ("if", cond, then_s, else_s)    Structured branch
//   ("scc", [watch, ...], body_s)   Native fixed-point SCC loop (<= 100)

#[derive(Clone, Copy)]
enum UnOp {
  BitNot,
  Neg,
  Bool,
  LogNot,
  RedAnd,
  RedOr,
  RedXor,
}

#[derive(Clone, Copy)]
enum BinOp {
  Add,
  Sub,
  Mul,
  Div,
  Mod,
  And,
  Or,
  Xor,
  Shl,
  Shr,
  Eq,
  Ne,
  Lt,
  Le,
  Gt,
  Ge,
}

enum JitExpr {
  Const(u64),
  Var(u32),
  Sig(u32),
  Arr { table_id: usize, len: u32, idx: Box<JitExpr> },
  SliceConst { slot: u32, lo: u32, width: u32 },
  SliceDyn { slot: u32, idx: Box<JitExpr>, width: u32 },
  Unary { op: UnOp, expr: Box<JitExpr>, nbits: u32 },
  Binary { op: BinOp, lhs: Box<JitExpr>, rhs: Box<JitExpr>, nbits: u32 },
  Sext { expr: Box<JitExpr>, from_nbits: u32, to_nbits: u32 },
  Ite { cond: Box<JitExpr>, then_e: Box<JitExpr>, else_e: Box<JitExpr> },
}

enum JitStmt {
  VarSet {
    var_id: u32,
    expr: JitExpr,
  },
  SigSet {
    slot: u32,
    non_blocking: bool,
    nbits: u32,
    expr: JitExpr,
  },
  ArrSet {
    table_id: usize,
    len: u32,
    idx: JitExpr,
    non_blocking: bool,
    nbits: u32,
    expr: JitExpr,
  },
  SliceSetConst {
    slot: u32,
    lo: u32,
    width: u32,
    expr: JitExpr,
  },
  SliceSetDyn {
    slot: u32,
    idx: JitExpr,
    width: u32,
    expr: JitExpr,
  },
  WideCopy {
    dst_slot: u32,
    src_slot: u32,
    non_blocking: bool,
  },
  WideCopyArrRead {
    dst_slot: u32,
    table_id: usize,
    len: u32,
    idx: JitExpr,
    non_blocking: bool,
  },
  WideCopyArrWrite {
    table_id: usize,
    len: u32,
    idx: JitExpr,
    src_slot: u32,
    non_blocking: bool,
  },
  WideZero {
    dst_slot: u32,
    non_blocking: bool,
  },
  WideZeroArr {
    table_id: usize,
    len: u32,
    idx: JitExpr,
    non_blocking: bool,
  },
  NetCopySlice {
    dst_slot: u32,
    dst_lo: u32,
    src_slot: u32,
    src_lo: u32,
    width: u32,
  },
  NetConstWide {
    dst_slot: u32,
    dst_lo: u32,
    width: u32,
    words: Box<[u64]>,
  },
  Flip(Vec<u32>),
  If {
    cond: JitExpr,
    then_body: Vec<JitStmt>,
    else_body: Vec<JitStmt>,
  },
  Scc {
    watch_slots: Vec<u32>,
    body: Vec<JitStmt>,
  },
}

//------------------------------------------------------------------------
// Python Tuple -> Rust IR Parsing
//------------------------------------------------------------------------

fn parse_expr(obj: &Bound<'_, PyAny>) -> PyResult<JitExpr> {
  let tup = obj.cast::<PyTuple>()?;
  let tag: String = tup.get_item(0)?.extract()?;
  match tag.as_str() {
    "c" => Ok(JitExpr::Const(tup.get_item(1)?.extract()?)),
    "v" => Ok(JitExpr::Var(tup.get_item(1)?.extract()?)),
    "s" => Ok(JitExpr::Sig(tup.get_item(1)?.extract()?)),
    "a" => {
      let len: u32 = tup.get_item(2)?.extract()?;
      if len == 0 {
        return Err(PyValueError::new_err(
          "Dynamic array length must be > 0",
        ));
      }
      Ok(JitExpr::Arr {
        table_id: tup.get_item(1)?.extract()?,
        len,
        idx: Box::new(parse_expr(&tup.get_item(3)?)?),
      })
    }
    "slc" => Ok(JitExpr::SliceConst {
      slot: tup.get_item(1)?.extract()?,
      lo: tup.get_item(2)?.extract()?,
      width: tup.get_item(3)?.extract()?,
    }),
    "sld" => Ok(JitExpr::SliceDyn {
      slot: tup.get_item(1)?.extract()?,
      idx: Box::new(parse_expr(&tup.get_item(2)?)?),
      width: tup.get_item(3)?.extract()?,
    }),
    "un" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      let op = match op_s.as_str() {
        "not" => UnOp::BitNot,
        "neg" => UnOp::Neg,
        "bool" => UnOp::Bool,
        "lnot" => UnOp::LogNot,
        "red_and" => UnOp::RedAnd,
        "red_or" => UnOp::RedOr,
        "red_xor" => UnOp::RedXor,
        _ => {
          return Err(PyValueError::new_err(format!("Bad unop {op_s}")))
        }
      };
      Ok(JitExpr::Unary {
        op,
        expr: Box::new(parse_expr(&tup.get_item(2)?)?),
        nbits: tup.get_item(3)?.extract()?,
      })
    }
    "bin" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      let op = match op_s.as_str() {
        "add" => BinOp::Add,
        "sub" => BinOp::Sub,
        "mul" => BinOp::Mul,
        "div" => BinOp::Div,
        "mod" => BinOp::Mod,
        "and" => BinOp::And,
        "or" => BinOp::Or,
        "xor" => BinOp::Xor,
        "shl" => BinOp::Shl,
        "shr" => BinOp::Shr,
        "eq" => BinOp::Eq,
        "ne" => BinOp::Ne,
        "lt" => BinOp::Lt,
        "le" => BinOp::Le,
        "gt" => BinOp::Gt,
        "ge" => BinOp::Ge,
        _ => {
          return Err(PyValueError::new_err(format!("Bad binop {op_s}")))
        }
      };
      Ok(JitExpr::Binary {
        op,
        lhs: Box::new(parse_expr(&tup.get_item(2)?)?),
        rhs: Box::new(parse_expr(&tup.get_item(3)?)?),
        nbits: tup.get_item(4)?.extract()?,
      })
    }
    "sext" => Ok(JitExpr::Sext {
      expr: Box::new(parse_expr(&tup.get_item(1)?)?),
      from_nbits: tup.get_item(2)?.extract()?,
      to_nbits: tup.get_item(3)?.extract()?,
    }),
    "ite" => Ok(JitExpr::Ite {
      cond: Box::new(parse_expr(&tup.get_item(1)?)?),
      then_e: Box::new(parse_expr(&tup.get_item(2)?)?),
      else_e: Box::new(parse_expr(&tup.get_item(3)?)?),
    }),
    _ => Err(PyValueError::new_err(format!("Unknown expr tag: {tag}"))),
  }
}

fn parse_stmts(obj: &Bound<'_, PyAny>) -> PyResult<Vec<JitStmt>> {
  let list = obj.cast::<PyList>()?;
  let mut out = Vec::with_capacity(list.len());
  for item in list.iter() {
    out.push(parse_stmt(&item)?);
  }
  Ok(out)
}

fn parse_stmt(obj: &Bound<'_, PyAny>) -> PyResult<JitStmt> {
  let tup = obj.cast::<PyTuple>()?;
  let tag: String = tup.get_item(0)?.extract()?;
  match tag.as_str() {
    "vs" => Ok(JitStmt::VarSet {
      var_id: tup.get_item(1)?.extract()?,
      expr: parse_expr(&tup.get_item(2)?)?,
    }),
    "ss" => Ok(JitStmt::SigSet {
      slot: tup.get_item(1)?.extract()?,
      non_blocking: tup.get_item(2)?.extract()?,
      nbits: tup.get_item(3)?.extract()?,
      expr: parse_expr(&tup.get_item(4)?)?,
    }),
    "as" => {
      let len: u32 = tup.get_item(2)?.extract()?;
      if len == 0 {
        return Err(PyValueError::new_err(
          "Dynamic array length must be > 0",
        ));
      }
      Ok(JitStmt::ArrSet {
        table_id: tup.get_item(1)?.extract()?,
        len,
        idx: parse_expr(&tup.get_item(3)?)?,
        non_blocking: tup.get_item(4)?.extract()?,
        nbits: tup.get_item(5)?.extract()?,
        expr: parse_expr(&tup.get_item(6)?)?,
      })
    }
    "slc" => Ok(JitStmt::SliceSetConst {
      slot: tup.get_item(1)?.extract()?,
      lo: tup.get_item(2)?.extract()?,
      width: tup.get_item(3)?.extract()?,
      expr: parse_expr(&tup.get_item(4)?)?,
    }),
    "sld" => Ok(JitStmt::SliceSetDyn {
      slot: tup.get_item(1)?.extract()?,
      idx: parse_expr(&tup.get_item(2)?)?,
      width: tup.get_item(3)?.extract()?,
      expr: parse_expr(&tup.get_item(4)?)?,
    }),
    "wc" => Ok(JitStmt::WideCopy {
      dst_slot: tup.get_item(1)?.extract()?,
      src_slot: tup.get_item(2)?.extract()?,
      non_blocking: tup.get_item(3)?.extract()?,
    }),
    "wcar" => Ok(JitStmt::WideCopyArrRead {
      dst_slot: tup.get_item(1)?.extract()?,
      table_id: tup.get_item(2)?.extract()?,
      len: tup.get_item(3)?.extract()?,
      idx: parse_expr(&tup.get_item(4)?)?,
      non_blocking: tup.get_item(5)?.extract()?,
    }),
    "wcaw" => Ok(JitStmt::WideCopyArrWrite {
      table_id: tup.get_item(1)?.extract()?,
      len: tup.get_item(2)?.extract()?,
      idx: parse_expr(&tup.get_item(3)?)?,
      src_slot: tup.get_item(4)?.extract()?,
      non_blocking: tup.get_item(5)?.extract()?,
    }),
    "wz" => Ok(JitStmt::WideZero {
      dst_slot: tup.get_item(1)?.extract()?,
      non_blocking: tup.get_item(2)?.extract()?,
    }),
    "wza" => Ok(JitStmt::WideZeroArr {
      table_id: tup.get_item(1)?.extract()?,
      len: tup.get_item(2)?.extract()?,
      idx: parse_expr(&tup.get_item(3)?)?,
      non_blocking: tup.get_item(4)?.extract()?,
    }),
    "ncs" => Ok(JitStmt::NetCopySlice {
      dst_slot: tup.get_item(1)?.extract()?,
      dst_lo: tup.get_item(2)?.extract()?,
      src_slot: tup.get_item(3)?.extract()?,
      src_lo: tup.get_item(4)?.extract()?,
      width: tup.get_item(5)?.extract()?,
    }),
    "ncw" => {
      let words: Vec<u64> = tup.get_item(4)?.extract()?;
      Ok(JitStmt::NetConstWide {
        dst_slot: tup.get_item(1)?.extract()?,
        dst_lo: tup.get_item(2)?.extract()?,
        width: tup.get_item(3)?.extract()?,
        words: words.into_boxed_slice(),
      })
    }
    "flip" => Ok(JitStmt::Flip(tup.get_item(1)?.extract()?)),
    "if" => Ok(JitStmt::If {
      cond: parse_expr(&tup.get_item(1)?)?,
      then_body: parse_stmts(&tup.get_item(2)?)?,
      else_body: parse_stmts(&tup.get_item(3)?)?,
    }),
    "scc" => Ok(JitStmt::Scc {
      watch_slots: tup.get_item(1)?.extract()?,
      body: parse_stmts(&tup.get_item(2)?)?,
    }),
    _ => Err(PyValueError::new_err(format!("Unknown stmt tag: {tag}"))),
  }
}

//------------------------------------------------------------------------
// Cranelift Helper Function Registry
//------------------------------------------------------------------------

struct HelperIds {
  wide_copy_val: FuncId,
  wide_copy_to_next: FuncId,
  wide_zero_val: FuncId,
  wide_zero_next: FuncId,
  wide_flip: FuncId,
  get_slice_u64: FuncId,
  set_slice_u64: FuncId,
  copy_slice: FuncId,
  write_const_wide: FuncId,
  scc_snap_wide: FuncId,
  scc_eq_wide: FuncId,
}

fn register_helpers(builder: &mut JITBuilder) {
  builder.symbol("jit_wide_copy_val", jit_wide_copy_val as *const u8);
  builder
    .symbol("jit_wide_copy_to_next", jit_wide_copy_to_next as *const u8);
  builder.symbol("jit_wide_zero_val", jit_wide_zero_val as *const u8);
  builder.symbol("jit_wide_zero_next", jit_wide_zero_next as *const u8);
  builder.symbol("jit_wide_flip", jit_wide_flip as *const u8);
  builder.symbol("jit_get_slice_u64", jit_get_slice_u64 as *const u8);
  builder.symbol("jit_set_slice_u64", jit_set_slice_u64 as *const u8);
  builder.symbol("jit_copy_slice", jit_copy_slice as *const u8);
  builder
    .symbol("jit_write_const_wide", jit_write_const_wide as *const u8);
  builder.symbol("jit_scc_snap_wide", jit_scc_snap_wide as *const u8);
  builder.symbol("jit_scc_eq_wide", jit_scc_eq_wide as *const u8);
}

fn declare_helpers(module: &mut JITModule) -> Result<HelperIds, String> {
  let target_cfg = module.target_config();
  let ptr_t = target_cfg.pointer_type();
  let mut decl = |name: &str,
                  params: &[Type],
                  ret: Option<Type>|
   -> Result<FuncId, String> {
    let mut sig = module.make_signature();
    for &t in params {
      sig.params.push(AbiParam::new(t));
    }
    if let Some(r) = ret {
      sig.returns.push(AbiParam::new(r));
    }
    module
      .declare_function(name, Linkage::Import, &sig)
      .map_err(|e| format!("Declare {name}: {e}"))
  };

  Ok(HelperIds {
    wide_copy_val: decl(
      "jit_wide_copy_val",
      &[ptr_t, ptr_t, types::I32, types::I32],
      None,
    )?,
    wide_copy_to_next: decl(
      "jit_wide_copy_to_next",
      &[ptr_t, ptr_t, types::I32, types::I32],
      None,
    )?,
    wide_zero_val: decl(
      "jit_wide_zero_val",
      &[ptr_t, ptr_t, types::I32],
      None,
    )?,
    wide_zero_next: decl(
      "jit_wide_zero_next",
      &[ptr_t, ptr_t, types::I32],
      None,
    )?,
    wide_flip: decl("jit_wide_flip", &[ptr_t, ptr_t, types::I32], None)?,
    get_slice_u64: decl(
      "jit_get_slice_u64",
      &[ptr_t, ptr_t, types::I32, types::I32, types::I32],
      Some(types::I64),
    )?,
    set_slice_u64: decl(
      "jit_set_slice_u64",
      &[ptr_t, ptr_t, types::I32, types::I32, types::I32, types::I64],
      None,
    )?,
    copy_slice: decl(
      "jit_copy_slice",
      &[
        ptr_t,
        ptr_t,
        types::I32,
        types::I32,
        types::I32,
        types::I32,
        types::I32,
      ],
      None,
    )?,
    write_const_wide: decl(
      "jit_write_const_wide",
      &[
        ptr_t,
        ptr_t,
        types::I32,
        types::I32,
        types::I32,
        ptr_t,
        types::I32,
      ],
      None,
    )?,
    scc_snap_wide: decl(
      "jit_scc_snap_wide",
      &[ptr_t, ptr_t, types::I32, ptr_t],
      None,
    )?,
    scc_eq_wide: decl(
      "jit_scc_eq_wide",
      &[ptr_t, ptr_t, types::I32, ptr_t],
      Some(types::I32),
    )?,
  })
}

//------------------------------------------------------------------------
// Per-Function Code Emitter
//------------------------------------------------------------------------

struct FnEmitter<'a, 'b> {
  fb: FunctionBuilder<'a>,
  module: &'b mut JITModule,
  helpers: &'b HelperIds,
  ptr_t: Type,
  ptrs_arg: Value,
  meta_arg: Value,
  sig_meta: &'b [SignalMeta],
  table_ptrs: &'b [*const u32],
  u64_consts: &'b mut Vec<Box<[u64]>>,
  vars: HashMap<u32, Variable>,

  // Straight-line register-forwarding caches (cleared across control-flow
  // merges, loops, and dynamic array writes).
  val_cache: HashMap<u32, Value>,
  next_cache: HashMap<u32, Value>,

  // Cached helper `FuncRef`s inside this function.
  func_refs: HashMap<FuncId, cranelift::codegen::ir::FuncRef>,

  // Shared error-exit block returning `1` (SCC > 100 iters).
  err_block: Option<Block>,
}

impl<'a, 'b> FnEmitter<'a, 'b> {
  fn clear_caches(&mut self) {
    self.val_cache.clear();
    self.next_cache.clear();
  }

  fn get_var(&mut self, id: u32) -> Variable {
    if let Some(&v) = self.vars.get(&id) {
      return v;
    }
    let v = self.fb.declare_var(types::I64);
    let zero = self.fb.ins().iconst(types::I64, 0);
    self.fb.def_var(v, zero);
    self.vars.insert(id, v);
    v
  }

  fn helper_ref(
    &mut self,
    fid: FuncId,
  ) -> cranelift::codegen::ir::FuncRef {
    if let Some(&fr) = self.func_refs.get(&fid) {
      return fr;
    }
    let fr = self.module.declare_func_in_func(fid, self.fb.func);
    self.func_refs.insert(fid, fr);
    fr
  }

  fn get_err_block(&mut self) -> Block {
    if let Some(b) = self.err_block {
      return b;
    }
    let b = self.fb.create_block();
    self.err_block = Some(b);
    b
  }

  fn load_sig_ptr(&mut self, slot: u32, non_blocking: bool) -> Value {
    let ro = MachMemFlags::trusted().with_readonly(true);
    let off = (slot as i32) * 16 + if non_blocking { 8 } else { 0 };
    self.fb.ins().load(self.ptr_t, ro, self.ptrs_arg, off)
  }

  fn load_sig_ptr_dyn(
    &mut self,
    slot_i32: Value,
    non_blocking: bool,
  ) -> Value {
    let ro = MachMemFlags::trusted().with_readonly(true);
    let slot_i64 = self.fb.ins().uextend(self.ptr_t, slot_i32);
    let byte_off = self.fb.ins().ishl_imm_u(slot_i64, 4);
    let entry_addr = self.fb.ins().iadd(self.ptrs_arg, byte_off);
    let field_off = if non_blocking { 8 } else { 0 };
    self.fb.ins().load(self.ptr_t, ro, entry_addr, field_off)
  }

  fn load_arr_slot_u32(
    &mut self,
    table_id: usize,
    len: u32,
    idx_val: Value,
  ) -> Value {
    let ro = MachMemFlags::trusted().with_readonly(true);

    // Clamp index to `len - 1` so out-of-range hardware bitpatterns never
    // read out of bounds.
    let max_i = self.fb.ins().iconst(types::I64, (len - 1) as i64);
    let in_bounds =
      self.fb.ins().icmp(IntCC::UnsignedLessThan, idx_val, max_i);
    let clamped = self.fb.ins().select(in_bounds, idx_val, max_i);
    let byte_off = self.fb.ins().ishl_imm_u(clamped, 2);
    let base =
      self.fb.ins().iconst(self.ptr_t, self.table_ptrs[table_id] as i64);
    let addr = self.fb.ins().iadd(base, byte_off);
    self.fb.ins().load(types::I32, ro, addr, 0)
  }

  fn read_narrow_val(&mut self, slot: u32) -> Value {
    if let Some(&v) = self.val_cache.get(&slot) {
      return v;
    }
    let p = self.load_sig_ptr(slot, false);
    let v = self.fb.ins().load(types::I64, MachMemFlags::trusted(), p, 0);
    self.val_cache.insert(slot, v);
    v
  }

  fn read_narrow_next(&mut self, slot: u32) -> Value {
    if let Some(&v) = self.next_cache.get(&slot) {
      return v;
    }
    let p = self.load_sig_ptr(slot, true);
    let v = self.fb.ins().load(types::I64, MachMemFlags::trusted(), p, 0);
    self.next_cache.insert(slot, v);
    v
  }

  fn write_narrow(&mut self, slot: u32, non_blocking: bool, val: Value) {
    let p = self.load_sig_ptr(slot, non_blocking);
    self.fb.ins().store(MachMemFlags::trusted(), val, p, 0);
    if non_blocking {
      self.next_cache.insert(slot, val);
    } else {
      self.val_cache.insert(slot, val);
    }
  }

  fn apply_mask(&mut self, val: Value, nbits: u32) -> Value {
    if nbits >= 64 {
      val
    } else {
      let m = self.fb.ins().iconst(types::I64, mask64(nbits) as i64);
      self.fb.ins().band(val, m)
    }
  }

  fn emit_expr(&mut self, expr: &JitExpr) -> Value {
    match expr {
      JitExpr::Const(v) => self.fb.ins().iconst(types::I64, *v as i64),
      JitExpr::Var(id) => {
        let var = self.get_var(*id);
        self.fb.use_var(var)
      }
      JitExpr::Sig(slot) => self.read_narrow_val(*slot),
      JitExpr::Arr { table_id, len, idx } => {
        let idx_v = self.emit_expr(idx);
        let slot_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let val_p = self.load_sig_ptr_dyn(slot_i32, false);
        self.fb.ins().load(types::I64, MachMemFlags::trusted(), val_p, 0)
      }
      JitExpr::SliceConst { slot, lo, width } => {
        if self.sig_meta[*slot as usize].nwords == 1 {
          let v = self.read_narrow_val(*slot);
          let shifted = if *lo == 0 {
            v
          } else {
            self.fb.ins().ushr_imm_u(v, *lo as i64)
          };
          self.apply_mask(shifted, *width)
        } else {
          let fr = self.helper_ref(self.helpers.get_slice_u64);
          let s_v = self.fb.ins().iconst(types::I32, *slot as i64);
          let lo_v = self.fb.ins().iconst(types::I32, *lo as i64);
          let w_v = self.fb.ins().iconst(types::I32, *width as i64);
          let call = self
            .fb
            .ins()
            .call(fr, &[self.ptrs_arg, self.meta_arg, s_v, lo_v, w_v]);
          self.fb.inst_results(call)[0]
        }
      }
      JitExpr::SliceDyn { slot, idx, width } => {
        let idx_v = self.emit_expr(idx);
        if self.sig_meta[*slot as usize].nwords == 1 {
          let v = self.read_narrow_val(*slot);
          let c64 = self.fb.ins().iconst(types::I64, 64);
          let ok =
            self.fb.ins().icmp(IntCC::UnsignedLessThan, idx_v, c64);
          let sh = self.fb.ins().ushr(v, idx_v);
          let zero = self.fb.ins().iconst(types::I64, 0);
          let sel = self.fb.ins().select(ok, sh, zero);
          self.apply_mask(sel, *width)
        } else {
          let fr = self.helper_ref(self.helpers.get_slice_u64);
          let s_v = self.fb.ins().iconst(types::I32, *slot as i64);
          let lo_v = self.fb.ins().ireduce(types::I32, idx_v);
          let w_v = self.fb.ins().iconst(types::I32, *width as i64);
          let call = self
            .fb
            .ins()
            .call(fr, &[self.ptrs_arg, self.meta_arg, s_v, lo_v, w_v]);
          self.fb.inst_results(call)[0]
        }
      }
      JitExpr::Unary { op, expr, nbits } => {
        let v = self.emit_expr(expr);
        match op {
          UnOp::BitNot => {
            let inv = self.fb.ins().bnot(v);
            self.apply_mask(inv, *nbits)
          }
          UnOp::Neg => {
            let neg = self.fb.ins().ineg(v);
            self.apply_mask(neg, *nbits)
          }
          UnOp::Bool | UnOp::RedOr => {
            let cmp = self.fb.ins().icmp_imm_s(IntCC::NotEqual, v, 0);
            self.fb.ins().uextend(types::I64, cmp)
          }
          UnOp::LogNot => {
            let cmp = self.fb.ins().icmp_imm_s(IntCC::Equal, v, 0);
            self.fb.ins().uextend(types::I64, cmp)
          }
          UnOp::RedAnd => {
            let m =
              self.fb.ins().iconst(types::I64, mask64(*nbits) as i64);
            let masked = self.fb.ins().band(v, m);
            let cmp = self.fb.ins().icmp(IntCC::Equal, masked, m);
            self.fb.ins().uextend(types::I64, cmp)
          }
          UnOp::RedXor => {
            let masked = self.apply_mask(v, *nbits);
            let pop = self.fb.ins().popcnt(masked);
            self.fb.ins().band_imm_u(pop, 1)
          }
        }
      }
      JitExpr::Binary { op, lhs, rhs, nbits } => {
        let a = self.emit_expr(lhs);
        let b = self.emit_expr(rhs);
        match op {
          BinOp::Add => {
            let r = self.fb.ins().iadd(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Sub => {
            let r = self.fb.ins().isub(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Mul => {
            let r = self.fb.ins().imul(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Div => {
            // Guard against division by zero on speculative paths.
            let one = self.fb.ins().iconst(types::I64, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().udiv(a, safe_b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Mod => {
            let one = self.fb.ins().iconst(types::I64, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().urem(a, safe_b);
            self.apply_mask(r, *nbits)
          }
          BinOp::And => {
            let r = self.fb.ins().band(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Or => {
            let r = self.fb.ins().bor(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Xor => {
            let r = self.fb.ins().bxor(a, b);
            self.apply_mask(r, *nbits)
          }
          BinOp::Shl => {
            // PyMTL3 `Bits`: shift >= nbits produces 0 (whereas hardware
            // shift masks shift amount mod 64).
            let lim =
              self.fb.ins().iconst(types::I64, (*nbits).min(64) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ishl(a, b);
            let zero = self.fb.ins().iconst(types::I64, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask(sel, *nbits)
          }
          BinOp::Shr => {
            let lim =
              self.fb.ins().iconst(types::I64, (*nbits).min(64) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ushr(a, b);
            let zero = self.fb.ins().iconst(types::I64, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask(sel, *nbits)
          }
          BinOp::Eq => {
            let c = self.fb.ins().icmp(IntCC::Equal, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
          BinOp::Ne => {
            let c = self.fb.ins().icmp(IntCC::NotEqual, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
          BinOp::Lt => {
            let c = self.fb.ins().icmp(IntCC::UnsignedLessThan, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
          BinOp::Le => {
            let c =
              self.fb.ins().icmp(IntCC::UnsignedLessThanOrEqual, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
          BinOp::Gt => {
            let c = self.fb.ins().icmp(IntCC::UnsignedGreaterThan, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
          BinOp::Ge => {
            let c =
              self.fb.ins().icmp(IntCC::UnsignedGreaterThanOrEqual, a, b);
            self.fb.ins().uextend(types::I64, c)
          }
        }
      }
      JitExpr::Sext { expr, from_nbits, to_nbits } => {
        let v = self.emit_expr(expr);
        let shifted_v = if *from_nbits < 64 {
          let sh = (64 - *from_nbits) as i64;
          let l = self.fb.ins().ishl_imm_u(v, sh);
          self.fb.ins().sshr_imm_u(l, sh)
        } else {
          v
        };
        self.apply_mask(shifted_v, *to_nbits)
      }
      JitExpr::Ite { cond, then_e, else_e } => {
        let c = self.emit_expr(cond);
        let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
        let then_blk = self.fb.create_block();
        let else_blk = self.fb.create_block();
        let merge_blk = self.fb.create_block();
        self.fb.append_block_param(merge_blk, types::I64);

        self.fb.ins().brif(nz, then_blk, &[], else_blk, &[]);
        self.clear_caches();

        self.fb.switch_to_block(then_blk);
        self.fb.seal_block(then_blk);
        let tv = self.emit_expr(then_e);
        self.fb.ins().jump(merge_blk, &[tv.into()]);
        self.clear_caches();

        self.fb.switch_to_block(else_blk);
        self.fb.seal_block(else_blk);
        let ev = self.emit_expr(else_e);
        self.fb.ins().jump(merge_blk, &[ev.into()]);
        self.clear_caches();

        self.fb.switch_to_block(merge_blk);
        self.fb.seal_block(merge_blk);
        self.fb.block_params(merge_blk)[0]
      }
    }
  }

  fn emit_stmts(&mut self, stmts: &[JitStmt]) {
    for stmt in stmts {
      self.emit_stmt(stmt);
    }
  }

  fn emit_stmt(&mut self, stmt: &JitStmt) {
    match stmt {
      JitStmt::VarSet { var_id, expr } => {
        let v = self.emit_expr(expr);
        let var = self.get_var(*var_id);
        self.fb.def_var(var, v);
      }

      JitStmt::SigSet { slot, non_blocking, nbits, expr } => {
        let v = self.emit_expr(expr);
        let masked = self.apply_mask(v, *nbits);
        self.write_narrow(*slot, *non_blocking, masked);
      }

      JitStmt::ArrSet {
        table_id,
        len,
        idx,
        non_blocking,
        nbits,
        expr,
      } => {
        let idx_v = self.emit_expr(idx);
        let val_v = self.emit_expr(expr);
        let masked = self.apply_mask(val_v, *nbits);
        let slot_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let dst_p = self.load_sig_ptr_dyn(slot_i32, *non_blocking);
        self.fb.ins().store(MachMemFlags::trusted(), masked, dst_p, 0);
        if *non_blocking {
          self.next_cache.clear();
        } else {
          self.val_cache.clear();
        }
      }

      JitStmt::SliceSetConst { slot, lo, width, expr } => {
        let v = self.emit_expr(expr);
        if self.sig_meta[*slot as usize].nwords == 1 {
          let nb = self.sig_meta[*slot as usize].nbits;
          if *lo == 0 && *width == nb {
            let masked = self.apply_mask(v, nb);
            self.write_narrow(*slot, false, masked);
          } else {
            let cur = self.read_narrow_val(*slot);
            let m = mask64(*width);
            let clr =
              self.fb.ins().iconst(types::I64, !(m << *lo) as i64);
            let keep = self.fb.ins().band(cur, clr);
            let vm = self.apply_mask(v, *width);
            let ins_bits = if *lo == 0 {
              vm
            } else {
              self.fb.ins().ishl_imm_u(vm, *lo as i64)
            };
            let next_v = self.fb.ins().bor(keep, ins_bits);
            self.write_narrow(*slot, false, next_v);
          }
        } else {
          let fr = self.helper_ref(self.helpers.set_slice_u64);
          let s_v = self.fb.ins().iconst(types::I32, *slot as i64);
          let lo_v = self.fb.ins().iconst(types::I32, *lo as i64);
          let w_v = self.fb.ins().iconst(types::I32, *width as i64);
          self
            .fb
            .ins()
            .call(fr, &[self.ptrs_arg, self.meta_arg, s_v, lo_v, w_v, v]);
          self.val_cache.remove(slot);
        }
      }

      JitStmt::SliceSetDyn { slot, idx, width, expr } => {
        let idx_v = self.emit_expr(idx);
        let v = self.emit_expr(expr);
        let fr = self.helper_ref(self.helpers.set_slice_u64);
        let s_v = self.fb.ins().iconst(types::I32, *slot as i64);
        let lo_v = self.fb.ins().ireduce(types::I32, idx_v);
        let w_v = self.fb.ins().iconst(types::I32, *width as i64);
        self
          .fb
          .ins()
          .call(fr, &[self.ptrs_arg, self.meta_arg, s_v, lo_v, w_v, v]);
        self.val_cache.remove(slot);
      }

      JitStmt::WideCopy { dst_slot, src_slot, non_blocking } => {
        let fid = if *non_blocking {
          self.helpers.wide_copy_to_next
        } else {
          self.helpers.wide_copy_val
        };
        let fr = self.helper_ref(fid);
        let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
        let s_v = self.fb.ins().iconst(types::I32, *src_slot as i64);
        self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, d_v, s_v]);
      }

      JitStmt::WideCopyArrRead {
        dst_slot,
        table_id,
        len,
        idx,
        non_blocking,
      } => {
        let idx_v = self.emit_expr(idx);
        let src_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
        let fid = if *non_blocking {
          self.helpers.wide_copy_to_next
        } else {
          self.helpers.wide_copy_val
        };
        let fr = self.helper_ref(fid);
        self
          .fb
          .ins()
          .call(fr, &[self.ptrs_arg, self.meta_arg, d_v, src_i32]);
      }

      JitStmt::WideCopyArrWrite {
        table_id,
        len,
        idx,
        src_slot,
        non_blocking,
      } => {
        let idx_v = self.emit_expr(idx);
        let dst_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let s_v = self.fb.ins().iconst(types::I32, *src_slot as i64);
        let fid = if *non_blocking {
          self.helpers.wide_copy_to_next
        } else {
          self.helpers.wide_copy_val
        };
        let fr = self.helper_ref(fid);
        self
          .fb
          .ins()
          .call(fr, &[self.ptrs_arg, self.meta_arg, dst_i32, s_v]);
      }

      JitStmt::WideZero { dst_slot, non_blocking } => {
        let fid = if *non_blocking {
          self.helpers.wide_zero_next
        } else {
          self.helpers.wide_zero_val
        };
        let fr = self.helper_ref(fid);
        let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
        self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, d_v]);
      }

      JitStmt::WideZeroArr { table_id, len, idx, non_blocking } => {
        let idx_v = self.emit_expr(idx);
        let dst_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let fid = if *non_blocking {
          self.helpers.wide_zero_next
        } else {
          self.helpers.wide_zero_val
        };
        let fr = self.helper_ref(fid);
        self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, dst_i32]);
      }

      JitStmt::NetCopySlice {
        dst_slot,
        dst_lo,
        src_slot,
        src_lo,
        width,
      } => {
        let d_meta = self.sig_meta[*dst_slot as usize];
        let s_meta = self.sig_meta[*src_slot as usize];
        if d_meta.nwords == 1 && s_meta.nwords == 1 {
          let sv = self.read_narrow_val(*src_slot);
          let bits = if *src_lo == 0 && *width == s_meta.nbits {
            sv
          } else {
            let sh = if *src_lo == 0 {
              sv
            } else {
              self.fb.ins().ushr_imm_u(sv, *src_lo as i64)
            };
            self.apply_mask(sh, *width)
          };
          if *dst_lo == 0 && *width == d_meta.nbits {
            self.write_narrow(*dst_slot, false, bits);
          } else {
            let cur = self.read_narrow_val(*dst_slot);
            let m = mask64(*width);
            let clr =
              self.fb.ins().iconst(types::I64, !(m << *dst_lo) as i64);
            let keep = self.fb.ins().band(cur, clr);
            let ins_b = if *dst_lo == 0 {
              bits
            } else {
              self.fb.ins().ishl_imm_u(bits, *dst_lo as i64)
            };
            let out = self.fb.ins().bor(keep, ins_b);
            self.write_narrow(*dst_slot, false, out);
          }
        } else if *dst_lo == 0
          && *src_lo == 0
          && *width == d_meta.nbits
          && *width == s_meta.nbits
        {
          let fr = self.helper_ref(self.helpers.wide_copy_val);
          let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
          let s_v = self.fb.ins().iconst(types::I32, *src_slot as i64);
          self
            .fb
            .ins()
            .call(fr, &[self.ptrs_arg, self.meta_arg, d_v, s_v]);
        } else {
          let fr = self.helper_ref(self.helpers.copy_slice);
          let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
          let dlo_v = self.fb.ins().iconst(types::I32, *dst_lo as i64);
          let s_v = self.fb.ins().iconst(types::I32, *src_slot as i64);
          let slo_v = self.fb.ins().iconst(types::I32, *src_lo as i64);
          let w_v = self.fb.ins().iconst(types::I32, *width as i64);
          self.fb.ins().call(
            fr,
            &[self.ptrs_arg, self.meta_arg, d_v, dlo_v, s_v, slo_v, w_v],
          );
          self.val_cache.remove(dst_slot);
        }
      }

      JitStmt::NetConstWide { dst_slot, dst_lo, width, words } => {
        let num_w = words.len() as u32;
        let owned = words.clone();
        let ptr = owned.as_ptr() as i64;
        self.u64_consts.push(owned);
        let fr = self.helper_ref(self.helpers.write_const_wide);
        let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
        let dlo_v = self.fb.ins().iconst(types::I32, *dst_lo as i64);
        let w_v = self.fb.ins().iconst(types::I32, *width as i64);
        let p_v = self.fb.ins().iconst(self.ptr_t, ptr);
        let nw_v = self.fb.ins().iconst(types::I32, num_w as i64);
        self.fb.ins().call(
          fr,
          &[self.ptrs_arg, self.meta_arg, d_v, dlo_v, w_v, p_v, nw_v],
        );
        self.val_cache.remove(dst_slot);
      }

      JitStmt::Flip(slots) => {
        for &slot in slots {
          if self.sig_meta[slot as usize].nwords == 1 {
            let nv = self.read_narrow_next(slot);
            self.write_narrow(slot, false, nv);
          } else {
            let fr = self.helper_ref(self.helpers.wide_flip);
            let s_v = self.fb.ins().iconst(types::I32, slot as i64);
            self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, s_v]);
          }
        }
      }

      JitStmt::If { cond, then_body, else_body } => {
        let c = self.emit_expr(cond);
        let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
        let then_blk = self.fb.create_block();
        let else_blk = self.fb.create_block();
        let merge_blk = self.fb.create_block();

        self.fb.ins().brif(nz, then_blk, &[], else_blk, &[]);
        self.clear_caches();

        self.fb.switch_to_block(then_blk);
        self.fb.seal_block(then_blk);
        self.emit_stmts(then_body);
        self.fb.ins().jump(merge_blk, &[]);
        self.clear_caches();

        self.fb.switch_to_block(else_blk);
        self.fb.seal_block(else_blk);
        self.emit_stmts(else_body);
        self.fb.ins().jump(merge_blk, &[]);
        self.clear_caches();

        self.fb.switch_to_block(merge_blk);
        self.fb.seal_block(merge_blk);
      }

      JitStmt::Scc { watch_slots, body } => {
        self.emit_scc_loop(watch_slots, body);
      }
    }
  }

  fn emit_scc_loop(&mut self, watch_slots: &[u32], body: &[JitStmt]) {
    let iter_var = self.fb.declare_var(types::I32);
    let zero32 = self.fb.ins().iconst(types::I32, 0);
    self.fb.def_var(iter_var, zero32);

    // Allocate stack slots for watched signals (1 `Variable` per narrow
    // signal, or an explicit stack buffer for wide signals).
    let mut narrow_snaps: Vec<(u32, Variable)> = Vec::new();
    let mut wide_snaps: Vec<(u32, StackSlot)> = Vec::new();
    for &slot in watch_slots {
      let nw = self.sig_meta[slot as usize].nwords;
      if nw == 1 {
        let v = self.fb.declare_var(types::I64);
        let z = self.fb.ins().iconst(types::I64, 0);
        self.fb.def_var(v, z);
        narrow_snaps.push((slot, v));
      } else {
        let ss = self.fb.create_sized_stack_slot(StackSlotData::new(
          StackSlotKind::ExplicitSlot,
          nw * 8,
          3,
        ));
        wide_snaps.push((slot, ss));
      }
    }

    let loop_hdr = self.fb.create_block();
    let loop_body = self.fb.create_block();
    let loop_done = self.fb.create_block();
    let err_blk = self.get_err_block();

    self.clear_caches();
    self.fb.ins().jump(loop_hdr, &[]);

    self.fb.switch_to_block(loop_hdr);
    let it = self.fb.use_var(iter_var);
    let it_next = self.fb.ins().iadd_imm_s(it, 1);
    self.fb.def_var(iter_var, it_next);
    let over =
      self.fb.ins().icmp_imm_s(IntCC::SignedGreaterThan, it_next, 100);
    self.fb.ins().brif(over, err_blk, &[], loop_body, &[]);

    self.fb.switch_to_block(loop_body);
    self.fb.seal_block(loop_body);

    // 1. Snapshot all watched signals
    for &(slot, var) in &narrow_snaps {
      let cur = self.read_narrow_val(slot);
      self.fb.def_var(var, cur);
    }
    for &(slot, ss) in &wide_snaps {
      let addr = self.fb.ins().stack_addr(self.ptr_t, ss, 0);
      let s_v = self.fb.ins().iconst(types::I32, slot as i64);
      let fr = self.helper_ref(self.helpers.scc_snap_wide);
      self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, s_v, addr]);
    }

    // 2. Execute SCC body in intra-SCC forward order
    self.emit_stmts(body);

    // 3. Check convergence: OR all differences (`diff != 0` => iterate)
    let mut any_diff = self.fb.ins().iconst(types::I64, 0);
    for &(slot, var) in &narrow_snaps {
      let prev = self.fb.use_var(var);
      let cur = self.read_narrow_val(slot);
      let d = self.fb.ins().bxor(prev, cur);
      any_diff = self.fb.ins().bor(any_diff, d);
    }
    for &(slot, ss) in &wide_snaps {
      let addr = self.fb.ins().stack_addr(self.ptr_t, ss, 0);
      let s_v = self.fb.ins().iconst(types::I32, slot as i64);
      let fr = self.helper_ref(self.helpers.scc_eq_wide);
      let call = self
        .fb
        .ins()
        .call(fr, &[self.ptrs_arg, self.meta_arg, s_v, addr]);
      let eq = self.fb.inst_results(call)[0];
      let neq = self.fb.ins().icmp_imm_s(IntCC::Equal, eq, 0);
      let neq64 = self.fb.ins().uextend(types::I64, neq);
      any_diff = self.fb.ins().bor(any_diff, neq64);
    }

    let changed = self.fb.ins().icmp_imm_s(IntCC::NotEqual, any_diff, 0);
    self.clear_caches();
    self.fb.ins().brif(changed, loop_hdr, &[], loop_done, &[]);

    self.fb.seal_block(loop_hdr);
    self.fb.switch_to_block(loop_done);
    self.fb.seal_block(loop_done);
  }
}

//------------------------------------------------------------------------
// Public Segment Compilation Entry Point
//------------------------------------------------------------------------

// Compiles multiple Python IR segments into one shared Cranelift
// `JITModule` (one ISA setup + one finalization pass per model).
// Block-boundary chunking happens in `RustPrepareSimPass.py` so local
// variables inside an `@update` block never cross Cranelift functions.
pub(crate) fn compile_segments(
  storage: &mut JitStorage,
  segments_py: &Bound<'_, PyList>,
  tables_py: &Bound<'_, PyList>,
  sig_meta: &[SignalMeta],
) -> PyResult<Vec<Vec<NativeKernelFn>>> {
  let mut parsed_segs: Vec<Vec<JitStmt>> =
    Vec::with_capacity(segments_py.len());
  let mut any_nonempty = false;
  for seg in segments_py.iter() {
    let stmts = parse_stmts(&seg)?;
    if !stmts.is_empty() {
      any_nonempty = true;
    }
    parsed_segs.push(stmts);
  }
  if !any_nonempty {
    return Ok(vec![Vec::new(); parsed_segs.len()]);
  }

  // Own every dynamic-index slot table in `storage` so its address stays
  // valid for the lifetime of the compiled code.
  let table_base_idx = storage._u32_tables.len();
  for item in tables_py.iter() {
    let vec_u32: Vec<u32> = item.extract()?;
    storage._u32_tables.push(vec_u32.into_boxed_slice());
  }
  let table_ptrs: Vec<*const u32> = storage._u32_tables[table_base_idx..]
    .iter()
    .map(|b| b.as_ptr())
    .collect();

  // Initialize one Cranelift `JITModule` shared across all segments.
  let mut flag_builder = settings::builder();
  flag_builder
    .set("opt_level", "speed")
    .map_err(|e| PyValueError::new_err(format!("Cranelift flag: {e}")))?;
  let isa_builder = cranelift_native::builder()
    .map_err(|e| PyValueError::new_err(format!("Cranelift ISA: {e}")))?;
  let isa =
    isa_builder.finish(settings::Flags::new(flag_builder)).map_err(
      |e| PyValueError::new_err(format!("Cranelift target: {e}")),
    )?;

  let mut jit_builder =
    JITBuilder::with_isa(isa, cranelift_module::default_libcall_names());
  register_helpers(&mut jit_builder);
  let mut module = JITModule::new(jit_builder);
  let helpers =
    declare_helpers(&mut module).map_err(PyValueError::new_err)?;
  let target_cfg = module.target_config();
  let ptr_t = target_cfg.pointer_type();

  let mut seg_func_ids: Vec<Vec<FuncId>> =
    Vec::with_capacity(parsed_segs.len());
  let mut fb_ctx = FunctionBuilderContext::new();

  for (seg_idx, stmts) in parsed_segs.iter().enumerate() {
    let mut chunk_ids = Vec::new();
    if !stmts.is_empty() {
      let mut ctx = module.make_context();
      let mut sig = module.make_signature();
      sig.params.push(AbiParam::new(ptr_t));
      sig.params.push(AbiParam::new(ptr_t));
      sig.returns.push(AbiParam::new(types::I32));
      ctx.func.signature = sig;

      {
        let mut fb = FunctionBuilder::new(&mut ctx.func, &mut fb_ctx);
        let entry = fb.create_block();
        fb.append_block_params_for_function_params(entry);
        fb.switch_to_block(entry);
        fb.seal_block(entry);
        let ptrs_arg = fb.block_params(entry)[0];
        let meta_arg = fb.block_params(entry)[1];

        let mut em = FnEmitter {
          fb,
          module: &mut module,
          helpers: &helpers,
          ptr_t,
          ptrs_arg,
          meta_arg,
          sig_meta,
          table_ptrs: &table_ptrs,
          u64_consts: &mut storage._u64_consts,
          vars: HashMap::new(),
          val_cache: HashMap::new(),
          next_cache: HashMap::new(),
          func_refs: HashMap::new(),
          err_block: None,
        };

        em.emit_stmts(stmts);
        let zero = em.fb.ins().iconst(types::I32, 0);
        em.fb.ins().return_(&[zero]);

        if let Some(eb) = em.err_block {
          em.fb.switch_to_block(eb);
          em.fb.seal_block(eb);
          let one = em.fb.ins().iconst(types::I32, 1);
          em.fb.ins().return_(&[one]);
        }

        em.fb.finalize(target_cfg);
      }

      let name = format!("seg_{seg_idx}");
      let fid = module
        .declare_function(&name, Linkage::Export, &ctx.func.signature)
        .map_err(|e| {
          PyValueError::new_err(format!("Declare {name}: {e}"))
        })?;
      module.define_function(fid, &mut ctx).map_err(|e| {
        PyValueError::new_err(format!("Define {name}: {e}"))
      })?;
      if let Some(cc) = ctx.compiled_code() {
        storage.total_code_bytes += cc.code_buffer().len();
      }
      module.clear_context(&mut ctx);
      chunk_ids.push(fid);
    }
    seg_func_ids.push(chunk_ids);
  }

  module
    .finalize_definitions()
    .map_err(|e| PyValueError::new_err(format!("Finalize JIT: {e}")))?;

  let mut out = Vec::with_capacity(seg_func_ids.len());
  for chunk_ids in seg_func_ids {
    let mut fns = Vec::with_capacity(chunk_ids.len());
    for fid in chunk_ids {
      let ptr = module.get_finalized_function(fid);

      // SAFETY: `ptr` was produced by Cranelift for signature
      // `extern "C" fn(*const SignalPtrs, *const SignalMeta) -> i32`, and
      // `module` is stored in `storage._modules` so code stays mapped.
      let f: NativeKernelFn = unsafe { std::mem::transmute(ptr) };
      fns.push(f);
    }
    out.push(fns);
  }

  storage._modules.push(module);
  Ok(out)
}
