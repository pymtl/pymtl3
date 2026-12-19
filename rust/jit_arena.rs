//========================================================================
// jit_arena.rs
//========================================================================
// Split-Width Flat SoA Arena + Native 128-bit SIMD (`types::I32X4`)
// Cranelift JIT compiler for PyMTL3 `RustCompiledPassGroup`.
//
// Key optimizations over baseline `jit.rs`:
//   1. Split-Width Flat SoA Arena addressing:
//      <=32-bit FFs in 64B-aligned `F32I`/`F32O` (4B/signal),
//      <=32-bit comb wires in `C32`, 33..64-bit FFs in `F64I`/`F64O`,
//      33..64-bit comb wires in `C64`, wide (>64-bit) via `SignalPtrs`.
//   2. Template-Guided Rolled Loops (`ArenaStmt::RolledLoop`):
//      Homogeneous batches (M >= 4) of identical AST blocks compile to ONE
//      compact loop instead of M unrolled copies, cutting JIT compile time
//      and L1I machine-code footprint by up to 1000x.
//   3. Automatic 128-bit `types::I32X4` SIMD Vectorization (4x interleaved
//      = 16 lanes/iter = 64B cache-line chunk + 4-lane cleanup + scalar tail):
//      Affine unit-stride, constant-table, and 4-lane gather-pack rolled loops
//      (1D chains, ALU pipelines, 2D systolic arrays, Omega/butterfly networks)
//      execute in native NEON / SSE2-AVX vector registers with broadcast reset
//      hoisting and branchless `bitselect` / `select`.
//   5. Fused Zero-Copy Ping-Pong Batch Loop (`NativeArenaBatchFn`):
//      Compiles `sim_tick_n(N)` into a single Cranelift function that
//      swaps `(F32I, F32O)` / `(F64I, F64O)` SSA pointers each cycle
//      (zero memcpy), elides dead observer-comb blocks on inner cycles
//      0..N-2, syncs back once, and materializes all comb outputs at end.
//
// Author : Moyang Wang
//   Date : Dec 15, 2026

use std::collections::{HashMap, HashSet};

use cranelift::codegen::ir::{
  MachMemFlags, StackSlot, StackSlotData, StackSlotKind,
};
use cranelift::prelude::*;
use cranelift_jit::{JITBuilder, JITModule};
use cranelift_module::{FuncId, Linkage, Module};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyList, PyTuple};

use crate::jit::{SignalMeta, SignalPtrs};

//------------------------------------------------------------------------
// Arena Region & Slot Metadata
//------------------------------------------------------------------------

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ArenaRegion {
  Ff32 = 0,
  Comb32 = 1,
  Ff64 = 2,
  Comb64 = 3,
  Wide = 4,
}

impl ArenaRegion {
  fn from_u8(v: u8) -> PyResult<Self> {
    match v {
      0 => Ok(ArenaRegion::Ff32),
      1 => Ok(ArenaRegion::Comb32),
      2 => Ok(ArenaRegion::Ff64),
      3 => Ok(ArenaRegion::Comb64),
      4 => Ok(ArenaRegion::Wide),
      _ => Err(PyValueError::new_err(format!("Invalid ArenaRegion: {v}"))),
    }
  }
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct ArenaSlot {
  pub region: ArenaRegion,
  pub idx: u32,
}

// Compiled arena segment entry point:
//   (F32I, F32O, C32, F64I, F64O, C64, ptrs, meta) -> i32
pub(crate) type NativeArenaFn = unsafe extern "C" fn(
  *mut u32,
  *mut u32,
  *mut u32,
  *mut u64,
  *mut u64,
  *mut u64,
  *const SignalPtrs,
  *const SignalMeta,
) -> i32;

// Compiled fused `sim_tick_n(N)` entry point:
//   (n_cycles, F32I, F32O, C32, F64I, F64O, C64, ptrs, meta) -> i32
pub(crate) type NativeArenaBatchFn = unsafe extern "C" fn(
  u64,
  *mut u32,
  *mut u32,
  *mut u32,
  *mut u64,
  *mut u64,
  *mut u64,
  *const SignalPtrs,
  *const SignalMeta,
) -> i32;

pub(crate) struct ArenaJitStorage {
  _modules: Vec<JITModule>,
  _u32_tables: Vec<Box<[u32]>>,
  _u64_consts: Vec<Box<[u64]>>,
  pub total_code_bytes: usize,
}

impl ArenaJitStorage {
  pub(crate) fn new() -> Self {
    Self {
      _modules: Vec::new(),
      _u32_tables: Vec::new(),
      _u64_consts: Vec::new(),
      total_code_bytes: 0,
    }
  }
}

unsafe impl Send for ArenaJitStorage {}
unsafe impl Sync for ArenaJitStorage {}

//------------------------------------------------------------------------
// Bitmask Helpers & Runtime Extern "C" Helpers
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

#[inline(always)]
fn mask32(nbits: u32) -> u32 {
  if nbits >= 32 {
    u32::MAX
  } else if nbits == 0 {
    0
  } else {
    (1u32 << nbits) - 1
  }
}

// Bulk memcpy flip of contiguous F32O -> F32I and F64O -> F64I arrays.
unsafe extern "C" fn jit_arena_flip_bulk(
  f32_i: *mut u32,
  f32_o: *const u32,
  n_ff32: u32,
  f64_i: *mut u64,
  f64_o: *const u64,
  n_ff64: u32,
) {
  if n_ff32 > 0 {
    std::ptr::copy_nonoverlapping(f32_o, f32_i, n_ff32 as usize);
  }
  if n_ff64 > 0 {
    std::ptr::copy_nonoverlapping(f64_o, f64_i, n_ff64 as usize);
  }
}

// Syncs canonical `(F32I, F32O, F64I, F64O)` after ping-pong pointer swaps
// so live Python `Bits` pointers see the exact final FF state.
unsafe extern "C" fn jit_arena_sync_pingpong(
  cur_f32: *const u32,
  orig_f32_i: *mut u32,
  orig_f32_o: *mut u32,
  n_ff32: u32,
  cur_f64: *const u64,
  orig_f64_i: *mut u64,
  orig_f64_o: *mut u64,
  n_ff64: u32,
) {
  let swapped = (n_ff32 > 0 && cur_f32 != orig_f32_i as *const u32)
    || (n_ff64 > 0 && cur_f64 != orig_f64_i as *const u64);
  if swapped {
    if n_ff32 > 0 {
      std::ptr::copy_nonoverlapping(cur_f32, orig_f32_i, n_ff32 as usize);
    }
    if n_ff64 > 0 {
      std::ptr::copy_nonoverlapping(cur_f64, orig_f64_i, n_ff64 as usize);
    }
  } else {
    if n_ff32 > 0 {
      std::ptr::copy_nonoverlapping(
        orig_f32_i,
        orig_f32_o,
        n_ff32 as usize,
      );
    }
    if n_ff64 > 0 {
      std::ptr::copy_nonoverlapping(
        orig_f64_i,
        orig_f64_o,
        n_ff64 as usize,
      );
    }
  }
}

// Wide (> 64-bit) runtime helpers (shared semantics with `jit.rs`).
unsafe extern "C" fn arena_wide_copy_val(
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

unsafe extern "C" fn arena_wide_copy_to_next(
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

unsafe extern "C" fn arena_wide_zero_val(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).val;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::write_bytes(d, 0, nw);
}

unsafe extern "C" fn arena_wide_zero_next(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
) {
  let d = (*ptrs.add(dst_slot as usize)).next;
  let nw = (*meta.add(dst_slot as usize)).nwords as usize;
  std::ptr::write_bytes(d, 0, nw);
}

unsafe extern "C" fn arena_wide_flip(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
) {
  let p = &*ptrs.add(slot as usize);
  let nw = (*meta.add(slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(p.next, p.val, nw);
}

unsafe extern "C" fn arena_get_slice_u64(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  lo: u32,
  width: u32,
) -> u64 {
  let m = &*meta.add(slot as usize);
  if m.nbits <= 32 {
    let v = *((*ptrs.add(slot as usize)).val as *const u32) as u64;
    return if lo >= 64 { 0 } else { (v >> lo) & mask64(width) };
  }
  let src = (*ptrs.add(slot as usize)).val;
  let nw = m.nwords as usize;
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

unsafe extern "C" fn arena_set_slice_u64(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  lo: u32,
  width: u32,
  val: u64,
) {
  let m = &*meta.add(slot as usize);
  if m.nbits <= 32 {
    if lo >= 32 {
      return;
    }
    let dst = (*ptrs.add(slot as usize)).val as *mut u32;
    let v = val & mask64(width);
    let mask = (mask64(width) << lo) as u32;
    let cur = *dst;
    *dst = ((cur & !mask) | ((v << lo) as u32)) & mask32(m.nbits);
    return;
  }
  let dst = (*ptrs.add(slot as usize)).val;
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
  let top = m.nbits % 64;
  if top != 0 {
    *dst.add(nw - 1) &= mask64(top);
  }
}

unsafe extern "C" fn arena_copy_slice(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  dst_slot: u32,
  dst_lo: u32,
  src_slot: u32,
  src_lo: u32,
  width: u32,
) {
  let mut buf = [0u64; crate::bits::MAX_LIMBS];
  let n_chunks = width.div_ceil(64) as usize;
  let mut rem = width;
  let mut slo = src_lo;
  for slot_buf in buf.iter_mut().take(n_chunks) {
    let chunk = rem.min(64);
    *slot_buf = arena_get_slice_u64(ptrs, meta, src_slot, slo, chunk);
    slo += chunk;
    rem -= chunk;
  }
  let mut rem = width;
  let mut dlo = dst_lo;
  for &word in buf.iter().take(n_chunks) {
    let chunk = rem.min(64);
    arena_set_slice_u64(ptrs, meta, dst_slot, dlo, chunk, word);
    dlo += chunk;
    rem -= chunk;
  }
}

unsafe extern "C" fn arena_write_const_wide(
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
    arena_set_slice_u64(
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

unsafe extern "C" fn arena_scc_snap_wide(
  ptrs: *const SignalPtrs,
  meta: *const SignalMeta,
  slot: u32,
  dst_words: *mut u64,
) {
  let src = (*ptrs.add(slot as usize)).val;
  let nw = (*meta.add(slot as usize)).nwords as usize;
  std::ptr::copy_nonoverlapping(src, dst_words, nw);
}

unsafe extern "C" fn arena_scc_eq_wide(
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
// IR Definitions (Scalar Arena IR + Structured RolledLoop IR)
//------------------------------------------------------------------------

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

// Parameter access pattern inside a `RolledLoop` over `i = 0..M`.
#[derive(Clone, Copy)]
enum RolledParam {
  // Loop-invariant scalar signal (e.g. `s.reset`).
  Broadcast { region: ArenaRegion, idx: u32 },
  // Unit-stride contiguous signal `region[base + i]`.
  Affine1 { region: ArenaRegion, base: u32 },
  // Gather-indexed signal `region[u32_table[table_id][i]]`.
  Gather { region: ArenaRegion, table_id: usize },
  // Loop-invariant 32-bit constant.
  ConstBroadcast(u32),
  // Per-iteration 32-bit constant `u32_table[table_id][i]`.
  ConstTable(usize),
}

enum RolledExpr {
  Const(u32),
  Var(u32),
  Param(usize),
  Slice { expr: Box<RolledExpr>, lo: u32, width: u32 },
  Unary { op: UnOp, expr: Box<RolledExpr>, nbits: u32 },
  Binary { op: BinOp, lhs: Box<RolledExpr>, rhs: Box<RolledExpr>, nbits: u32 },
  Select { cond: Box<RolledExpr>, then_e: Box<RolledExpr>, else_e: Box<RolledExpr> },
}

enum RolledStmt {
  VarSet { var_id: u32, expr: RolledExpr },
  ParamStore { param_idx: usize, non_blocking: bool, nbits: u32, expr: RolledExpr },
  If { cond: RolledExpr, then_body: Vec<RolledStmt>, else_body: Vec<RolledStmt> },
}

enum ArenaExpr {
  Const(u64),
  Var(u32),
  Sig(u32),
  Arr { table_id: usize, len: u32, idx: Box<ArenaExpr> },
  RomLoad { table_id: usize, len: u32, idx: Box<ArenaExpr> },
  C32ArrLoad { base: u32, len: u32, idx: Box<ArenaExpr> },
  SliceConst { slot: u32, lo: u32, width: u32 },
  SliceDyn { slot: u32, idx: Box<ArenaExpr>, width: u32 },
  Unary { op: UnOp, expr: Box<ArenaExpr>, nbits: u32 },
  Binary { op: BinOp, lhs: Box<ArenaExpr>, rhs: Box<ArenaExpr>, nbits: u32 },
  Sext { expr: Box<ArenaExpr>, from_nbits: u32, to_nbits: u32 },
  Ite { cond: Box<ArenaExpr>, then_e: Box<ArenaExpr>, else_e: Box<ArenaExpr> },
  Select { cond: Box<ArenaExpr>, then_e: Box<ArenaExpr>, else_e: Box<ArenaExpr> },
}

enum ArenaStmt {
  VarSet { var_id: u32, expr: ArenaExpr },
  SigSet { slot: u32, non_blocking: bool, nbits: u32, expr: ArenaExpr },
  ArrSet {
    table_id: usize,
    len: u32,
    idx: ArenaExpr,
    non_blocking: bool,
    nbits: u32,
    expr: ArenaExpr,
  },
  C32ArrSet {
    base: u32,
    len: u32,
    nbits: u32,
    idx: ArenaExpr,
    expr: ArenaExpr,
  },
  SliceSetConst { slot: u32, lo: u32, width: u32, expr: ArenaExpr },
  SliceSetDyn { slot: u32, idx: ArenaExpr, width: u32, expr: ArenaExpr },
  WideCopy { dst_slot: u32, src_slot: u32, non_blocking: bool },
  WideCopyArrRead {
    dst_slot: u32,
    table_id: usize,
    len: u32,
    idx: ArenaExpr,
    non_blocking: bool,
  },
  WideCopyArrWrite {
    table_id: usize,
    len: u32,
    idx: ArenaExpr,
    src_slot: u32,
    non_blocking: bool,
  },
  WideZero { dst_slot: u32, non_blocking: bool },
  WideZeroArr { table_id: usize, len: u32, idx: ArenaExpr, non_blocking: bool },
  NetCopySlice {
    dst_slot: u32,
    dst_lo: u32,
    src_slot: u32,
    src_lo: u32,
    width: u32,
  },
  NetConstWide { dst_slot: u32, dst_lo: u32, width: u32, words: Box<[u64]> },
  Flip(Vec<u32>),
  FlipArena { n_ff32: u32, n_ff64: u32, wide_slots: Vec<u32> },
  If { cond: ArenaExpr, then_body: Vec<ArenaStmt>, else_body: Vec<ArenaStmt> },
  Scc { watch_slots: Vec<u32>, body: Vec<ArenaStmt> },
  RolledLoop {
    trip_count: u32,
    params: Vec<RolledParam>,
    hoist_cond: Option<RolledExpr>,
    then_body: Vec<RolledStmt>,
    else_body: Vec<RolledStmt>,
  },
}

//------------------------------------------------------------------------
// Python Tuple -> Rust IR Parsing
//------------------------------------------------------------------------

fn parse_unop(op_s: &str) -> PyResult<UnOp> {
  match op_s {
    "not" => Ok(UnOp::BitNot),
    "neg" => Ok(UnOp::Neg),
    "bool" => Ok(UnOp::Bool),
    "lnot" => Ok(UnOp::LogNot),
    "red_and" => Ok(UnOp::RedAnd),
    "red_or" => Ok(UnOp::RedOr),
    "red_xor" => Ok(UnOp::RedXor),
    _ => Err(PyValueError::new_err(format!("Bad unop {op_s}"))),
  }
}

fn parse_binop(op_s: &str) -> PyResult<BinOp> {
  match op_s {
    "add" => Ok(BinOp::Add),
    "sub" => Ok(BinOp::Sub),
    "mul" => Ok(BinOp::Mul),
    "div" => Ok(BinOp::Div),
    "mod" => Ok(BinOp::Mod),
    "and" => Ok(BinOp::And),
    "or" => Ok(BinOp::Or),
    "xor" => Ok(BinOp::Xor),
    "shl" => Ok(BinOp::Shl),
    "shr" => Ok(BinOp::Shr),
    "eq" => Ok(BinOp::Eq),
    "ne" => Ok(BinOp::Ne),
    "lt" => Ok(BinOp::Lt),
    "le" => Ok(BinOp::Le),
    "gt" => Ok(BinOp::Gt),
    "ge" => Ok(BinOp::Ge),
    _ => Err(PyValueError::new_err(format!("Bad binop {op_s}"))),
  }
}

fn parse_rolled_param(obj: &Bound<'_, PyAny>) -> PyResult<RolledParam> {
  let tup = obj.cast::<PyTuple>()?;
  let tag: String = tup.get_item(0)?.extract()?;
  match tag.as_str() {
    "bcast" => Ok(RolledParam::Broadcast {
      region: ArenaRegion::from_u8(tup.get_item(1)?.extract()?)?,
      idx: tup.get_item(2)?.extract()?,
    }),
    "aff1" => Ok(RolledParam::Affine1 {
      region: ArenaRegion::from_u8(tup.get_item(1)?.extract()?)?,
      base: tup.get_item(2)?.extract()?,
    }),
    "gath" => Ok(RolledParam::Gather {
      region: ArenaRegion::from_u8(tup.get_item(1)?.extract()?)?,
      table_id: tup.get_item(2)?.extract()?,
    }),
    "cbcast" => Ok(RolledParam::ConstBroadcast(tup.get_item(1)?.extract()?)),
    "ctbl" => Ok(RolledParam::ConstTable(tup.get_item(1)?.extract()?)),
    _ => Err(PyValueError::new_err(format!("Bad rolled param: {tag}"))),
  }
}

fn parse_rolled_expr(obj: &Bound<'_, PyAny>) -> PyResult<RolledExpr> {
  let tup = obj.cast::<PyTuple>()?;
  let tag: String = tup.get_item(0)?.extract()?;
  match tag.as_str() {
    "rc" => Ok(RolledExpr::Const(tup.get_item(1)?.extract()?)),
    "rv" => Ok(RolledExpr::Var(tup.get_item(1)?.extract()?)),
    "rp" => Ok(RolledExpr::Param(tup.get_item(1)?.extract()?)),
    "rsl" => Ok(RolledExpr::Slice {
      expr: Box::new(parse_rolled_expr(&tup.get_item(1)?)?),
      lo: tup.get_item(2)?.extract()?,
      width: tup.get_item(3)?.extract()?,
    }),
    "ru" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      Ok(RolledExpr::Unary {
        op: parse_unop(&op_s)?,
        expr: Box::new(parse_rolled_expr(&tup.get_item(2)?)?),
        nbits: tup.get_item(3)?.extract()?,
      })
    }
    "rb" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      Ok(RolledExpr::Binary {
        op: parse_binop(&op_s)?,
        lhs: Box::new(parse_rolled_expr(&tup.get_item(2)?)?),
        rhs: Box::new(parse_rolled_expr(&tup.get_item(3)?)?),
        nbits: tup.get_item(4)?.extract()?,
      })
    }
    "rsel" => Ok(RolledExpr::Select {
      cond: Box::new(parse_rolled_expr(&tup.get_item(1)?)?),
      then_e: Box::new(parse_rolled_expr(&tup.get_item(2)?)?),
      else_e: Box::new(parse_rolled_expr(&tup.get_item(3)?)?),
    }),
    _ => Err(PyValueError::new_err(format!("Bad rolled expr: {tag}"))),
  }
}

fn parse_rolled_stmts(obj: &Bound<'_, PyAny>) -> PyResult<Vec<RolledStmt>> {
  let list = obj.cast::<PyList>()?;
  let mut out = Vec::with_capacity(list.len());
  for item in list.iter() {
    let tup = item.cast::<PyTuple>()?;
    let tag: String = tup.get_item(0)?.extract()?;
    let st = match tag.as_str() {
      "rvs" => RolledStmt::VarSet {
        var_id: tup.get_item(1)?.extract()?,
        expr: parse_rolled_expr(&tup.get_item(2)?)?,
      },
      "rps" => RolledStmt::ParamStore {
        param_idx: tup.get_item(1)?.extract()?,
        non_blocking: tup.get_item(2)?.extract()?,
        nbits: tup.get_item(3)?.extract()?,
        expr: parse_rolled_expr(&tup.get_item(4)?)?,
      },
      "rif" => RolledStmt::If {
        cond: parse_rolled_expr(&tup.get_item(1)?)?,
        then_body: parse_rolled_stmts(&tup.get_item(2)?)?,
        else_body: parse_rolled_stmts(&tup.get_item(3)?)?,
      },
      _ => {
        return Err(PyValueError::new_err(format!("Bad rolled stmt: {tag}")))
      }
    };
    out.push(st);
  }
  Ok(out)
}

fn parse_expr(obj: &Bound<'_, PyAny>) -> PyResult<ArenaExpr> {
  let tup = obj.cast::<PyTuple>()?;
  let tag: String = tup.get_item(0)?.extract()?;
  match tag.as_str() {
    "c" => Ok(ArenaExpr::Const(tup.get_item(1)?.extract()?)),
    "v" => Ok(ArenaExpr::Var(tup.get_item(1)?.extract()?)),
    "s" => Ok(ArenaExpr::Sig(tup.get_item(1)?.extract()?)),
    "a" => {
      let len: u32 = tup.get_item(2)?.extract()?;
      if len == 0 {
        return Err(PyValueError::new_err("Array length must be > 0"));
      }
      Ok(ArenaExpr::Arr {
        table_id: tup.get_item(1)?.extract()?,
        len,
        idx: Box::new(parse_expr(&tup.get_item(3)?)?),
      })
    }
    "rom" => {
      let len: u32 = tup.get_item(2)?.extract()?;
      if len == 0 {
        return Err(PyValueError::new_err("ROM length must be > 0"));
      }
      Ok(ArenaExpr::RomLoad {
        table_id: tup.get_item(1)?.extract()?,
        len,
        idx: Box::new(parse_expr(&tup.get_item(3)?)?),
      })
    }
    "c32r" => {
      let len: u32 = tup.get_item(2)?.extract()?;
      if len == 0 {
        return Err(PyValueError::new_err("C32 array length must be > 0"));
      }
      Ok(ArenaExpr::C32ArrLoad {
        base: tup.get_item(1)?.extract()?,
        len,
        idx: Box::new(parse_expr(&tup.get_item(3)?)?),
      })
    }
    "slc" => Ok(ArenaExpr::SliceConst {
      slot: tup.get_item(1)?.extract()?,
      lo: tup.get_item(2)?.extract()?,
      width: tup.get_item(3)?.extract()?,
    }),
    "sld" => Ok(ArenaExpr::SliceDyn {
      slot: tup.get_item(1)?.extract()?,
      idx: Box::new(parse_expr(&tup.get_item(2)?)?),
      width: tup.get_item(3)?.extract()?,
    }),
    "un" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      Ok(ArenaExpr::Unary {
        op: parse_unop(&op_s)?,
        expr: Box::new(parse_expr(&tup.get_item(2)?)?),
        nbits: tup.get_item(3)?.extract()?,
      })
    }
    "bin" => {
      let op_s: String = tup.get_item(1)?.extract()?;
      Ok(ArenaExpr::Binary {
        op: parse_binop(&op_s)?,
        lhs: Box::new(parse_expr(&tup.get_item(2)?)?),
        rhs: Box::new(parse_expr(&tup.get_item(3)?)?),
        nbits: tup.get_item(4)?.extract()?,
      })
    }
    "sext" => Ok(ArenaExpr::Sext {
      expr: Box::new(parse_expr(&tup.get_item(1)?)?),
      from_nbits: tup.get_item(2)?.extract()?,
      to_nbits: tup.get_item(3)?.extract()?,
    }),
    "ite" => Ok(ArenaExpr::Ite {
      cond: Box::new(parse_expr(&tup.get_item(1)?)?),
      then_e: Box::new(parse_expr(&tup.get_item(2)?)?),
      else_e: Box::new(parse_expr(&tup.get_item(3)?)?),
    }),
    "sel" => Ok(ArenaExpr::Select {
      cond: Box::new(parse_expr(&tup.get_item(1)?)?),
      then_e: Box::new(parse_expr(&tup.get_item(2)?)?),
      else_e: Box::new(parse_expr(&tup.get_item(3)?)?),
    }),
    _ => Err(PyValueError::new_err(format!("Unknown arena expr: {tag}"))),
  }
}

fn parse_stmts(obj: &Bound<'_, PyAny>) -> PyResult<Vec<ArenaStmt>> {
  let list = obj.cast::<PyList>()?;
  let mut out = Vec::with_capacity(list.len());
  for item in list.iter() {
    let tup = item.cast::<PyTuple>()?;
    let tag: String = tup.get_item(0)?.extract()?;
    let st = match tag.as_str() {
      "vs" => ArenaStmt::VarSet {
        var_id: tup.get_item(1)?.extract()?,
        expr: parse_expr(&tup.get_item(2)?)?,
      },
      "ss" => ArenaStmt::SigSet {
        slot: tup.get_item(1)?.extract()?,
        non_blocking: tup.get_item(2)?.extract()?,
        nbits: tup.get_item(3)?.extract()?,
        expr: parse_expr(&tup.get_item(4)?)?,
      },
      "as" => {
        let len: u32 = tup.get_item(2)?.extract()?;
        if len == 0 {
          return Err(PyValueError::new_err("Array length must be > 0"));
        }
        ArenaStmt::ArrSet {
          table_id: tup.get_item(1)?.extract()?,
          len,
          idx: parse_expr(&tup.get_item(3)?)?,
          non_blocking: tup.get_item(4)?.extract()?,
          nbits: tup.get_item(5)?.extract()?,
          expr: parse_expr(&tup.get_item(6)?)?,
        }
      }
      "c32w" => {
        let len: u32 = tup.get_item(2)?.extract()?;
        if len == 0 {
          return Err(PyValueError::new_err("C32 array length must be > 0"));
        }
        ArenaStmt::C32ArrSet {
          base: tup.get_item(1)?.extract()?,
          len,
          nbits: tup.get_item(3)?.extract()?,
          idx: parse_expr(&tup.get_item(4)?)?,
          expr: parse_expr(&tup.get_item(5)?)?,
        }
      }
      "slc" => ArenaStmt::SliceSetConst {
        slot: tup.get_item(1)?.extract()?,
        lo: tup.get_item(2)?.extract()?,
        width: tup.get_item(3)?.extract()?,
        expr: parse_expr(&tup.get_item(4)?)?,
      },
      "sld" => ArenaStmt::SliceSetDyn {
        slot: tup.get_item(1)?.extract()?,
        idx: parse_expr(&tup.get_item(2)?)?,
        width: tup.get_item(3)?.extract()?,
        expr: parse_expr(&tup.get_item(4)?)?,
      },
      "wc" => ArenaStmt::WideCopy {
        dst_slot: tup.get_item(1)?.extract()?,
        src_slot: tup.get_item(2)?.extract()?,
        non_blocking: tup.get_item(3)?.extract()?,
      },
      "wcar" => ArenaStmt::WideCopyArrRead {
        dst_slot: tup.get_item(1)?.extract()?,
        table_id: tup.get_item(2)?.extract()?,
        len: tup.get_item(3)?.extract()?,
        idx: parse_expr(&tup.get_item(4)?)?,
        non_blocking: tup.get_item(5)?.extract()?,
      },
      "wcaw" => ArenaStmt::WideCopyArrWrite {
        table_id: tup.get_item(1)?.extract()?,
        len: tup.get_item(2)?.extract()?,
        idx: parse_expr(&tup.get_item(3)?)?,
        src_slot: tup.get_item(4)?.extract()?,
        non_blocking: tup.get_item(5)?.extract()?,
      },
      "wz" => ArenaStmt::WideZero {
        dst_slot: tup.get_item(1)?.extract()?,
        non_blocking: tup.get_item(2)?.extract()?,
      },
      "wza" => ArenaStmt::WideZeroArr {
        table_id: tup.get_item(1)?.extract()?,
        len: tup.get_item(2)?.extract()?,
        idx: parse_expr(&tup.get_item(3)?)?,
        non_blocking: tup.get_item(4)?.extract()?,
      },
      "ncs" => ArenaStmt::NetCopySlice {
        dst_slot: tup.get_item(1)?.extract()?,
        dst_lo: tup.get_item(2)?.extract()?,
        src_slot: tup.get_item(3)?.extract()?,
        src_lo: tup.get_item(4)?.extract()?,
        width: tup.get_item(5)?.extract()?,
      },
      "ncw" => {
        let words: Vec<u64> = tup.get_item(4)?.extract()?;
        ArenaStmt::NetConstWide {
          dst_slot: tup.get_item(1)?.extract()?,
          dst_lo: tup.get_item(2)?.extract()?,
          width: tup.get_item(3)?.extract()?,
          words: words.into_boxed_slice(),
        }
      }
      "flip" => ArenaStmt::Flip(tup.get_item(1)?.extract()?),
      "flip_arena" => ArenaStmt::FlipArena {
        n_ff32: tup.get_item(1)?.extract()?,
        n_ff64: tup.get_item(2)?.extract()?,
        wide_slots: tup.get_item(3)?.extract()?,
      },
      "if" => ArenaStmt::If {
        cond: parse_expr(&tup.get_item(1)?)?,
        then_body: parse_stmts(&tup.get_item(2)?)?,
        else_body: parse_stmts(&tup.get_item(3)?)?,
      },
      "scc" => ArenaStmt::Scc {
        watch_slots: tup.get_item(1)?.extract()?,
        body: parse_stmts(&tup.get_item(2)?)?,
      },
      "rolled" => {
        let trip_count: u32 = tup.get_item(1)?.extract()?;
        let p_list = tup.get_item(2)?;
        let p_py = p_list.cast::<PyList>()?;
        let mut params = Vec::with_capacity(p_py.len());
        for p in p_py.iter() {
          params.push(parse_rolled_param(&p)?);
        }
        let hc_obj = tup.get_item(3)?;
        let hoist_cond = if hc_obj.is_none() {
          None
        } else {
          Some(parse_rolled_expr(&hc_obj)?)
        };
        let then_body = parse_rolled_stmts(&tup.get_item(4)?)?;
        let else_body = parse_rolled_stmts(&tup.get_item(5)?)?;
        ArenaStmt::RolledLoop {
          trip_count,
          params,
          hoist_cond,
          then_body,
          else_body,
        }
      }
      _ => return Err(PyValueError::new_err(format!("Unknown arena stmt: {tag}"))),
    };
    out.push(st);
  }
  Ok(out)
}

//------------------------------------------------------------------------
// SIMD Eligibility Analysis for RolledLoop Bodies
//------------------------------------------------------------------------

fn expr_simd_ok(expr: &RolledExpr, params: &[RolledParam]) -> bool {
  match expr {
    RolledExpr::Const(_) | RolledExpr::Var(_) => true,
    RolledExpr::Param(p) => match params[*p] {
      RolledParam::Broadcast { region, .. }
      | RolledParam::Affine1 { region, .. }
      | RolledParam::Gather { region, .. } => {
        matches!(region, ArenaRegion::Ff32 | ArenaRegion::Comb32)
      }
      RolledParam::ConstBroadcast(_) | RolledParam::ConstTable(_) => true,
    },
    RolledExpr::Slice { expr, .. } => expr_simd_ok(expr, params),
    RolledExpr::Unary { op, expr, .. } => {
      matches!(
        op,
        UnOp::BitNot | UnOp::Neg | UnOp::Bool | UnOp::LogNot | UnOp::RedAnd | UnOp::RedOr
      ) && expr_simd_ok(expr, params)
    }
    RolledExpr::Binary { op, lhs, rhs, .. } => match op {
      BinOp::Add
      | BinOp::Sub
      | BinOp::Mul
      | BinOp::And
      | BinOp::Or
      | BinOp::Xor
      | BinOp::Eq
      | BinOp::Ne
      | BinOp::Lt
      | BinOp::Le
      | BinOp::Gt
      | BinOp::Ge => expr_simd_ok(lhs, params) && expr_simd_ok(rhs, params),
      BinOp::Shl | BinOp::Shr => {
        // Vector shift by immediate constant (`ishl`/`ushr` with scalar shift).
        matches!(**rhs, RolledExpr::Const(_)) && expr_simd_ok(lhs, params)
      }
      BinOp::Div | BinOp::Mod => false,
    },
    RolledExpr::Select { cond, then_e, else_e } => {
      expr_simd_ok(cond, params)
        && expr_simd_ok(then_e, params)
        && expr_simd_ok(else_e, params)
    }
  }
}

fn stmts_simd_ok(stmts: &[RolledStmt], params: &[RolledParam]) -> bool {
  for st in stmts {
    match st {
      RolledStmt::VarSet { expr, .. } => {
        if !expr_simd_ok(expr, params) {
          return false;
        }
      }
      RolledStmt::ParamStore { param_idx, expr, .. } => {
        let dst_ok = matches!(
          params[*param_idx],
          RolledParam::Affine1 {
            region: ArenaRegion::Ff32 | ArenaRegion::Comb32,
            ..
          }
        );
        if !dst_ok || !expr_simd_ok(expr, params) {
          return false;
        }
      }
      RolledStmt::If { .. } => return false,
    }
  }
  true
}

//------------------------------------------------------------------------
// Helper Function Registry
//------------------------------------------------------------------------

struct ArenaHelpers {
  flip_bulk: FuncId,
  sync_pingpong: FuncId,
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

fn register_arena_helpers(builder: &mut JITBuilder) {
  builder.symbol("jit_arena_flip_bulk", jit_arena_flip_bulk as *const u8);
  builder.symbol(
    "jit_arena_sync_pingpong",
    jit_arena_sync_pingpong as *const u8,
  );
  builder.symbol("arena_wide_copy_val", arena_wide_copy_val as *const u8);
  builder.symbol(
    "arena_wide_copy_to_next",
    arena_wide_copy_to_next as *const u8,
  );
  builder.symbol("arena_wide_zero_val", arena_wide_zero_val as *const u8);
  builder.symbol("arena_wide_zero_next", arena_wide_zero_next as *const u8);
  builder.symbol("arena_wide_flip", arena_wide_flip as *const u8);
  builder.symbol("arena_get_slice_u64", arena_get_slice_u64 as *const u8);
  builder.symbol("arena_set_slice_u64", arena_set_slice_u64 as *const u8);
  builder.symbol("arena_copy_slice", arena_copy_slice as *const u8);
  builder.symbol(
    "arena_write_const_wide",
    arena_write_const_wide as *const u8,
  );
  builder.symbol("arena_scc_snap_wide", arena_scc_snap_wide as *const u8);
  builder.symbol("arena_scc_eq_wide", arena_scc_eq_wide as *const u8);
}

fn declare_arena_helpers(
  module: &mut JITModule,
) -> Result<ArenaHelpers, String> {
  let ptr_t = module.target_config().pointer_type();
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

  Ok(ArenaHelpers {
    flip_bulk: decl(
      "jit_arena_flip_bulk",
      &[ptr_t, ptr_t, types::I32, ptr_t, ptr_t, types::I32],
      None,
    )?,
    sync_pingpong: decl(
      "jit_arena_sync_pingpong",
      &[
        ptr_t,
        ptr_t,
        ptr_t,
        types::I32,
        ptr_t,
        ptr_t,
        ptr_t,
        types::I32,
      ],
      None,
    )?,
    wide_copy_val: decl(
      "arena_wide_copy_val",
      &[ptr_t, ptr_t, types::I32, types::I32],
      None,
    )?,
    wide_copy_to_next: decl(
      "arena_wide_copy_to_next",
      &[ptr_t, ptr_t, types::I32, types::I32],
      None,
    )?,
    wide_zero_val: decl(
      "arena_wide_zero_val",
      &[ptr_t, ptr_t, types::I32],
      None,
    )?,
    wide_zero_next: decl(
      "arena_wide_zero_next",
      &[ptr_t, ptr_t, types::I32],
      None,
    )?,
    wide_flip: decl("arena_wide_flip", &[ptr_t, ptr_t, types::I32], None)?,
    get_slice_u64: decl(
      "arena_get_slice_u64",
      &[ptr_t, ptr_t, types::I32, types::I32, types::I32],
      Some(types::I64),
    )?,
    set_slice_u64: decl(
      "arena_set_slice_u64",
      &[ptr_t, ptr_t, types::I32, types::I32, types::I32, types::I64],
      None,
    )?,
    copy_slice: decl(
      "arena_copy_slice",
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
      "arena_write_const_wide",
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
      "arena_scc_snap_wide",
      &[ptr_t, ptr_t, types::I32, ptr_t],
      None,
    )?,
    scc_eq_wide: decl(
      "arena_scc_eq_wide",
      &[ptr_t, ptr_t, types::I32, ptr_t],
      Some(types::I32),
    )?,
  })
}

//------------------------------------------------------------------------
// Arena Function Emitter (Scalar + Native 128-bit SIMD Rolled Loops)
//------------------------------------------------------------------------

struct ArenaFnEmitter<'a, 'b> {
  fb: FunctionBuilder<'a>,
  module: &'b mut JITModule,
  helpers: &'b ArenaHelpers,
  ptr_t: Type,
  f32_i: Value,
  f32_o: Value,
  c32: Value,
  f64_i: Value,
  f64_o: Value,
  c64: Value,
  ptrs_arg: Value,
  meta_arg: Value,
  sig_meta: &'b [SignalMeta],
  sig_arena: &'b [ArenaSlot],
  table_ptrs: &'b [*const u32],
  table_is_u32: &'b [bool],
  u64_consts: &'b mut Vec<Box<[u64]>>,
  vars: HashMap<u32, Variable>,
  promoted_comb_vars: HashMap<u32, Variable>,
  val_cache: HashMap<u32, Value>,
  next_cache: HashMap<u32, Value>,
  func_refs: HashMap<FuncId, cranelift::codegen::ir::FuncRef>,
  err_block: Option<Block>,
}

impl<'a, 'b> ArenaFnEmitter<'a, 'b> {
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

  fn region_base_ptr(&self, region: ArenaRegion, non_blocking: bool) -> Value {
    match region {
      ArenaRegion::Ff32 => if non_blocking { self.f32_o } else { self.f32_i },
      ArenaRegion::Comb32 => self.c32,
      ArenaRegion::Ff64 => if non_blocking { self.f64_o } else { self.f64_i },
      ArenaRegion::Comb64 => self.c64,
      ArenaRegion::Wide => self.ptrs_arg,
    }
  }

  fn read_narrow_val(&mut self, slot: u32) -> Value {
    if let Some(&var) = self.promoted_comb_vars.get(&slot) {
      return self.fb.use_var(var);
    }
    if let Some(&v) = self.val_cache.get(&slot) {
      return v;
    }
    let a = self.sig_arena[slot as usize];
    let v = match a.region {
      ArenaRegion::Ff32 => {
        let v32 = self.fb.ins().load(
          types::I32,
          MachMemFlags::trusted(),
          self.f32_i,
          (a.idx * 4) as i32,
        );
        self.fb.ins().uextend(types::I64, v32)
      }
      ArenaRegion::Comb32 => {
        let v32 = self.fb.ins().load(
          types::I32,
          MachMemFlags::trusted(),
          self.c32,
          (a.idx * 4) as i32,
        );
        self.fb.ins().uextend(types::I64, v32)
      }
      ArenaRegion::Ff64 => self.fb.ins().load(
        types::I64,
        MachMemFlags::trusted(),
        self.f64_i,
        (a.idx * 8) as i32,
      ),
      ArenaRegion::Comb64 => self.fb.ins().load(
        types::I64,
        MachMemFlags::trusted(),
        self.c64,
        (a.idx * 8) as i32,
      ),
      ArenaRegion::Wide => {
        let ro = MachMemFlags::trusted().with_readonly(true);
        let p = self.fb.ins().load(
          self.ptr_t,
          ro,
          self.ptrs_arg,
          (slot * 16) as i32,
        );
        self.fb.ins().load(types::I64, MachMemFlags::trusted(), p, 0)
      }
    };
    self.val_cache.insert(slot, v);
    v
  }

  fn read_narrow_next(&mut self, slot: u32) -> Value {
    if let Some(&v) = self.next_cache.get(&slot) {
      return v;
    }
    let a = self.sig_arena[slot as usize];
    let v = match a.region {
      ArenaRegion::Ff32 => {
        let v32 = self.fb.ins().load(
          types::I32,
          MachMemFlags::trusted(),
          self.f32_o,
          (a.idx * 4) as i32,
        );
        self.fb.ins().uextend(types::I64, v32)
      }
      ArenaRegion::Ff64 => self.fb.ins().load(
        types::I64,
        MachMemFlags::trusted(),
        self.f64_o,
        (a.idx * 8) as i32,
      ),
      _ => self.read_narrow_val(slot),
    };
    self.next_cache.insert(slot, v);
    v
  }

  fn write_narrow(&mut self, slot: u32, non_blocking: bool, val: Value) {
    if !non_blocking {
      if let Some(&var) = self.promoted_comb_vars.get(&slot) {
        self.fb.def_var(var, val);
        return;
      }
    }
    let a = self.sig_arena[slot as usize];
    match a.region {
      ArenaRegion::Ff32 => {
        let v32 = self.fb.ins().ireduce(types::I32, val);
        let base = if non_blocking { self.f32_o } else { self.f32_i };
        self.fb.ins().store(
          MachMemFlags::trusted(),
          v32,
          base,
          (a.idx * 4) as i32,
        );
      }
      ArenaRegion::Comb32 => {
        let v32 = self.fb.ins().ireduce(types::I32, val);
        self.fb.ins().store(
          MachMemFlags::trusted(),
          v32,
          self.c32,
          (a.idx * 4) as i32,
        );
      }
      ArenaRegion::Ff64 => {
        let base = if non_blocking { self.f64_o } else { self.f64_i };
        self.fb.ins().store(
          MachMemFlags::trusted(),
          val,
          base,
          (a.idx * 8) as i32,
        );
      }
      ArenaRegion::Comb64 => {
        self.fb.ins().store(
          MachMemFlags::trusted(),
          val,
          self.c64,
          (a.idx * 8) as i32,
        );
      }
      ArenaRegion::Wide => {
        let ro = MachMemFlags::trusted().with_readonly(true);
        let off = (slot as i32) * 16 + if non_blocking { 8 } else { 0 };
        let p = self.fb.ins().load(self.ptr_t, ro, self.ptrs_arg, off);
        self.fb.ins().store(MachMemFlags::trusted(), val, p, 0);
      }
    }
    if non_blocking {
      self.next_cache.insert(slot, val);
    } else {
      self.val_cache.insert(slot, val);
    }
  }

  fn apply_mask64(&mut self, val: Value, nbits: u32) -> Value {
    if nbits >= 64 {
      val
    } else {
      let m = self.fb.ins().iconst(types::I64, mask64(nbits) as i64);
      self.fb.ins().band(val, m)
    }
  }

  fn apply_mask32(&mut self, val: Value, nbits: u32) -> Value {
    if nbits >= 32 {
      val
    } else {
      let m = self.fb.ins().iconst(types::I32, mask32(nbits) as i64);
      self.fb.ins().band(val, m)
    }
  }

  fn apply_mask_v32(&mut self, val: Value, nbits: u32) -> Value {
    if nbits >= 32 {
      val
    } else {
      let m_s = self.fb.ins().iconst(types::I32, mask32(nbits) as i64);
      let m_v = self.fb.ins().splat(types::I32X4, m_s);
      self.fb.ins().band(val, m_v)
    }
  }

  fn load_sig_ptr_dyn(&mut self, slot_i32: Value, non_blocking: bool) -> Value {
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

  //----------------------------------------------------------------------
  // Scalar Arena Expressions & Statements
  //----------------------------------------------------------------------

  fn emit_expr(&mut self, expr: &ArenaExpr) -> Value {
    match expr {
      ArenaExpr::Const(v) => self.fb.ins().iconst(types::I64, *v as i64),
      ArenaExpr::Var(id) => {
        let var = self.get_var(*id);
        self.fb.use_var(var)
      }
      ArenaExpr::Sig(slot) => self.read_narrow_val(*slot),
      ArenaExpr::Arr { table_id, len, idx } => {
        let idx_v = self.emit_expr(idx);
        let slot_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let val_p = self.load_sig_ptr_dyn(slot_i32, false);
        if self.table_is_u32[*table_id] {
          let v32 = self.fb.ins().load(
            types::I32,
            MachMemFlags::trusted(),
            val_p,
            0,
          );
          self.fb.ins().uextend(types::I64, v32)
        } else {
          self.fb.ins().load(types::I64, MachMemFlags::trusted(), val_p, 0)
        }
      }
      ArenaExpr::RomLoad { table_id, len, idx } => {
        let idx_v = self.emit_expr(idx);
        let v32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        self.fb.ins().uextend(types::I64, v32)
      }
      ArenaExpr::C32ArrLoad { base, len, idx } => {
        let idx_v = self.emit_expr(idx);
        let safe_idx = if len.is_power_of_two() {
          self.fb.ins().band_imm_u(idx_v, (*len - 1) as i64)
        } else {
          let lim = self.fb.ins().iconst(types::I64, *len as i64);
          let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, idx_v, lim);
          let z = self.fb.ins().iconst(types::I64, 0);
          self.fb.ins().select(ok, idx_v, z)
        };
        let off = self.fb.ins().ishl_imm_u(safe_idx, 2);
        let addr = self.fb.ins().iadd(self.c32, off);
        let v32 = self.fb.ins().load(
          types::I32,
          MachMemFlags::trusted(),
          addr,
          (*base as i32) * 4,
        );
        self.fb.ins().uextend(types::I64, v32)
      }
      ArenaExpr::SliceConst { slot, lo, width } => {
        if self.sig_meta[*slot as usize].nwords == 1 {
          let v = self.read_narrow_val(*slot);
          let shifted = if *lo == 0 {
            v
          } else {
            self.fb.ins().ushr_imm_u(v, *lo as i64)
          };
          self.apply_mask64(shifted, *width)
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
      ArenaExpr::SliceDyn { slot, idx, width } => {
        let idx_v = self.emit_expr(idx);
        if self.sig_meta[*slot as usize].nwords == 1 {
          let v = self.read_narrow_val(*slot);
          let c64 = self.fb.ins().iconst(types::I64, 64);
          let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, idx_v, c64);
          let sh = self.fb.ins().ushr(v, idx_v);
          let zero = self.fb.ins().iconst(types::I64, 0);
          let sel = self.fb.ins().select(ok, sh, zero);
          self.apply_mask64(sel, *width)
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
      ArenaExpr::Unary { op, expr, nbits } => {
        let v = self.emit_expr(expr);
        match op {
          UnOp::BitNot => {
            let inv = self.fb.ins().bnot(v);
            self.apply_mask64(inv, *nbits)
          }
          UnOp::Neg => {
            let neg = self.fb.ins().ineg(v);
            self.apply_mask64(neg, *nbits)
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
            let m = self.fb.ins().iconst(types::I64, mask64(*nbits) as i64);
            let masked = self.fb.ins().band(v, m);
            let cmp = self.fb.ins().icmp(IntCC::Equal, masked, m);
            self.fb.ins().uextend(types::I64, cmp)
          }
          UnOp::RedXor => {
            let masked = self.apply_mask64(v, *nbits);
            let pop = self.fb.ins().popcnt(masked);
            self.fb.ins().band_imm_u(pop, 1)
          }
        }
      }
      ArenaExpr::Binary { op, lhs, rhs, nbits } => {
        let a = self.emit_expr(lhs);
        let b = self.emit_expr(rhs);
        match op {
          BinOp::Add => {
            let r = self.fb.ins().iadd(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Sub => {
            let r = self.fb.ins().isub(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Mul => {
            let r = self.fb.ins().imul(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Div => {
            let one = self.fb.ins().iconst(types::I64, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().udiv(a, safe_b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Mod => {
            let one = self.fb.ins().iconst(types::I64, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().urem(a, safe_b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::And => {
            let r = self.fb.ins().band(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Or => {
            let r = self.fb.ins().bor(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Xor => {
            let r = self.fb.ins().bxor(a, b);
            self.apply_mask64(r, *nbits)
          }
          BinOp::Shl => {
            let lim =
              self.fb.ins().iconst(types::I64, (*nbits).min(64) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ishl(a, b);
            let zero = self.fb.ins().iconst(types::I64, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask64(sel, *nbits)
          }
          BinOp::Shr => {
            let lim =
              self.fb.ins().iconst(types::I64, (*nbits).min(64) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ushr(a, b);
            let zero = self.fb.ins().iconst(types::I64, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask64(sel, *nbits)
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
      ArenaExpr::Sext { expr, from_nbits, to_nbits } => {
        let v = self.emit_expr(expr);
        let shifted_v = if *from_nbits < 64 {
          let sh = (64 - *from_nbits) as i64;
          let l = self.fb.ins().ishl_imm_u(v, sh);
          self.fb.ins().sshr_imm_u(l, sh)
        } else {
          v
        };
        self.apply_mask64(shifted_v, *to_nbits)
      }
      ArenaExpr::Select { cond, then_e, else_e } => {
        let c = self.emit_expr(cond);
        let tv = self.emit_expr(then_e);
        let ev = self.emit_expr(else_e);
        let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
        self.fb.ins().select(nz, tv, ev)
      }
      ArenaExpr::Ite { cond, then_e, else_e } => {
        let c = self.emit_expr(cond);
        let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
        let then_blk = self.fb.create_block();
        let else_blk = self.fb.create_block();
        let merge_blk = self.fb.create_block();
        self.fb.append_block_param(merge_blk, types::I64);

        let saved_val = self.val_cache.clone();
        let saved_next = self.next_cache.clone();
        self.fb.ins().brif(nz, then_blk, &[], else_blk, &[]);

        self.fb.switch_to_block(then_blk);
        self.fb.seal_block(then_blk);
        let tv = self.emit_expr(then_e);
        self.fb.ins().jump(merge_blk, &[tv.into()]);

        self.val_cache = saved_val.clone();
        self.next_cache = saved_next.clone();
        self.fb.switch_to_block(else_blk);
        self.fb.seal_block(else_blk);
        let ev = self.emit_expr(else_e);
        self.fb.ins().jump(merge_blk, &[ev.into()]);

        self.val_cache = saved_val;
        self.next_cache = saved_next;
        self.fb.switch_to_block(merge_blk);
        self.fb.seal_block(merge_blk);
        self.fb.block_params(merge_blk)[0]
      }
    }
  }

  fn emit_stmts(&mut self, stmts: &[ArenaStmt]) {
    for st in stmts {
      self.emit_stmt(st);
    }
  }

  fn emit_stmt(&mut self, stmt: &ArenaStmt) {
    match stmt {
      ArenaStmt::VarSet { var_id, expr } => {
        let v = self.emit_expr(expr);
        let var = self.get_var(*var_id);
        self.fb.def_var(var, v);
      }
      ArenaStmt::SigSet { slot, non_blocking, nbits, expr } => {
        let v = self.emit_expr(expr);
        let masked = self.apply_mask64(v, *nbits);
        self.write_narrow(*slot, *non_blocking, masked);
      }
      ArenaStmt::ArrSet {
        table_id,
        len,
        idx,
        non_blocking,
        nbits,
        expr,
      } => {
        let idx_v = self.emit_expr(idx);
        let val_v = self.emit_expr(expr);
        let masked = self.apply_mask64(val_v, *nbits);
        let slot_i32 = self.load_arr_slot_u32(*table_id, *len, idx_v);
        let dst_p = self.load_sig_ptr_dyn(slot_i32, *non_blocking);
        if self.table_is_u32[*table_id] {
          let v32 = self.fb.ins().ireduce(types::I32, masked);
          self.fb.ins().store(MachMemFlags::trusted(), v32, dst_p, 0);
        } else {
          self.fb.ins().store(MachMemFlags::trusted(), masked, dst_p, 0);
        }
        if *non_blocking {
          self.next_cache.clear();
        } else {
          self.val_cache.clear();
        }
      }
      ArenaStmt::C32ArrSet { base, len, nbits, idx, expr } => {
        let idx_v = self.emit_expr(idx);
        let val_v = self.emit_expr(expr);
        let masked = self.apply_mask64(val_v, *nbits);
        let v32 = self.fb.ins().ireduce(types::I32, masked);
        let safe_idx = if len.is_power_of_two() {
          self.fb.ins().band_imm_u(idx_v, (*len - 1) as i64)
        } else {
          let lim = self.fb.ins().iconst(types::I64, *len as i64);
          let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, idx_v, lim);
          let z = self.fb.ins().iconst(types::I64, 0);
          self.fb.ins().select(ok, idx_v, z)
        };
        let off = self.fb.ins().ishl_imm_u(safe_idx, 2);
        let addr = self.fb.ins().iadd(self.c32, off);
        self.fb.ins().store(
          MachMemFlags::trusted(),
          v32,
          addr,
          (*base as i32) * 4,
        );
        let lo = *base;
        let hi = *base + *len;
        self.val_cache.retain(|&sl, _| {
          let a = self.sig_arena[sl as usize];
          !(matches!(a.region, ArenaRegion::Comb32) && a.idx >= lo && a.idx < hi)
        });
      }
      ArenaStmt::SliceSetConst { slot, lo, width, expr } => {
        let v = self.emit_expr(expr);
        if self.sig_meta[*slot as usize].nwords == 1 {
          let nb = self.sig_meta[*slot as usize].nbits;
          if *lo == 0 && *width == nb {
            let masked = self.apply_mask64(v, nb);
            self.write_narrow(*slot, false, masked);
          } else {
            let cur = self.read_narrow_val(*slot);
            let m = mask64(*width);
            let clr = self.fb.ins().iconst(types::I64, !(m << *lo) as i64);
            let keep = self.fb.ins().band(cur, clr);
            let vm = self.apply_mask64(v, *width);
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
      ArenaStmt::SliceSetDyn { slot, idx, width, expr } => {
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
      ArenaStmt::WideCopy { dst_slot, src_slot, non_blocking } => {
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
      ArenaStmt::WideCopyArrRead {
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
      ArenaStmt::WideCopyArrWrite {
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
      ArenaStmt::WideZero { dst_slot, non_blocking } => {
        let fid = if *non_blocking {
          self.helpers.wide_zero_next
        } else {
          self.helpers.wide_zero_val
        };
        let fr = self.helper_ref(fid);
        let d_v = self.fb.ins().iconst(types::I32, *dst_slot as i64);
        self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, d_v]);
      }
      ArenaStmt::WideZeroArr { table_id, len, idx, non_blocking } => {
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
      ArenaStmt::NetCopySlice {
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
            self.apply_mask64(sh, *width)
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
      ArenaStmt::NetConstWide { dst_slot, dst_lo, width, words } => {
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
      ArenaStmt::Flip(slots) => {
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
      ArenaStmt::FlipArena { n_ff32, n_ff64, wide_slots } => {
        if *n_ff32 > 0 || *n_ff64 > 0 {
          let fr = self.helper_ref(self.helpers.flip_bulk);
          let n32 = self.fb.ins().iconst(types::I32, *n_ff32 as i64);
          let n64 = self.fb.ins().iconst(types::I32, *n_ff64 as i64);
          self.fb.ins().call(
            fr,
            &[self.f32_i, self.f32_o, n32, self.f64_i, self.f64_o, n64],
          );
          self.clear_caches();
        }
        for &slot in wide_slots {
          let fr = self.helper_ref(self.helpers.wide_flip);
          let s_v = self.fb.ins().iconst(types::I32, slot as i64);
          self.fb.ins().call(fr, &[self.ptrs_arg, self.meta_arg, s_v]);
        }
      }
      ArenaStmt::If { cond, then_body, else_body } => {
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
      ArenaStmt::Scc { watch_slots, body } => {
        self.emit_scc_loop(watch_slots, body);
      }
      ArenaStmt::RolledLoop {
        trip_count,
        params,
        hoist_cond,
        then_body,
        else_body,
      } => {
        self.clear_caches();
        self.emit_rolled_loop(
          *trip_count,
          params,
          hoist_cond.as_ref(),
          then_body,
          else_body,
        );
        self.clear_caches();
      }
    }
  }

  fn emit_scc_loop(&mut self, watch_slots: &[u32], body: &[ArenaStmt]) {
    let iter_var = self.fb.declare_var(types::I32);
    let zero32 = self.fb.ins().iconst(types::I32, 0);
    self.fb.def_var(iter_var, zero32);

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

    self.emit_stmts(body);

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

  //----------------------------------------------------------------------
  // RolledLoop Emission (Hoisted Reset + 128-bit SIMD + Fast Scalar I32)
  //----------------------------------------------------------------------

  fn emit_rolled_loop(
    &mut self,
    trip_count: u32,
    params: &[RolledParam],
    hoist_cond: Option<&RolledExpr>,
    then_body: &[RolledStmt],
    else_body: &[RolledStmt],
  ) {
    if trip_count == 0 {
      return;
    }

    // Pre-load all broadcast scalar values once before the loop/branch.
    let mut bcast_vals: Vec<Option<Value>> = vec![None; params.len()];
    for (pidx, p) in params.iter().enumerate() {
      match *p {
        RolledParam::Broadcast { region, idx } => {
          let base = self.region_base_ptr(region, false);
          let v32 = match region {
            ArenaRegion::Ff32 | ArenaRegion::Comb32 => self.fb.ins().load(
              types::I32,
              MachMemFlags::trusted(),
              base,
              (idx * 4) as i32,
            ),
            ArenaRegion::Ff64 | ArenaRegion::Comb64 => {
              let v64 = self.fb.ins().load(
                types::I64,
                MachMemFlags::trusted(),
                base,
                (idx * 8) as i32,
              );
              self.fb.ins().ireduce(types::I32, v64)
            }
            ArenaRegion::Wide => self.fb.ins().iconst(types::I32, 0),
          };
          bcast_vals[pidx] = Some(v32);
        }
        RolledParam::ConstBroadcast(c) => {
          bcast_vals[pidx] = Some(self.fb.ins().iconst(types::I32, c as i64));
        }
        _ => {}
      }
    }

    if let Some(hc) = hoist_cond {
      let empty_vars = HashMap::new();
      let dummy_idx = self.fb.ins().iconst(self.ptr_t, 0);
      let cond_v = self.emit_rolled_expr_scalar(
        hc,
        params,
        &bcast_vals,
        &empty_vars,
        dummy_idx,
      );
      let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, cond_v, 0);
      let then_blk = self.fb.create_block();
      let else_blk = self.fb.create_block();
      let merge_blk = self.fb.create_block();
      self.fb.ins().brif(nz, then_blk, &[], else_blk, &[]);

      self.fb.switch_to_block(then_blk);
      self.fb.seal_block(then_blk);
      self.emit_rolled_body_loop(trip_count, params, &bcast_vals, then_body);
      self.fb.ins().jump(merge_blk, &[]);

      self.fb.switch_to_block(else_blk);
      self.fb.seal_block(else_blk);
      if !else_body.is_empty() {
        self.emit_rolled_body_loop(trip_count, params, &bcast_vals, else_body);
      }
      self.fb.ins().jump(merge_blk, &[]);

      self.fb.switch_to_block(merge_blk);
      self.fb.seal_block(merge_blk);
    } else {
      self.emit_rolled_body_loop(trip_count, params, &bcast_vals, then_body);
    }
  }

  fn emit_rolled_body_loop(
    &mut self,
    trip_count: u32,
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    body: &[RolledStmt],
  ) {
    if body.is_empty() {
      return;
    }
    if trip_count == 2 && stmts_simd_ok(body, params) {
      self.emit_rolled_simd2(params, bcast_vals, body);
    } else if trip_count >= 4 && stmts_simd_ok(body, params) {
      self.emit_rolled_simd_loop(trip_count, params, bcast_vals, body);
    } else {
      self.emit_rolled_scalar_loop(0, trip_count, params, bcast_vals, body);
    }
  }

  // Straight-line 2-lane portable SIMD via I32X4 (8-byte I64 load/store, zero
  // over-read/over-write, zero loop branch) for M == 2 replicated cores/lanes!
  fn emit_rolled_simd2(
    &mut self,
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    body: &[RolledStmt],
  ) {
    let mut splats: Vec<Option<Value>> = vec![None; params.len()];
    let mut rd_ptrs: Vec<Option<Value>> = vec![None; params.len()];
    let mut wr_ptrs: Vec<Option<Value>> = vec![None; params.len()];
    let mut nb_ptrs: Vec<Option<Value>> = vec![None; params.len()];
    let mut param_cache: HashMap<usize, Value> = HashMap::new();
    let mem_unaligned = MachMemFlags::new().with_notrap();
    let bc_flags = MachMemFlags::new().with_endianness(cranelift::codegen::ir::Endianness::Little);

    for (pidx, p) in params.iter().enumerate() {
      match *p {
        RolledParam::Broadcast { .. } | RolledParam::ConstBroadcast(_) => {
          if let Some(sv) = bcast_vals[pidx] {
            let sp = self.fb.ins().splat(types::I32X4, sv);
            splats[pidx] = Some(sp);
            param_cache.insert(pidx, sp);
          }
        }
        RolledParam::Affine1 { region, base } => {
          let byte_off = (base as i64) * 4;
          let rbase = self.region_base_ptr(region, false);
          let rp = if byte_off == 0 { rbase } else { self.fb.ins().iadd_imm_s(rbase, byte_off) };
          rd_ptrs[pidx] = Some(rp);
          wr_ptrs[pidx] = Some(rp);
          let nbase = self.region_base_ptr(region, true);
          let np = if byte_off == 0 { nbase } else { self.fb.ins().iadd_imm_s(nbase, byte_off) };
          nb_ptrs[pidx] = Some(np);
          let v64 = self.fb.ins().load(types::F64, mem_unaligned, rp, 0);
          let v2 = self.fb.ins().scalar_to_vector(types::F64X2, v64);
          let v4 = self.fb.ins().bitcast(types::I32X4, bc_flags, v2);
          param_cache.insert(pidx, v4);
        }
        RolledParam::ConstTable(tid) => {
          let tp = self.fb.ins().iconst(self.ptr_t, self.table_ptrs[tid] as i64);
          rd_ptrs[pidx] = Some(tp);
          let v64 = self.fb.ins().load(types::F64, mem_unaligned, tp, 0);
          let v2 = self.fb.ins().scalar_to_vector(types::F64X2, v64);
          let v4 = self.fb.ins().bitcast(types::I32X4, bc_flags, v2);
          param_cache.insert(pidx, v4);
        }
        RolledParam::Gather { region, table_id } => {
          let tp = self.fb.ins().iconst(self.ptr_t, self.table_ptrs[table_id] as i64);
          let rbase = self.region_base_ptr(region, false);
          let i0 = self.fb.ins().load(types::I32, MachMemFlags::trusted(), tp, 0);
          let i1 = self.fb.ins().load(types::I32, MachMemFlags::trusted(), tp, 4);
          let u0 = self.fb.ins().uextend(self.ptr_t, i0);
          let u1 = self.fb.ins().uextend(self.ptr_t, i1);
          let o0 = self.fb.ins().ishl_imm_u(u0, 2);
          let o1 = self.fb.ins().ishl_imm_u(u1, 2);
          let p0 = self.fb.ins().iadd(rbase, o0);
          let p1 = self.fb.ins().iadd(rbase, o1);
          let s0 = self.fb.ins().load(types::I32, MachMemFlags::trusted(), p0, 0);
          let s1 = self.fb.ins().load(types::I32, MachMemFlags::trusted(), p1, 0);
          let v0 = self.fb.ins().splat(types::I32X4, s0);
          let v4 = self.fb.ins().insertlane(v0, s1, 1);
          param_cache.insert(pidx, v4);
        }
      }
    }

    let z_off = self.fb.ins().iconst(self.ptr_t, 0);
    let mut vars: HashMap<u32, Value> = HashMap::new();
    for st in body {
      match st {
        RolledStmt::VarSet { var_id, expr } => {
          let v = self.emit_rolled_expr_simd(
            expr, params, &splats, &rd_ptrs, z_off, 0, &vars, &mut param_cache,
          );
          vars.insert(*var_id, v);
        }
        RolledStmt::ParamStore { param_idx, non_blocking, nbits, expr } => {
          let v = self.emit_rolled_expr_simd(
            expr, params, &splats, &rd_ptrs, z_off, 0, &vars, &mut param_cache,
          );
          let masked = self.apply_mask_v32(v, *nbits);
          let dst_base = if *non_blocking {
            nb_ptrs[*param_idx].unwrap()
          } else {
            wr_ptrs[*param_idx].unwrap()
          };
          let v2 = self.fb.ins().bitcast(types::F64X2, bc_flags, masked);
          let v64 = self.fb.ins().extractlane(v2, 0);
          self.fb.ins().store(mem_unaligned, v64, dst_base, 0);
          if !*non_blocking {
            param_cache.insert(*param_idx, masked);
          }
        }
        RolledStmt::If { .. } => unreachable!(),
      }
    }
  }

  // Emits a 2x-interleaved 128-bit `types::I32X4` NEON/SSE SIMD loop
  // (8 elements/iter) + optional 4-element vector + scalar epilogue.
  fn emit_rolled_simd_loop(
    &mut self,
    trip_count: u32,
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    body: &[RolledStmt],
  ) {
    // Pre-splat broadcast params & pre-compute base pointers once.
    let mut splats: Vec<Option<Value>> = vec![None; params.len()];
    let mut rd_ptrs: Vec<Option<Value>> = vec![None; params.len()];
    let mut wr_ptrs: Vec<Option<Value>> = vec![None; params.len()];
    let mut nb_ptrs: Vec<Option<Value>> = vec![None; params.len()];

    for (pidx, p) in params.iter().enumerate() {
      match *p {
        RolledParam::Broadcast { .. } | RolledParam::ConstBroadcast(_) => {
          if let Some(sv) = bcast_vals[pidx] {
            splats[pidx] = Some(self.fb.ins().splat(types::I32X4, sv));
          }
        }
        RolledParam::Affine1 { region, base } => {
          let byte_off = (base as i64) * 4;
          let rbase = self.region_base_ptr(region, false);
          let rp = if byte_off == 0 {
            rbase
          } else {
            self.fb.ins().iadd_imm_s(rbase, byte_off)
          };
          rd_ptrs[pidx] = Some(rp);
          wr_ptrs[pidx] = Some(rp);
          let nbase = self.region_base_ptr(region, true);
          let np = if byte_off == 0 {
            nbase
          } else {
            self.fb.ins().iadd_imm_s(nbase, byte_off)
          };
          nb_ptrs[pidx] = Some(np);
        }
        RolledParam::ConstTable(tid) => {
          let tp =
            self.fb.ins().iconst(self.ptr_t, self.table_ptrs[tid] as i64);
          rd_ptrs[pidx] = Some(tp);
        }
        RolledParam::Gather { table_id, .. } => {
          let tp =
            self.fb.ins().iconst(self.ptr_t, self.table_ptrs[table_id] as i64);
          rd_ptrs[pidx] = Some(tp);
        }
      }
    }

    let vec16_end = trip_count & !15u32;
    let vec4_end = trip_count & !3u32;

    // 1) Main 4x-interleaved SIMD loop: 16 elements (64B = 1 cache line)
    //    per iteration using constant offsets +0/+16/+32/+48!
    if vec16_end > 0 {
      let byte_var = self.fb.declare_var(self.ptr_t);
      let z = self.fb.ins().iconst(self.ptr_t, 0);
      self.fb.def_var(byte_var, z);

      let hdr = self.fb.create_block();
      let done = self.fb.create_block();
      self.fb.ins().jump(hdr, &[]);

      self.fb.switch_to_block(hdr);
      let boff = self.fb.use_var(byte_var);

      for lane_disp in [0i32, 16, 32, 48] {
        let mut vars_l: HashMap<u32, Value> = HashMap::new();
        let mut param_cache: HashMap<usize, Value> = HashMap::new();
        self.emit_rolled_stmts_simd(
          body,
          params,
          &splats,
          &rd_ptrs,
          &wr_ptrs,
          &nb_ptrs,
          boff,
          lane_disp,
          &mut vars_l,
          &mut param_cache,
        );
      }

      let next_boff = self.fb.ins().iadd_imm_s(boff, 64);
      self.fb.def_var(byte_var, next_boff);
      let limit_bytes = (vec16_end as i64) * 4;
      let cont = self.fb.ins().icmp_imm_s(
        IntCC::UnsignedLessThan,
        next_boff,
        limit_bytes,
      );
      self.fb.ins().brif(cont, hdr, &[], done, &[]);
      self.fb.seal_block(hdr);

      self.fb.switch_to_block(done);
      self.fb.seal_block(done);
    }

    // 2) Remaining 4-element SIMD chunks (0..3 chunks)
    if vec4_end > vec16_end {
      let mut off = vec16_end;
      while off < vec4_end {
        let boff = self.fb.ins().iconst(self.ptr_t, (off as i64) * 4);
        let mut vars: HashMap<u32, Value> = HashMap::new();
        let mut param_cache: HashMap<usize, Value> = HashMap::new();
        self.emit_rolled_stmts_simd(
          body,
          params,
          &splats,
          &rd_ptrs,
          &wr_ptrs,
          &nb_ptrs,
          boff,
          0,
          &mut vars,
          &mut param_cache,
        );
        off += 4;
      }
    }

    // 3) Scalar tail for remaining 0..3 elements
    if vec4_end < trip_count {
      self.emit_rolled_scalar_loop(
        vec4_end,
        trip_count,
        params,
        bcast_vals,
        body,
      );
    }
  }

  #[allow(clippy::too_many_arguments)]
  fn emit_rolled_stmts_simd(
    &mut self,
    stmts: &[RolledStmt],
    params: &[RolledParam],
    splats: &[Option<Value>],
    rd_ptrs: &[Option<Value>],
    wr_ptrs: &[Option<Value>],
    nb_ptrs: &[Option<Value>],
    byte_off: Value,
    disp: i32,
    vars: &mut HashMap<u32, Value>,
    param_cache: &mut HashMap<usize, Value>,
  ) {
    let mem_unaligned = MachMemFlags::new().with_notrap();
    for st in stmts {
      match st {
        RolledStmt::VarSet { var_id, expr } => {
          let v = self.emit_rolled_expr_simd(
            expr, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
          );
          vars.insert(*var_id, v);
        }
        RolledStmt::ParamStore {
          param_idx,
          non_blocking,
          nbits,
          expr,
        } => {
          let v = self.emit_rolled_expr_simd(
            expr, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
          );
          let masked = self.apply_mask_v32(v, *nbits);
          let base = if *non_blocking {
            nb_ptrs[*param_idx].unwrap()
          } else {
            wr_ptrs[*param_idx].unwrap()
          };
          let addr = self.fb.ins().iadd(base, byte_off);
          self.fb.ins().store(mem_unaligned, masked, addr, disp);
          if !*non_blocking {
            param_cache.clear();
          }
        }
        RolledStmt::If { .. } => unreachable!(),
      }
    }
  }

  #[allow(clippy::too_many_arguments)]
  fn emit_rolled_expr_simd(
    &mut self,
    expr: &RolledExpr,
    params: &[RolledParam],
    splats: &[Option<Value>],
    rd_ptrs: &[Option<Value>],
    byte_off: Value,
    disp: i32,
    vars: &HashMap<u32, Value>,
    param_cache: &mut HashMap<usize, Value>,
  ) -> Value {
    let mem_unaligned = MachMemFlags::new().with_notrap();
    match expr {
      RolledExpr::Const(c) => {
        let cs = self.fb.ins().iconst(types::I32, *c as i64);
        self.fb.ins().splat(types::I32X4, cs)
      }
      RolledExpr::Var(id) => *vars.get(id).expect("rolled SIMD var"),
      RolledExpr::Param(pidx) => {
        if let Some(&cached) = param_cache.get(pidx) {
          return cached;
        }
        let val = match params[*pidx] {
          RolledParam::Broadcast { .. } | RolledParam::ConstBroadcast(_) => {
            splats[*pidx].unwrap()
          }
          RolledParam::Affine1 { .. } => {
            let base = rd_ptrs[*pidx].unwrap();
            let addr = self.fb.ins().iadd(base, byte_off);
            self.fb.ins().load(types::I32X4, mem_unaligned, addr, disp)
          }
          RolledParam::ConstTable(_) => {
            let base = rd_ptrs[*pidx].unwrap();
            let addr = self.fb.ins().iadd(base, byte_off);
            self.fb.ins().load(
              types::I32X4,
              mem_unaligned.with_readonly(true),
              addr,
              disp,
            )
          }
          RolledParam::Gather { region, .. } => {
            let ro = MachMemFlags::trusted().with_readonly(true);
            let tbase = rd_ptrs[*pidx].unwrap();
            let taddr = self.fb.ins().iadd(tbase, byte_off);
            let rbase = self.region_base_ptr(region, false);
            let g0 = self.fb.ins().load(types::I32, ro, taddr, disp);
            let g0p = self.fb.ins().uextend(self.ptr_t, g0);
            let b0 = self.fb.ins().ishl_imm_u(g0p, 2);
            let a0 = self.fb.ins().iadd(rbase, b0);
            let e0 =
              self.fb.ins().load(types::I32, MachMemFlags::trusted(), a0, 0);
            let mut vec_v = self.fb.ins().splat(types::I32X4, e0);
            for lane in 1..4u8 {
              let gi = self.fb.ins().load(
                types::I32,
                ro,
                taddr,
                disp + (lane as i32) * 4,
              );
              let gp = self.fb.ins().uextend(self.ptr_t, gi);
              let bi = self.fb.ins().ishl_imm_u(gp, 2);
              let ai = self.fb.ins().iadd(rbase, bi);
              let ei = self
                .fb
                .ins()
                .load(types::I32, MachMemFlags::trusted(), ai, 0);
              vec_v = self.fb.ins().insertlane(vec_v, ei, lane);
            }
            vec_v
          }
        };
        param_cache.insert(*pidx, val);
        val
      }
      RolledExpr::Slice { expr, lo, width } => {
        let v = self.emit_rolled_expr_simd(
          expr, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        let shifted = if *lo == 0 {
          v
        } else if *lo >= 32 {
          let z = self.fb.ins().iconst(types::I32, 0);
          self.fb.ins().splat(types::I32X4, z)
        } else {
          let sh = self.fb.ins().iconst(types::I32, *lo as i64);
          self.fb.ins().ushr(v, sh)
        };
        self.apply_mask_v32(shifted, *width)
      }
      RolledExpr::Unary { op, expr, nbits } => {
        let v = self.emit_rolled_expr_simd(
          expr, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        match op {
          UnOp::BitNot => {
            let inv = self.fb.ins().bnot(v);
            self.apply_mask_v32(inv, *nbits)
          }
          UnOp::Neg => {
            let neg = self.fb.ins().ineg(v);
            self.apply_mask_v32(neg, *nbits)
          }
          UnOp::Bool | UnOp::RedOr => {
            let z = self.fb.ins().iconst(types::I32, 0);
            let zv = self.fb.ins().splat(types::I32X4, z);
            let m = self.fb.ins().icmp(IntCC::NotEqual, v, zv);
            let one = self.fb.ins().iconst(types::I32, 1);
            let onev = self.fb.ins().splat(types::I32X4, one);
            self.fb.ins().band(m, onev)
          }
          UnOp::LogNot => {
            let z = self.fb.ins().iconst(types::I32, 0);
            let zv = self.fb.ins().splat(types::I32X4, z);
            let m = self.fb.ins().icmp(IntCC::Equal, v, zv);
            let one = self.fb.ins().iconst(types::I32, 1);
            let onev = self.fb.ins().splat(types::I32X4, one);
            self.fb.ins().band(m, onev)
          }
          UnOp::RedAnd => {
            let mask_s =
              self.fb.ins().iconst(types::I32, mask32(*nbits) as i64);
            let mask_v = self.fb.ins().splat(types::I32X4, mask_s);
            let masked = self.fb.ins().band(v, mask_v);
            let m = self.fb.ins().icmp(IntCC::Equal, masked, mask_v);
            let one = self.fb.ins().iconst(types::I32, 1);
            let onev = self.fb.ins().splat(types::I32X4, one);
            self.fb.ins().band(m, onev)
          }
          UnOp::RedXor => unreachable!(),
        }
      }
      RolledExpr::Binary { op, lhs, rhs, nbits } => {
        match op {
          BinOp::Shl => {
            let a = self.emit_rolled_expr_simd(
              lhs, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
            );
            let sh_val = match **rhs {
              RolledExpr::Const(c) => c,
              _ => unreachable!(),
            };
            if sh_val >= *nbits {
              let z = self.fb.ins().iconst(types::I32, 0);
              return self.fb.ins().splat(types::I32X4, z);
            }
            let r = if sh_val == 0 {
              a
            } else {
              let sh = self.fb.ins().iconst(types::I32, sh_val as i64);
              self.fb.ins().ishl(a, sh)
            };
            return self.apply_mask_v32(r, *nbits);
          }
          BinOp::Shr => {
            let a = self.emit_rolled_expr_simd(
              lhs, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
            );
            let sh_val = match **rhs {
              RolledExpr::Const(c) => c,
              _ => unreachable!(),
            };
            if sh_val >= *nbits {
              let z = self.fb.ins().iconst(types::I32, 0);
              return self.fb.ins().splat(types::I32X4, z);
            }
            let r = if sh_val == 0 {
              a
            } else {
              let sh = self.fb.ins().iconst(types::I32, sh_val as i64);
              self.fb.ins().ushr(a, sh)
            };
            return self.apply_mask_v32(r, *nbits);
          }
          _ => {}
        }
        let a = self.emit_rolled_expr_simd(
          lhs, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        let b = self.emit_rolled_expr_simd(
          rhs, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        match op {
          BinOp::Add => {
            let r = self.fb.ins().iadd(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::Sub => {
            let r = self.fb.ins().isub(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::Mul => {
            let r = self.fb.ins().imul(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::And => {
            let r = self.fb.ins().band(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::Or => {
            let r = self.fb.ins().bor(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::Xor => {
            let r = self.fb.ins().bxor(a, b);
            self.apply_mask_v32(r, *nbits)
          }
          BinOp::Eq | BinOp::Ne | BinOp::Lt | BinOp::Le | BinOp::Gt | BinOp::Ge => {
            let cc = match op {
              BinOp::Eq => IntCC::Equal,
              BinOp::Ne => IntCC::NotEqual,
              BinOp::Lt => IntCC::UnsignedLessThan,
              BinOp::Le => IntCC::UnsignedLessThanOrEqual,
              BinOp::Gt => IntCC::UnsignedGreaterThan,
              BinOp::Ge => IntCC::UnsignedGreaterThanOrEqual,
              _ => unreachable!(),
            };
            let m = self.fb.ins().icmp(cc, a, b);
            let one = self.fb.ins().iconst(types::I32, 1);
            let onev = self.fb.ins().splat(types::I32X4, one);
            self.fb.ins().band(m, onev)
          }
          _ => unreachable!(),
        }
      }
      RolledExpr::Select { cond, then_e, else_e } => {
        let c = self.emit_rolled_expr_simd(
          cond, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        let tv = self.emit_rolled_expr_simd(
          then_e, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        let ev = self.emit_rolled_expr_simd(
          else_e, params, splats, rd_ptrs, byte_off, disp, vars, param_cache,
        );
        let z = self.fb.ins().iconst(types::I32, 0);
        let zv = self.fb.ins().splat(types::I32X4, z);
        let mask = self.fb.ins().icmp(IntCC::NotEqual, c, zv);
        self.fb.ins().bitselect(mask, tv, ev)
      }
    }
  }

  // Tight native 32-bit `types::I32` scalar rolled loop (used for gather
  // topologies like `butterfly_256` and SIMD scalar tails).
  fn emit_rolled_scalar_loop(
    &mut self,
    start: u32,
    end: u32,
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    body: &[RolledStmt],
  ) {
    if start >= end {
      return;
    }
    let idx_var = self.fb.declare_var(self.ptr_t);
    let init_i = self.fb.ins().iconst(self.ptr_t, start as i64);
    self.fb.def_var(idx_var, init_i);

    let hdr = self.fb.create_block();
    let done = self.fb.create_block();
    self.fb.ins().jump(hdr, &[]);

    self.fb.switch_to_block(hdr);
    let idx = self.fb.use_var(idx_var);
    let mut vars: HashMap<u32, Variable> = HashMap::new();
    self.emit_rolled_stmts_scalar(body, params, bcast_vals, &mut vars, idx);

    let next_i = self.fb.ins().iadd_imm_s(idx, 1);
    self.fb.def_var(idx_var, next_i);
    let cont =
      self.fb.ins().icmp_imm_s(IntCC::UnsignedLessThan, next_i, end as i64);
    self.fb.ins().brif(cont, hdr, &[], done, &[]);
    self.fb.seal_block(hdr);

    self.fb.switch_to_block(done);
    self.fb.seal_block(done);
  }

  fn get_rolled_scalar_var(
    &mut self,
    vars: &mut HashMap<u32, Variable>,
    id: u32,
  ) -> Variable {
    if let Some(&v) = vars.get(&id) {
      return v;
    }
    let v = self.fb.declare_var(types::I32);
    let z = self.fb.ins().iconst(types::I32, 0);
    self.fb.def_var(v, z);
    vars.insert(id, v);
    v
  }

  fn emit_rolled_stmts_scalar(
    &mut self,
    stmts: &[RolledStmt],
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    vars: &mut HashMap<u32, Variable>,
    idx: Value,
  ) {
    let ro = MachMemFlags::trusted().with_readonly(true);
    for st in stmts {
      match st {
        RolledStmt::VarSet { var_id, expr } => {
          let v = self.emit_rolled_expr_scalar(
            expr, params, bcast_vals, vars, idx,
          );
          let var = self.get_rolled_scalar_var(vars, *var_id);
          self.fb.def_var(var, v);
        }
        RolledStmt::ParamStore {
          param_idx,
          non_blocking,
          nbits,
          expr,
        } => {
          let v = self.emit_rolled_expr_scalar(
            expr, params, bcast_vals, vars, idx,
          );
          let masked = self.apply_mask32(v, *nbits);
          match params[*param_idx] {
            RolledParam::Broadcast { region, idx: slot_idx } => {
              let base = self.region_base_ptr(region, *non_blocking);
              match region {
                ArenaRegion::Ff32 | ArenaRegion::Comb32 => {
                  self.fb.ins().store(
                    MachMemFlags::trusted(),
                    masked,
                    base,
                    (slot_idx * 4) as i32,
                  );
                }
                ArenaRegion::Ff64 | ArenaRegion::Comb64 => {
                  let v64 = self.fb.ins().uextend(types::I64, masked);
                  self.fb.ins().store(
                    MachMemFlags::trusted(),
                    v64,
                    base,
                    (slot_idx * 8) as i32,
                  );
                }
                ArenaRegion::Wide => unreachable!(),
              }
            }
            RolledParam::Affine1 { region, base: slot_base } => {
              let rbase = self.region_base_ptr(region, *non_blocking);
              let boff = self.fb.ins().ishl_imm_u(idx, 2);
              let addr = self.fb.ins().iadd(rbase, boff);
              self.fb.ins().store(
                MachMemFlags::trusted(),
                masked,
                addr,
                (slot_base * 4) as i32,
              );
            }
            RolledParam::Gather { region, table_id } => {
              let tbase = self
                .fb
                .ins()
                .iconst(self.ptr_t, self.table_ptrs[table_id] as i64);
              let toff = self.fb.ins().ishl_imm_u(idx, 2);
              let taddr = self.fb.ins().iadd(tbase, toff);
              let g_i32 = self.fb.ins().load(types::I32, ro, taddr, 0);
              let g_ptr = self.fb.ins().uextend(self.ptr_t, g_i32);
              let boff = self.fb.ins().ishl_imm_u(g_ptr, 2);
              let rbase = self.region_base_ptr(region, *non_blocking);
              let addr = self.fb.ins().iadd(rbase, boff);
              self.fb.ins().store(MachMemFlags::trusted(), masked, addr, 0);
            }
            _ => unreachable!(),
          }
        }
        RolledStmt::If { cond, then_body, else_body } => {
          let c = self.emit_rolled_expr_scalar(
            cond, params, bcast_vals, vars, idx,
          );
          let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
          let then_b = self.fb.create_block();
          let else_b = self.fb.create_block();
          let merge_b = self.fb.create_block();
          self.fb.ins().brif(nz, then_b, &[], else_b, &[]);

          self.fb.switch_to_block(then_b);
          self.fb.seal_block(then_b);
          self.emit_rolled_stmts_scalar(
            then_body, params, bcast_vals, vars, idx,
          );
          self.fb.ins().jump(merge_b, &[]);

          self.fb.switch_to_block(else_b);
          self.fb.seal_block(else_b);
          self.emit_rolled_stmts_scalar(
            else_body, params, bcast_vals, vars, idx,
          );
          self.fb.ins().jump(merge_b, &[]);

          self.fb.switch_to_block(merge_b);
          self.fb.seal_block(merge_b);
        }
      }
    }
  }

  fn emit_rolled_expr_scalar(
    &mut self,
    expr: &RolledExpr,
    params: &[RolledParam],
    bcast_vals: &[Option<Value>],
    vars: &HashMap<u32, Variable>,
    idx: Value,
  ) -> Value {
    let ro = MachMemFlags::trusted().with_readonly(true);
    match expr {
      RolledExpr::Const(c) => self.fb.ins().iconst(types::I32, *c as i64),
      RolledExpr::Var(id) => {
        let var = *vars.get(id).expect("rolled scalar var");
        self.fb.use_var(var)
      }
      RolledExpr::Param(pidx) => match params[*pidx] {
        RolledParam::Broadcast { .. } | RolledParam::ConstBroadcast(_) => {
          bcast_vals[*pidx].unwrap()
        }
        RolledParam::Affine1 { region, base: slot_base } => {
          let rbase = self.region_base_ptr(region, false);
          let boff = self.fb.ins().ishl_imm_u(idx, 2);
          let addr = self.fb.ins().iadd(rbase, boff);
          self.fb.ins().load(
            types::I32,
            MachMemFlags::trusted(),
            addr,
            (slot_base * 4) as i32,
          )
        }
        RolledParam::Gather { region, table_id } => {
          let tbase = self
            .fb
            .ins()
            .iconst(self.ptr_t, self.table_ptrs[table_id] as i64);
          let toff = self.fb.ins().ishl_imm_u(idx, 2);
          let taddr = self.fb.ins().iadd(tbase, toff);
          let g_i32 = self.fb.ins().load(types::I32, ro, taddr, 0);
          let g_ptr = self.fb.ins().uextend(self.ptr_t, g_i32);
          let boff = self.fb.ins().ishl_imm_u(g_ptr, 2);
          let rbase = self.region_base_ptr(region, false);
          let addr = self.fb.ins().iadd(rbase, boff);
          self.fb.ins().load(types::I32, MachMemFlags::trusted(), addr, 0)
        }
        RolledParam::ConstTable(tid) => {
          let tbase =
            self.fb.ins().iconst(self.ptr_t, self.table_ptrs[tid] as i64);
          let toff = self.fb.ins().ishl_imm_u(idx, 2);
          let taddr = self.fb.ins().iadd(tbase, toff);
          self.fb.ins().load(types::I32, ro, taddr, 0)
        }
      },
      RolledExpr::Slice { expr, lo, width } => {
        let v = self.emit_rolled_expr_scalar(
          expr, params, bcast_vals, vars, idx,
        );
        let sh = if *lo == 0 {
          v
        } else if *lo >= 32 {
          self.fb.ins().iconst(types::I32, 0)
        } else {
          self.fb.ins().ushr_imm_u(v, *lo as i64)
        };
        self.apply_mask32(sh, *width)
      }
      RolledExpr::Unary { op, expr, nbits } => {
        let v = self.emit_rolled_expr_scalar(
          expr, params, bcast_vals, vars, idx,
        );
        match op {
          UnOp::BitNot => {
            let inv = self.fb.ins().bnot(v);
            self.apply_mask32(inv, *nbits)
          }
          UnOp::Neg => {
            let neg = self.fb.ins().ineg(v);
            self.apply_mask32(neg, *nbits)
          }
          UnOp::Bool | UnOp::RedOr => {
            let c = self.fb.ins().icmp_imm_s(IntCC::NotEqual, v, 0);
            self.fb.ins().uextend(types::I32, c)
          }
          UnOp::LogNot => {
            let c = self.fb.ins().icmp_imm_s(IntCC::Equal, v, 0);
            self.fb.ins().uextend(types::I32, c)
          }
          UnOp::RedAnd => {
            let m = self.fb.ins().iconst(types::I32, mask32(*nbits) as i64);
            let masked = self.fb.ins().band(v, m);
            let c = self.fb.ins().icmp(IntCC::Equal, masked, m);
            self.fb.ins().uextend(types::I32, c)
          }
          UnOp::RedXor => {
            let masked = self.apply_mask32(v, *nbits);
            let pop = self.fb.ins().popcnt(masked);
            self.fb.ins().band_imm_u(pop, 1)
          }
        }
      }
      RolledExpr::Binary { op, lhs, rhs, nbits } => {
        let a = self.emit_rolled_expr_scalar(
          lhs, params, bcast_vals, vars, idx,
        );
        if let RolledExpr::Const(sh_c) = **rhs {
          match op {
            BinOp::Shl => {
              if sh_c >= *nbits {
                return self.fb.ins().iconst(types::I32, 0);
              }
              let r = if sh_c == 0 {
                a
              } else {
                self.fb.ins().ishl_imm_u(a, sh_c as i64)
              };
              return self.apply_mask32(r, *nbits);
            }
            BinOp::Shr => {
              if sh_c >= *nbits {
                return self.fb.ins().iconst(types::I32, 0);
              }
              let r = if sh_c == 0 {
                a
              } else {
                self.fb.ins().ushr_imm_u(a, sh_c as i64)
              };
              return self.apply_mask32(r, *nbits);
            }
            _ => {}
          }
        }
        let b = self.emit_rolled_expr_scalar(
          rhs, params, bcast_vals, vars, idx,
        );
        match op {
          BinOp::Add => {
            let r = self.fb.ins().iadd(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Sub => {
            let r = self.fb.ins().isub(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Mul => {
            let r = self.fb.ins().imul(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Div => {
            let one = self.fb.ins().iconst(types::I32, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().udiv(a, safe_b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Mod => {
            let one = self.fb.ins().iconst(types::I32, 1);
            let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, b, 0);
            let safe_b = self.fb.ins().select(nz, b, one);
            let r = self.fb.ins().urem(a, safe_b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::And => {
            let r = self.fb.ins().band(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Or => {
            let r = self.fb.ins().bor(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Xor => {
            let r = self.fb.ins().bxor(a, b);
            self.apply_mask32(r, *nbits)
          }
          BinOp::Shl => {
            let lim =
              self.fb.ins().iconst(types::I32, (*nbits).min(32) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ishl(a, b);
            let zero = self.fb.ins().iconst(types::I32, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask32(sel, *nbits)
          }
          BinOp::Shr => {
            let lim =
              self.fb.ins().iconst(types::I32, (*nbits).min(32) as i64);
            let ok = self.fb.ins().icmp(IntCC::UnsignedLessThan, b, lim);
            let sh = self.fb.ins().ushr(a, b);
            let zero = self.fb.ins().iconst(types::I32, 0);
            let sel = self.fb.ins().select(ok, sh, zero);
            self.apply_mask32(sel, *nbits)
          }
          BinOp::Eq | BinOp::Ne | BinOp::Lt | BinOp::Le | BinOp::Gt | BinOp::Ge => {
            let cc = match op {
              BinOp::Eq => IntCC::Equal,
              BinOp::Ne => IntCC::NotEqual,
              BinOp::Lt => IntCC::UnsignedLessThan,
              BinOp::Le => IntCC::UnsignedLessThanOrEqual,
              BinOp::Gt => IntCC::UnsignedGreaterThan,
              BinOp::Ge => IntCC::UnsignedGreaterThanOrEqual,
              _ => unreachable!(),
            };
            let c = self.fb.ins().icmp(cc, a, b);
            self.fb.ins().uextend(types::I32, c)
          }
        }
      }
      RolledExpr::Select { cond, then_e, else_e } => {
        let c = self.emit_rolled_expr_scalar(
          cond, params, bcast_vals, vars, idx,
        );
        let tv = self.emit_rolled_expr_scalar(
          then_e, params, bcast_vals, vars, idx,
        );
        let ev = self.emit_rolled_expr_scalar(
          else_e, params, bcast_vals, vars, idx,
        );
        let nz = self.fb.ins().icmp_imm_s(IntCC::NotEqual, c, 0);
        self.fb.ins().select(nz, tv, ev)
      }
    }
  }
}

//------------------------------------------------------------------------
// Intra-Loop Comb-Only Wire SSA Promotion (Dead Store Elimination)
//------------------------------------------------------------------------

fn mark_expr_all_slots(
  expr: &ArenaExpr,
  tables: &[Box<[u32]>],
  forbidden: &mut HashSet<u32>,
  forbidden_c32_ranges: &mut Vec<(u32, u32)>,
) {
  match expr {
    ArenaExpr::Const(_) | ArenaExpr::Var(_) => {}
    ArenaExpr::Sig(sl) | ArenaExpr::SliceConst { slot: sl, .. } => {
      forbidden.insert(*sl);
    }
    ArenaExpr::SliceDyn { slot: sl, idx, .. } => {
      forbidden.insert(*sl);
      mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Arr { table_id, idx, .. } => {
      for &sl in tables[*table_id].iter() {
        forbidden.insert(sl);
      }
      mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::RomLoad { idx, .. } => {
      mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::C32ArrLoad { base, len, idx } => {
      forbidden_c32_ranges.push((*base, *base + *len));
      mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Unary { expr: e, .. } | ArenaExpr::Sext { expr: e, .. } => {
      mark_expr_all_slots(e, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Binary { lhs, rhs, .. } => {
      mark_expr_all_slots(lhs, tables, forbidden, forbidden_c32_ranges);
      mark_expr_all_slots(rhs, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Select { cond, then_e, else_e }
    | ArenaExpr::Ite { cond, then_e, else_e } => {
      mark_expr_all_slots(cond, tables, forbidden, forbidden_c32_ranges);
      mark_expr_all_slots(then_e, tables, forbidden, forbidden_c32_ranges);
      mark_expr_all_slots(else_e, tables, forbidden, forbidden_c32_ranges);
    }
  }
}

fn mark_rolled_regions(
  trip_count: u32,
  params: &[RolledParam],
  tables: &[Box<[u32]>],
  forbidden_regions: &mut HashSet<(u8, u32)>,
) {
  let rcode = |r: ArenaRegion| -> u8 {
    match r {
      ArenaRegion::Comb32 => 1,
      ArenaRegion::Comb64 => 2,
      _ => 0,
    }
  };
  for p in params {
    match *p {
      RolledParam::Affine1 { region, base } => {
        let rc = rcode(region);
        if rc != 0 {
          for i in 0..trip_count {
            forbidden_regions.insert((rc, base + i));
          }
        }
      }
      RolledParam::Gather { region, table_id } => {
        let rc = rcode(region);
        if rc != 0 {
          for &idx in tables[table_id].iter() {
            forbidden_regions.insert((rc, idx));
          }
        }
      }
      RolledParam::Broadcast { region, idx } => {
        let rc = rcode(region);
        if rc != 0 {
          forbidden_regions.insert((rc, idx));
        }
      }
      RolledParam::ConstTable(_) | RolledParam::ConstBroadcast(_) => {}
    }
  }
}

fn mark_stmts_all_slots(
  stmts: &[ArenaStmt],
  tables: &[Box<[u32]>],
  forbidden: &mut HashSet<u32>,
  forbidden_c32_ranges: &mut Vec<(u32, u32)>,
  forbidden_regions: &mut HashSet<(u8, u32)>,
) {
  for st in stmts {
    match st {
      ArenaStmt::VarSet { expr, .. } => {
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::SigSet { slot, expr, .. } => {
        forbidden.insert(*slot);
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::ArrSet { table_id, idx, expr, .. } => {
        for &sl in tables[*table_id].iter() {
          forbidden.insert(sl);
        }
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::C32ArrSet { base, len, idx, expr, .. } => {
        forbidden_c32_ranges.push((*base, *base + *len));
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::SliceSetConst { slot, expr, .. } => {
        forbidden.insert(*slot);
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::SliceSetDyn { slot, idx, expr, .. } => {
        forbidden.insert(*slot);
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
        mark_expr_all_slots(expr, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::WideCopy { dst_slot, src_slot, .. }
      | ArenaStmt::NetCopySlice { dst_slot, src_slot, .. } => {
        forbidden.insert(*dst_slot);
        forbidden.insert(*src_slot);
      }
      ArenaStmt::WideCopyArrRead { dst_slot, table_id, idx, .. } => {
        forbidden.insert(*dst_slot);
        for &sl in tables[*table_id].iter() {
          forbidden.insert(sl);
        }
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::WideCopyArrWrite { table_id, idx, src_slot, .. } => {
        forbidden.insert(*src_slot);
        for &sl in tables[*table_id].iter() {
          forbidden.insert(sl);
        }
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::WideZero { dst_slot, .. }
      | ArenaStmt::NetConstWide { dst_slot, .. } => {
        forbidden.insert(*dst_slot);
      }
      ArenaStmt::WideZeroArr { table_id, idx, .. } => {
        for &sl in tables[*table_id].iter() {
          forbidden.insert(sl);
        }
        mark_expr_all_slots(idx, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::Flip(slots) => {
        for &sl in slots {
          forbidden.insert(sl);
        }
      }
      ArenaStmt::FlipArena { wide_slots, .. } => {
        for &sl in wide_slots {
          forbidden.insert(sl);
        }
      }
      ArenaStmt::If { cond, then_body, else_body } => {
        mark_expr_all_slots(cond, tables, forbidden, forbidden_c32_ranges);
        mark_stmts_all_slots(
          then_body,
          tables,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
        mark_stmts_all_slots(
          else_body,
          tables,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
      }
      ArenaStmt::Scc { watch_slots, body } => {
        for &sl in watch_slots {
          forbidden.insert(sl);
        }
        mark_stmts_all_slots(
          body,
          tables,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
      }
      ArenaStmt::RolledLoop { trip_count, params, .. } => {
        mark_rolled_regions(*trip_count, params, tables, forbidden_regions);
      }
    }
  }
}

fn check_comb_expr_reads(
  expr: &ArenaExpr,
  defined: &HashSet<u32>,
  tables: &[Box<[u32]>],
  forbidden: &mut HashSet<u32>,
  forbidden_c32_ranges: &mut Vec<(u32, u32)>,
) {
  match expr {
    ArenaExpr::Const(_) | ArenaExpr::Var(_) => {}
    ArenaExpr::Sig(sl) | ArenaExpr::SliceConst { slot: sl, .. } => {
      if !defined.contains(sl) {
        forbidden.insert(*sl);
      }
    }
    ArenaExpr::SliceDyn { slot: sl, idx, .. } => {
      forbidden.insert(*sl);
      check_comb_expr_reads(idx, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Arr { table_id, idx, .. } => {
      for &sl in tables[*table_id].iter() {
        forbidden.insert(sl);
      }
      check_comb_expr_reads(idx, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::RomLoad { idx, .. } => {
      check_comb_expr_reads(idx, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::C32ArrLoad { base, len, idx } => {
      forbidden_c32_ranges.push((*base, *base + *len));
      check_comb_expr_reads(idx, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Unary { expr: e, .. } | ArenaExpr::Sext { expr: e, .. } => {
      check_comb_expr_reads(e, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Binary { lhs, rhs, .. } => {
      check_comb_expr_reads(lhs, defined, tables, forbidden, forbidden_c32_ranges);
      check_comb_expr_reads(rhs, defined, tables, forbidden, forbidden_c32_ranges);
    }
    ArenaExpr::Select { cond, then_e, else_e }
    | ArenaExpr::Ite { cond, then_e, else_e } => {
      check_comb_expr_reads(cond, defined, tables, forbidden, forbidden_c32_ranges);
      check_comb_expr_reads(then_e, defined, tables, forbidden, forbidden_c32_ranges);
      check_comb_expr_reads(else_e, defined, tables, forbidden, forbidden_c32_ranges);
    }
  }
}

fn walk_comb_stmts_for_ssa(
  stmts: &[ArenaStmt],
  sig_meta: &[SignalMeta],
  sig_arena: &[ArenaSlot],
  tables: &[Box<[u32]>],
  defined: &mut HashSet<u32>,
  candidates: &mut HashSet<u32>,
  forbidden: &mut HashSet<u32>,
  forbidden_c32_ranges: &mut Vec<(u32, u32)>,
  forbidden_regions: &mut HashSet<(u8, u32)>,
) {
  let is_narrow_comb = |sl: u32| -> bool {
    sig_meta[sl as usize].nwords == 1
      && matches!(
        sig_arena[sl as usize].region,
        ArenaRegion::Comb32 | ArenaRegion::Comb64
      )
  };
  for st in stmts {
    match st {
      ArenaStmt::VarSet { expr, .. } => {
        check_comb_expr_reads(expr, defined, tables, forbidden, forbidden_c32_ranges);
      }
      ArenaStmt::SigSet { slot, non_blocking, expr, .. } => {
        check_comb_expr_reads(expr, defined, tables, forbidden, forbidden_c32_ranges);
        if !*non_blocking && is_narrow_comb(*slot) {
          defined.insert(*slot);
          candidates.insert(*slot);
        } else {
          forbidden.insert(*slot);
        }
      }
      ArenaStmt::SliceSetConst { slot, lo, width, expr } => {
        check_comb_expr_reads(expr, defined, tables, forbidden, forbidden_c32_ranges);
        let nb = sig_meta[*slot as usize].nbits;
        if is_narrow_comb(*slot) {
          if *lo == 0 && *width == nb {
            defined.insert(*slot);
            candidates.insert(*slot);
          } else if !defined.contains(slot) {
            forbidden.insert(*slot);
          }
        } else {
          forbidden.insert(*slot);
        }
      }
      ArenaStmt::NetCopySlice { dst_slot, dst_lo, src_slot, width, .. } => {
        if sig_meta[*dst_slot as usize].nwords != 1
          || sig_meta[*src_slot as usize].nwords != 1
        {
          forbidden.insert(*dst_slot);
          forbidden.insert(*src_slot);
        } else {
          if !defined.contains(src_slot) {
            forbidden.insert(*src_slot);
          }
          let nb = sig_meta[*dst_slot as usize].nbits;
          if is_narrow_comb(*dst_slot) {
            if *dst_lo == 0 && *width == nb {
              defined.insert(*dst_slot);
              candidates.insert(*dst_slot);
            } else if !defined.contains(dst_slot) {
              forbidden.insert(*dst_slot);
            }
          } else {
            forbidden.insert(*dst_slot);
          }
        }
      }
      ArenaStmt::If { cond, then_body, else_body } => {
        check_comb_expr_reads(cond, defined, tables, forbidden, forbidden_c32_ranges);
        let mut def_then = defined.clone();
        let mut def_else = defined.clone();
        walk_comb_stmts_for_ssa(
          then_body,
          sig_meta,
          sig_arena,
          tables,
          &mut def_then,
          candidates,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
        walk_comb_stmts_for_ssa(
          else_body,
          sig_meta,
          sig_arena,
          tables,
          &mut def_else,
          candidates,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
        // Any slot newly defined in BOTH branches is unconditionally defined
        // after the `if`; any slot written in ONLY one branch (and not already
        // defined before the `if`) must stay in memory.
        for &sl in &def_then {
          if !defined.contains(&sl) {
            if def_else.contains(&sl) {
              defined.insert(sl);
            } else {
              forbidden.insert(sl);
            }
          }
        }
        for &sl in &def_else {
          if !defined.contains(&sl) && !def_then.contains(&sl) {
            forbidden.insert(sl);
          }
        }
      }
      ArenaStmt::ArrSet { .. }
      | ArenaStmt::C32ArrSet { .. }
      | ArenaStmt::SliceSetDyn { .. }
      | ArenaStmt::WideCopy { .. }
      | ArenaStmt::WideCopyArrRead { .. }
      | ArenaStmt::WideCopyArrWrite { .. }
      | ArenaStmt::WideZero { .. }
      | ArenaStmt::WideZeroArr { .. }
      | ArenaStmt::NetConstWide { .. }
      | ArenaStmt::Flip(_)
      | ArenaStmt::FlipArena { .. }
      | ArenaStmt::Scc { .. }
      | ArenaStmt::RolledLoop { .. } => {
        mark_stmts_all_slots(
          std::slice::from_ref(st),
          tables,
          forbidden,
          forbidden_c32_ranges,
          forbidden_regions,
        );
      }
    }
  }
}

fn find_ssa_promotable_comb_slots(
  ff_stmts: &[ArenaStmt],
  comb_stmts: &[ArenaStmt],
  sig_meta: &[SignalMeta],
  sig_arena: &[ArenaSlot],
  tables: &[Box<[u32]>],
) -> Vec<u32> {
  if comb_stmts.is_empty() {
    return Vec::new();
  }
  let mut forbidden: HashSet<u32> = HashSet::new();
  let mut forbidden_c32_ranges: Vec<(u32, u32)> = Vec::new();
  let mut forbidden_regions: HashSet<(u8, u32)> = HashSet::new();

  // Any slot read/written in ff_stmts must stay in arena memory!
  mark_stmts_all_slots(
    ff_stmts,
    tables,
    &mut forbidden,
    &mut forbidden_c32_ranges,
    &mut forbidden_regions,
  );

  let mut defined: HashSet<u32> = HashSet::new();
  let mut candidates: HashSet<u32> = HashSet::new();
  walk_comb_stmts_for_ssa(
    comb_stmts,
    sig_meta,
    sig_arena,
    tables,
    &mut defined,
    &mut candidates,
    &mut forbidden,
    &mut forbidden_c32_ranges,
    &mut forbidden_regions,
  );

  let mut out: Vec<u32> = Vec::new();
  for sl in candidates {
    if forbidden.contains(&sl) {
      continue;
    }
    let a = sig_arena[sl as usize];
    let rc = match a.region {
      ArenaRegion::Comb32 => 1,
      ArenaRegion::Comb64 => 2,
      _ => continue,
    };
    if forbidden_regions.contains(&(rc, a.idx)) {
      continue;
    }
    if rc == 1
      && forbidden_c32_ranges
        .iter()
        .any(|&(lo, hi)| a.idx >= lo && a.idx < hi)
    {
      continue;
    }
    out.push(sl);
  }
  out.sort_unstable();
  out
}

//------------------------------------------------------------------------
// Public Arena + Fused Batch Loop Compilation Entry Point
//------------------------------------------------------------------------

pub(crate) struct CompiledArenaBundle {
  pub seg_fns: Vec<Vec<NativeArenaFn>>,
  pub batch_fn: Option<NativeArenaBatchFn>,
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn compile_arena_bundle(
  storage: &mut ArenaJitStorage,
  segments_py: &Bound<'_, PyList>,
  tables_py: &Bound<'_, PyList>,
  table_is_u32: &[bool],
  sig_meta: &[SignalMeta],
  sig_arena: &[ArenaSlot],
  batch_spec: Option<(
    &Bound<'_, PyList>, // ff_stmts
    &Bound<'_, PyList>, // ff_feeding_comb_stmts
    &Bound<'_, PyList>, // post_comb_stmts
    bool,               // ping_pong_safe
    u32,                // n_ff32
    u32,                // n_ff64
    Vec<u32>,           // wide_flip_slots
  )>,
) -> PyResult<CompiledArenaBundle> {
  let mut parsed_segs: Vec<Vec<ArenaStmt>> =
    Vec::with_capacity(segments_py.len());
  let mut any_nonempty = false;
  for seg in segments_py.iter() {
    let stmts = parse_stmts(&seg)?;
    if !stmts.is_empty() {
      any_nonempty = true;
    }
    parsed_segs.push(stmts);
  }

  let parsed_batch = match batch_spec {
    Some((ff_py, comb_py, post_py, pp, n32, n64, wslots)) => {
      any_nonempty = true;
      Some((
        parse_stmts(ff_py)?,
        parse_stmts(comb_py)?,
        parse_stmts(post_py)?,
        pp,
        n32,
        n64,
        wslots,
      ))
    }
    None => None,
  };

  if !any_nonempty {
    return Ok(CompiledArenaBundle {
      seg_fns: vec![Vec::new(); parsed_segs.len()],
      batch_fn: None,
    });
  }

  let table_base_idx = storage._u32_tables.len();
  for item in tables_py.iter() {
    let vec_u32: Vec<u32> = item.extract()?;
    storage._u32_tables.push(vec_u32.into_boxed_slice());
  }
  let table_ptrs: Vec<*const u32> = storage._u32_tables[table_base_idx..]
    .iter()
    .map(|b| b.as_ptr())
    .collect();

  let mut flag_builder = settings::builder();
  flag_builder
    .set("opt_level", "speed")
    .map_err(|e| PyValueError::new_err(format!("Cranelift flag: {e}")))?;
  let isa_builder = cranelift_native::builder()
    .map_err(|e| PyValueError::new_err(format!("Cranelift ISA: {e}")))?;
  let isa = isa_builder
    .finish(settings::Flags::new(flag_builder))
    .map_err(|e| PyValueError::new_err(format!("Cranelift target: {e}")))?;

  let mut jit_builder =
    JITBuilder::with_isa(isa, cranelift_module::default_libcall_names());
  register_arena_helpers(&mut jit_builder);
  let mut module = JITModule::new(jit_builder);
  let helpers =
    declare_arena_helpers(&mut module).map_err(PyValueError::new_err)?;
  let target_cfg = module.target_config();
  let ptr_t = target_cfg.pointer_type();

  let mut seg_func_ids: Vec<Vec<FuncId>> =
    Vec::with_capacity(parsed_segs.len());
  let mut fb_ctx = FunctionBuilderContext::new();

  // 1) Compile all arena segment functions
  for (seg_idx, stmts) in parsed_segs.iter().enumerate() {
    let mut chunk_ids = Vec::new();
    if !stmts.is_empty() {
      let mut ctx = module.make_context();
      let mut sig = module.make_signature();
      for _ in 0..8 {
        sig.params.push(AbiParam::new(ptr_t));
      }
      sig.returns.push(AbiParam::new(types::I32));
      ctx.func.signature = sig;

      {
        let mut fb = FunctionBuilder::new(&mut ctx.func, &mut fb_ctx);
        let entry = fb.create_block();
        fb.append_block_params_for_function_params(entry);
        fb.switch_to_block(entry);
        fb.seal_block(entry);
        let ps = fb.block_params(entry);
        let (f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs_arg, meta_arg) =
          (ps[0], ps[1], ps[2], ps[3], ps[4], ps[5], ps[6], ps[7]);

        let mut em = ArenaFnEmitter {
          fb,
          module: &mut module,
          helpers: &helpers,
          ptr_t,
          f32_i,
          f32_o,
          c32,
          f64_i,
          f64_o,
          c64,
          ptrs_arg,
          meta_arg,
          sig_meta,
          sig_arena,
          table_ptrs: &table_ptrs,
          table_is_u32,
          u64_consts: &mut storage._u64_consts,
          vars: HashMap::new(),
          promoted_comb_vars: HashMap::new(),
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

      let name = format!("arena_seg_{seg_idx}");
      let fid = module
        .declare_function(&name, Linkage::Export, &ctx.func.signature)
        .map_err(|e| PyValueError::new_err(format!("Declare {name}: {e}")))?;
      module
        .define_function(fid, &mut ctx)
        .map_err(|e| PyValueError::new_err(format!("Define {name}: {e}")))?;
      if let Some(cc) = ctx.compiled_code() {
        storage.total_code_bytes += cc.code_buffer().len();
      }
      module.clear_context(&mut ctx);
      chunk_ids.push(fid);
    }
    seg_func_ids.push(chunk_ids);
  }

  // 2) Compile fused `sim_tick_n(N)` ping-pong batch loop function
  let batch_fid = if let Some((
    ff_stmts,
    comb_stmts,
    post_stmts,
    ping_pong,
    n_ff32,
    n_ff64,
    wide_flips,
  )) = parsed_batch
  {
    let mut ctx = module.make_context();
    let mut sig = module.make_signature();
    sig.params.push(AbiParam::new(types::I64)); // n_cycles
    for _ in 0..8 {
      sig.params.push(AbiParam::new(ptr_t));
    }
    sig.returns.push(AbiParam::new(types::I32));
    ctx.func.signature = sig;

    {
      let mut fb = FunctionBuilder::new(&mut ctx.func, &mut fb_ctx);
      let entry = fb.create_block();
      fb.append_block_params_for_function_params(entry);
      fb.switch_to_block(entry);
      fb.seal_block(entry);
      let ps = fb.block_params(entry);
      let n_cycles = ps[0];
      let orig_f32_i = ps[1];
      let orig_f32_o = ps[2];
      let c32 = ps[3];
      let orig_f64_i = ps[4];
      let orig_f64_o = ps[5];
      let c64 = ps[6];
      let ptrs_arg = ps[7];
      let meta_arg = ps[8];

      let mut em = ArenaFnEmitter {
        fb,
        module: &mut module,
        helpers: &helpers,
        ptr_t,
        f32_i: orig_f32_i,
        f32_o: orig_f32_o,
        c32,
        f64_i: orig_f64_i,
        f64_o: orig_f64_o,
        c64,
        ptrs_arg,
        meta_arg,
        sig_meta,
        sig_arena,
        table_ptrs: &table_ptrs,
        table_is_u32,
        u64_consts: &mut storage._u64_consts,
        vars: HashMap::new(),
        promoted_comb_vars: HashMap::new(),
        val_cache: HashMap::new(),
        next_cache: HashMap::new(),
        func_refs: HashMap::new(),
        err_block: None,
      };

      let promotable_comb = find_ssa_promotable_comb_slots(
        &ff_stmts,
        &comb_stmts,
        sig_meta,
        sig_arena,
        &storage._u32_tables[table_base_idx..],
      );
      let mut comb_ssa_map: HashMap<u32, Variable> =
        HashMap::with_capacity(promotable_comb.len());
      let init_zero = em.fb.ins().iconst(types::I64, 0);
      for &sl in &promotable_comb {
        let v = em.fb.declare_var(types::I64);
        em.fb.def_var(v, init_zero);
        comb_ssa_map.insert(sl, v);
      }

      let t_var = em.fb.declare_var(types::I64);
      let z64 = em.fb.ins().iconst(types::I64, 0);
      em.fb.def_var(t_var, z64);

      let f32_a_var = em.fb.declare_var(ptr_t);
      let f32_b_var = em.fb.declare_var(ptr_t);
      let f64_a_var = em.fb.declare_var(ptr_t);
      let f64_b_var = em.fb.declare_var(ptr_t);
      em.fb.def_var(f32_a_var, orig_f32_i);
      em.fb.def_var(f32_b_var, orig_f32_o);
      em.fb.def_var(f64_a_var, orig_f64_i);
      em.fb.def_var(f64_b_var, orig_f64_o);

      let loop_hdr = em.fb.create_block();
      let loop_body = em.fb.create_block();
      let loop_done = em.fb.create_block();
      em.fb.ins().jump(loop_hdr, &[]);

      em.fb.switch_to_block(loop_hdr);
      let t_cur = em.fb.use_var(t_var);
      let has_more =
        em.fb.ins().icmp(IntCC::UnsignedLessThan, t_cur, n_cycles);
      em.fb.ins().brif(has_more, loop_body, &[], loop_done, &[]);

      em.fb.switch_to_block(loop_body);
      em.fb.seal_block(loop_body);

      if ping_pong {
        let f32_a = em.fb.use_var(f32_a_var);
        let f32_b = em.fb.use_var(f32_b_var);
        let f64_a = em.fb.use_var(f64_a_var);
        let f64_b = em.fb.use_var(f64_b_var);

        // FF step reads (a) -> writes (b)
        em.f32_i = f32_a;
        em.f32_o = f32_b;
        em.f64_i = f64_a;
        em.f64_o = f64_b;
        em.clear_caches();
        em.emit_stmts(&ff_stmts);

        // FF-feeding comb step reads newly flipped state (b)
        if !comb_stmts.is_empty() {
          em.f32_i = f32_b;
          em.f32_o = f32_a;
          em.f64_i = f64_b;
          em.f64_o = f64_a;
          em.clear_caches();
          std::mem::swap(&mut em.promoted_comb_vars, &mut comb_ssa_map);
          em.emit_stmts(&comb_stmts);
          std::mem::swap(&mut em.promoted_comb_vars, &mut comb_ssa_map);
        }

        // Pointer swap (zero memcpy!)
        em.fb.def_var(f32_a_var, f32_b);
        em.fb.def_var(f32_b_var, f32_a);
        em.fb.def_var(f64_a_var, f64_b);
        em.fb.def_var(f64_b_var, f64_a);
      } else {
        em.f32_i = orig_f32_i;
        em.f32_o = orig_f32_o;
        em.f64_i = orig_f64_i;
        em.f64_o = orig_f64_o;
        em.clear_caches();
        em.emit_stmts(&ff_stmts);
        if n_ff32 > 0 || n_ff64 > 0 || !wide_flips.is_empty() {
          em.emit_stmt(&ArenaStmt::FlipArena {
            n_ff32,
            n_ff64,
            wide_slots: wide_flips.clone(),
          });
        }
        if !comb_stmts.is_empty() {
          em.clear_caches();
          std::mem::swap(&mut em.promoted_comb_vars, &mut comb_ssa_map);
          em.emit_stmts(&comb_stmts);
          std::mem::swap(&mut em.promoted_comb_vars, &mut comb_ssa_map);
        }
      }

      let t_next = em.fb.ins().iadd_imm_s(t_cur, 1);
      em.fb.def_var(t_var, t_next);
      em.fb.ins().jump(loop_hdr, &[]);
      em.fb.seal_block(loop_hdr);

      em.fb.switch_to_block(loop_done);
      em.fb.seal_block(loop_done);

      if ping_pong {
        let final_f32 = em.fb.use_var(f32_a_var);
        let final_f64 = em.fb.use_var(f64_a_var);
        let fr = em.helper_ref(em.helpers.sync_pingpong);
        let n32_v = em.fb.ins().iconst(types::I32, n_ff32 as i64);
        let n64_v = em.fb.ins().iconst(types::I32, n_ff64 as i64);
        em.fb.ins().call(
          fr,
          &[
            final_f32, orig_f32_i, orig_f32_o, n32_v, final_f64, orig_f64_i,
            orig_f64_o, n64_v,
          ],
        );
      }

      // Materialize ALL combinational wires & observer outputs once at end
      em.f32_i = orig_f32_i;
      em.f32_o = orig_f32_o;
      em.f64_i = orig_f64_i;
      em.f64_o = orig_f64_o;
      em.clear_caches();
      em.emit_stmts(&post_stmts);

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

    let fid = module
      .declare_function("arena_batch_loop", Linkage::Export, &ctx.func.signature)
      .map_err(|e| PyValueError::new_err(format!("Declare batch: {e}")))?;
    module
      .define_function(fid, &mut ctx)
      .map_err(|e| PyValueError::new_err(format!("Define batch: {e}")))?;
    if let Some(cc) = ctx.compiled_code() {
      storage.total_code_bytes += cc.code_buffer().len();
    }
    module.clear_context(&mut ctx);
    Some(fid)
  } else {
    None
  };

  module
    .finalize_definitions()
    .map_err(|e| PyValueError::new_err(format!("Finalize arena JIT: {e}")))?;

  let mut seg_fns = Vec::with_capacity(seg_func_ids.len());
  for chunk_ids in seg_func_ids {
    let mut fns = Vec::with_capacity(chunk_ids.len());
    for fid in chunk_ids {
      let ptr = module.get_finalized_function(fid);
      let f: NativeArenaFn = unsafe { std::mem::transmute(ptr) };
      fns.push(f);
    }
    seg_fns.push(fns);
  }

  let batch_fn = batch_fid.map(|fid| {
    let ptr = module.get_finalized_function(fid);
    unsafe { std::mem::transmute::<*const u8, NativeArenaBatchFn>(ptr) }
  });

  storage._modules.push(module);
  Ok(CompiledArenaBundle { seg_fns, batch_fn })
}
