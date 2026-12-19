//========================================================================
// sim_engine.rs
//========================================================================
// Hybrid zero-JIT and Cranelift-JIT native Rust simulation engine
// (`RustSimEngine`) for PyMTL3.
//
// Powers both `RustSimPassGroup` (Tier 1.5, zero compile latency) and
// `RustCompiledPassGroup` (Tier 2, in-process Cranelift JIT) without
// restricting the PyMTL3 DSL:
// - `Step::NativeFns`: fused Cranelift-compiled native kernels operating
//   zero-copy directly on live `Bits` storage (`SignalPtrs`).
// - `Step::FlipAll`: tight Rust loop flipping `Bits` (and `BitStruct`
//   leaf `Bits`) flip-flops in place, with `._flip()` fallback for custom
//   Python signal objects.
// - `Step::NetCopy`: direct Rust `Bits`-to-`Bits` (and slice/constant)
//   copies replacing `GenDAGPass`'s generated Python net functions.
// - `Step::SccLoop`: native fixed-point convergence loop that snapshots
//   watched `Bits` words onto the stack (zero heap allocation per cycle)
//   instead of Python `clone()` / `deepcopy()`.
// - `Step::InportCheck`: native pointer-identity check replacing
//   `PrepareSimPass`'s generated `check_top_level_inports` Python code.
// - `Step::PyCallable`: invokes arbitrary Python `@update`, `@update_ff`,
//   `@update_once`, greenlet, VCD, and `line_trace` callables via
//   `abi3`-safe `PyObject_CallObject(cb, NULL)`.
//
// Notes for non-Rust readers:
// - Re-entrancy: All `run_*` methods take `&self` (shared borrow) and
//   store `simulated_cycles` in an `AtomicU64` (relaxed ordering, single
//   cycle overhead) so mid-tick Python callbacks (e.g. `print_line_trace`
//   calling `sim_cycle_count()`) never trigger PyO3 borrow conflicts.
// - Zero-copy JIT safety: `_signal_objs` owns strong `Py<Bits>` refs for
//   the engine's lifetime, and wide `Bits` copy in place on `@=`/`<<=`,
//   so raw pointers in `signal_ptrs` stay valid across mixed Python+JIT
//   execution.
// - Pure-RTL fast paths: `FastTickPlan` eliminates per-step enum dispatch
//   on `sim_tick()`, and `FastBatchPlan` runs `init_up` once followed by
//   `n` native `[ff_only, up]` iterations on `sim_tick_n(n)`.
//
// Author : Yanghui Ou, Moyang Wang
//   Date : Dec 11, 2026; Dec 15, 2026

use std::alloc::{alloc_zeroed, dealloc, Layout};
use std::collections::HashMap;
use std::ptr::NonNull;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use pyo3::exceptions::{PyAssertionError, PyIndexError, PyValueError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyList, PyString, PyTuple};

use crate::bits::{py_write_epoch, Bits, MAX_LIMBS};
#[cfg(feature = "jit")]
use crate::jit::{
  compile_segments, JitStorage, NativeKernelFn, SignalMeta, SignalPtrs,
};
#[cfg(feature = "jit")]
use crate::jit_arena::{
  compile_arena_bundle, ArenaJitStorage, ArenaRegion, ArenaSlot,
  NativeArenaBatchFn, NativeArenaFn,
};

// 64-byte cache-line aligned heap buffer for Split-Width Flat SoA Arenas.
#[cfg(feature = "jit")]
struct AlignedBuf<T> {
  ptr: NonNull<T>,
  len: usize,
}

#[cfg(feature = "jit")]
impl<T> AlignedBuf<T> {
  fn empty() -> Self {
    Self {
      ptr: NonNull::dangling(),
      len: 0,
    }
  }

  fn new_zeroed(len: usize) -> Self {
    if len == 0 {
      return Self::empty();
    }
    let bytes = len * std::mem::size_of::<T>();
    let align = 64usize.max(std::mem::align_of::<T>());
    let layout = Layout::from_size_align(bytes, align)
      .expect("Invalid aligned arena layout");
    let raw = unsafe { alloc_zeroed(layout) as *mut T };
    let ptr = NonNull::new(raw).expect("Arena allocation OOM");
    Self { ptr, len }
  }

  #[inline(always)]
  fn as_mut_ptr(&self) -> *mut T {
    if self.len == 0 {
      std::ptr::null_mut()
    } else {
      self.ptr.as_ptr()
    }
  }
}

#[cfg(feature = "jit")]
impl<T> Drop for AlignedBuf<T> {
  fn drop(&mut self) {
    if self.len > 0 {
      let bytes = self.len * std::mem::size_of::<T>();
      let align = 64usize.max(std::mem::align_of::<T>());
      let layout = Layout::from_size_align(bytes, align).unwrap();
      unsafe {
        dealloc(self.ptr.as_ptr() as *mut u8, layout);
      }
    }
  }
}

//------------------------------------------------------------------------
// Step Definitions
//------------------------------------------------------------------------

// Single wire-net transfer inside `Step::NetCopy`.
enum NetCopyItem {
  // Fast whole-signal copy between two distinct `Bits` of equal width.
  CopyWhole {
    src: Py<Bits>,
    dst: Py<Bits>,
  },

  // General slice-to-slice copy (handles self-aliasing `src == dst`).
  CopySlice {
    src: Py<Bits>,
    src_lo: u16,
    dst: Py<Bits>,
    dst_lo: u16,
    width: u16,
  },

  // Narrow constant (`<= 64` bits) written to `dst[dst_lo .. dst_lo+w]`.
  ConstU64 {
    dst: Py<Bits>,
    dst_lo: u16,
    width: u16,
    val: u64,
  },

  // Wide constant (`> 64` bits) written to `dst[dst_lo .. dst_lo+w]`.
  ConstWide {
    dst: Py<Bits>,
    dst_lo: u16,
    width: u16,
    words: Box<[u64]>,
  },
}

// Fallback watcher for non-`Bits` Python signals inside an SCC (e.g.
// plain Python `int` or custom class on a CL/FL wire).
struct PyWatchItem {
  host: Py<PyAny>,
  attr: Option<Py<PyString>>,
  list_idx: isize,
  has_clone: bool,
}

// Top-level `InPort` identity check (`getattr(host, attr) is expected`).
struct InportCheckItem {
  host: Py<PyAny>,
  attr: Option<Py<PyString>>,
  list_idx: isize,
  expected: Py<PyAny>,
  err_msg: String,
}

// One executable step in a flat simulation schedule.
enum SimStep {
  PyCallable(Py<PyAny>),
  FlipAll {
    bits: Vec<Py<Bits>>,
    py_objs: Vec<Py<PyAny>>,
  },
  NetCopy(Vec<NetCopyItem>),
  SccLoop {
    steps: Vec<usize>,
    watch_bits: Vec<Py<Bits>>,
    total_watch_words: usize,
    watch_py: Vec<PyWatchItem>,
    err_msg: String,
  },
  InportCheck(Vec<InportCheckItem>),
  AdvanceCycle,
  #[cfg(feature = "jit")]
  NativeFns {
    fns: Vec<NativeKernelFn>,
    err_msg: String,
  },
  #[cfg(feature = "jit")]
  NativeArenaFns {
    fns: Vec<NativeArenaFn>,
    err_msg: String,
  },
}

// Pure-RTL fast-path plans cached inside `RustSimEngine` when a model
// compiles cleanly to native Cranelift kernels.
#[cfg(feature = "jit")]
struct FastTickPlan {
  fns: Vec<NativeKernelFn>,
  inport_idx: Option<usize>,
  err_msg: String,
}

#[cfg(feature = "jit")]
struct FastBatchPlan {
  init_up: Vec<NativeKernelFn>,
  ff_up: Vec<NativeKernelFn>,
  inport_idx: Option<usize>,
  err_msg: String,
}

#[cfg(feature = "jit")]
struct FastArenaPlan {
  init_up: Vec<NativeArenaFn>,
  tick_ff_up: Vec<NativeArenaFn>,
  batch_fn: Option<NativeArenaBatchFn>,
  inport_idx: Option<usize>,
  err_msg: String,
}

//------------------------------------------------------------------------
// RustSimEngine
//------------------------------------------------------------------------

#[pyclass(module = "pymtl3._rust")]
pub struct RustSimEngine {
  simulated_cycles: AtomicU64,
  cyclic_error_cls: Py<PyAny>,
  deepcopy_fn: Py<PyAny>,
  all_steps: Vec<SimStep>,
  tick_steps: Vec<usize>,
  eval_comb_steps: Vec<usize>,
  update_steps: Vec<usize>,
  ff_steps: Vec<usize>,

  // Owned live `Bits` signals + raw zero-copy pointers for JIT kernels.
  #[cfg(feature = "jit")]
  _signal_objs: Vec<Py<Bits>>,
  #[cfg(feature = "jit")]
  signal_ptrs: Vec<SignalPtrs>,
  #[cfg(feature = "jit")]
  signal_meta: Vec<SignalMeta>,
  #[cfg(feature = "jit")]
  jit_storage: JitStorage,

  // 64B-aligned Split-Width Flat SoA Arena storage & SIMD JIT state.
  #[cfg(feature = "jit")]
  arena_ff32_v: AlignedBuf<u32>,
  #[cfg(feature = "jit")]
  arena_ff32_nx: AlignedBuf<u32>,
  #[cfg(feature = "jit")]
  arena_comb32: AlignedBuf<u32>,
  #[cfg(feature = "jit")]
  arena_ff64_v: AlignedBuf<u64>,
  #[cfg(feature = "jit")]
  arena_ff64_nx: AlignedBuf<u64>,
  #[cfg(feature = "jit")]
  arena_comb64: AlignedBuf<u64>,
  #[cfg(feature = "jit")]
  arena_attached_bits: Vec<Py<Bits>>,
  #[cfg(feature = "jit")]
  sig_arena: Vec<ArenaSlot>,
  #[cfg(feature = "jit")]
  arena_jit_storage: ArenaJitStorage,
  #[cfg(feature = "jit")]
  compiled_batch_fn: Option<NativeArenaBatchFn>,

  // Sound Epoch-Tracked Dirty-Inport Gating state.
  last_sim_epoch: AtomicU64,
  comb_clean: AtomicBool,

  // Pure-RTL fast paths (single-tick and batched `sim_tick_n`).
  #[cfg(feature = "jit")]
  fast_tick_native: Option<FastTickPlan>,
  #[cfg(feature = "jit")]
  fast_batch_native: Option<FastBatchPlan>,
  #[cfg(feature = "jit")]
  fast_arena_plan: Option<FastArenaPlan>,
}

#[cfg(feature = "jit")]
impl Drop for RustSimEngine {
  fn drop(&mut self) {
    if !self.arena_attached_bits.is_empty() {
      Python::attach(|py| {
        for b in self.arena_attached_bits.drain(..) {
          b.bind(py).borrow_mut().detach_arena();
        }
      });
    }
  }
}

// SAFETY: `SignalPtrs` pointers belong exclusively to `_signal_objs`
// owned by this `RustSimEngine` and are only dereferenced under the GIL.
#[cfg(feature = "jit")]
unsafe impl Send for RustSimEngine {}

// SAFETY: Same as `Send` above — all JIT accesses hold the Python GIL.
#[cfg(feature = "jit")]
unsafe impl Sync for RustSimEngine {}

impl RustSimEngine {
  // Executes a slice of step indices sequentially.
  #[inline]
  fn exec_step_list(
    &self,
    py: Python<'_>,
    steps: &[usize],
  ) -> PyResult<()> {
    for &idx in steps {
      self.exec_step(py, &self.all_steps[idx])?;
    }
    Ok(())
  }

  // Executes one `SimStep`.
  fn exec_step(&self, py: Python<'_>, step: &SimStep) -> PyResult<()> {
    match step {
      SimStep::PyCallable(cb) => {
        // SAFETY: We hold the GIL via `py`, `cb` is a valid owned
        // callable, and NULL args invokes CPython's zero-arg fast path.
        unsafe {
          let res =
            ffi::PyObject_CallObject(cb.as_ptr(), std::ptr::null_mut());
          if res.is_null() {
            return Err(PyErr::fetch(py));
          }
          ffi::Py_DECREF(res);
        }
      }

      SimStep::FlipAll { bits, py_objs } => {
        for b in bits {
          b.bind(py).borrow_mut().flip_in_place();
        }
        for obj in py_objs {
          obj.bind(py).call_method0("_flip")?;
        }
      }

      SimStep::NetCopy(items) => {
        let mut buf = [0u64; MAX_LIMBS];
        for item in items {
          match item {
            NetCopyItem::CopyWhole { src, dst } => {
              if src.as_ptr() == dst.as_ptr() {
                continue;
              }
              let s_ref = src.bind(py).borrow();
              dst.bind(py).borrow_mut().copy_whole_from(&s_ref);
            }
            NetCopyItem::CopySlice {
              src,
              src_lo,
              dst,
              dst_lo,
              width,
            } => {
              // Read into stack buffer before borrowing `dst` mutably so
              // self-aliasing (`a[4:8] //= a[0:4]`) never panics.
              let k = src
                .bind(py)
                .borrow()
                .read_slice_into(*src_lo, *width, &mut buf);
              dst.bind(py).borrow_mut().write_slice_from(
                *dst_lo,
                *width,
                &buf[..k],
              );
            }
            NetCopyItem::ConstU64 { dst, dst_lo, width, val } => {
              dst.bind(py).borrow_mut().write_slice_from(
                *dst_lo,
                *width,
                &[*val],
              );
            }
            NetCopyItem::ConstWide { dst, dst_lo, width, words } => {
              dst
                .bind(py)
                .borrow_mut()
                .write_slice_from(*dst_lo, *width, words);
            }
          }
        }
      }

      SimStep::SccLoop {
        steps,
        watch_bits,
        total_watch_words,
        watch_py,
        err_msg,
      } => {
        self.exec_scc_loop(
          py,
          steps,
          watch_bits,
          *total_watch_words,
          watch_py,
          err_msg,
        )?;
      }

      SimStep::InportCheck(items) => {
        for item in items {
          let matches = match &item.attr {
            Some(a) => {
              // SAFETY: We hold the GIL via `py`; `host` and `a` are
              // valid owned `PyObject`s, and we `Py_DECREF` the lookup.
              unsafe {
                let cur =
                  ffi::PyObject_GetAttr(item.host.as_ptr(), a.as_ptr());
                if cur.is_null() {
                  return Err(PyErr::fetch(py));
                }
                let ok = cur == item.expected.as_ptr();
                ffi::Py_DECREF(cur);
                ok
              }
            }
            None => {
              let cur = item.host.bind(py).get_item(item.list_idx)?;
              cur.as_ptr() == item.expected.as_ptr()
            }
          };
          if !matches {
            return Err(PyAssertionError::new_err(item.err_msg.clone()));
          }
        }
      }

      SimStep::AdvanceCycle => {
        let prev = self.simulated_cycles.load(Ordering::Relaxed);
        self.simulated_cycles.store(prev + 1, Ordering::Relaxed);
      }

      #[cfg(feature = "jit")]
      SimStep::NativeFns { fns, err_msg } => {
        let ptrs = self.signal_ptrs.as_ptr();
        let meta = self.signal_meta.as_ptr();
        for &f in fns {
          let rc = unsafe { f(ptrs, meta) };
          if rc != 0 {
            let msg = if err_msg.is_empty() {
              "Combinational loop detected at runtime after 100 iters!"
            } else {
              err_msg.as_str()
            };
            let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
            return Err(PyErr::from_value(exc));
          }
        }
      }

      #[cfg(feature = "jit")]
      SimStep::NativeArenaFns { fns, err_msg } => {
        let f32_i = self.arena_ff32_v.as_mut_ptr();
        let f32_o = self.arena_ff32_nx.as_mut_ptr();
        let c32 = self.arena_comb32.as_mut_ptr();
        let f64_i = self.arena_ff64_v.as_mut_ptr();
        let f64_o = self.arena_ff64_nx.as_mut_ptr();
        let c64 = self.arena_comb64.as_mut_ptr();
        let ptrs = self.signal_ptrs.as_ptr();
        let meta = self.signal_meta.as_ptr();
        for &f in fns {
          let rc = unsafe {
            f(f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta)
          };
          if rc != 0 {
            let msg = if err_msg.is_empty() {
              "Combinational loop detected at runtime after 100 iters!"
            } else {
              err_msg.as_str()
            };
            let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
            return Err(PyErr::from_value(exc));
          }
        }
      }
    }
    Ok(())
  }

  // Runs a combinational SCC fixed-point loop up to 100 iterations.
  // Uses a stack `[u64; 256]` snapshot buffer for <= 256 watched words
  // (zero heap allocation per cycle and safe across nested re-entrancy).
  fn exec_scc_loop(
    &self,
    py: Python<'_>,
    steps: &[usize],
    watch_bits: &[Py<Bits>],
    total_watch_words: usize,
    watch_py: &[PyWatchItem],
    err_msg: &str,
  ) -> PyResult<()> {
    let mut stack_snap = [0u64; 256];
    let mut heap_snap: Vec<u64>;
    let snap: &mut [u64] = if total_watch_words <= stack_snap.len() {
      &mut stack_snap[..total_watch_words]
    } else {
      heap_snap = vec![0u64; total_watch_words];
      &mut heap_snap
    };

    let mut py_snaps: Vec<Py<PyAny>> = Vec::with_capacity(watch_py.len());

    for iter in 1..=100u32 {
      // 1) Snapshot all watched `Bits` values into flat word buffer.
      let mut off = 0usize;
      for b in watch_bits {
        let br = b.bind(py).borrow();
        let nw = br.num_words();
        br.snapshot_words(&mut snap[off..off + nw]);
        off += nw;
      }

      // 2) Snapshot any non-`Bits` watched Python objects.
      if !watch_py.is_empty() {
        py_snaps.clear();
        for w in watch_py {
          let cur = match &w.attr {
            Some(a) => w.host.bind(py).getattr(a.bind(py))?,
            None => w.host.bind(py).get_item(w.list_idx)?,
          };
          let copy_obj = if w.has_clone {
            cur.call_method0("clone")?
          } else {
            self.deepcopy_fn.bind(py).call1((cur,))?
          };
          py_snaps.push(copy_obj.unbind());
        }
      }

      // 3) Execute all blocks in the SCC in intra-SCC BFS order.
      self.exec_step_list(py, steps)?;

      // 4) Check convergence: did any watched signal change?
      let mut changed = false;
      let mut off = 0usize;
      for b in watch_bits {
        let br = b.bind(py).borrow();
        let nw = br.num_words();
        if !br.matches_snapshot(&snap[off..off + nw]) {
          changed = true;
          break;
        }
        off += nw;
      }

      if !changed && !watch_py.is_empty() {
        for (i, w) in watch_py.iter().enumerate() {
          let cur = match &w.attr {
            Some(a) => w.host.bind(py).getattr(a.bind(py))?,
            None => w.host.bind(py).get_item(w.list_idx)?,
          };
          if cur.ne(py_snaps[i].bind(py))? {
            changed = true;
            break;
          }
        }
      }

      if !changed {
        return Ok(());
      }

      if iter == 100 {
        let exc = self.cyclic_error_cls.bind(py).call1((err_msg,))?;
        return Err(PyErr::from_value(exc));
      }
    }
    Ok(())
  }
}

//------------------------------------------------------------------------
// Python-Exposed Methods (`#[pymethods]`)
//------------------------------------------------------------------------

#[pymethods]
impl RustSimEngine {
  #[new]
  fn py_new(cyclic_error_cls: Py<PyAny>, deepcopy_fn: Py<PyAny>) -> Self {
    RustSimEngine {
      simulated_cycles: AtomicU64::new(0),
      cyclic_error_cls,
      deepcopy_fn,
      all_steps: Vec::new(),
      tick_steps: Vec::new(),
      eval_comb_steps: Vec::new(),
      update_steps: Vec::new(),
      ff_steps: Vec::new(),
      #[cfg(feature = "jit")]
      _signal_objs: Vec::new(),
      #[cfg(feature = "jit")]
      signal_ptrs: Vec::new(),
      #[cfg(feature = "jit")]
      signal_meta: Vec::new(),
      #[cfg(feature = "jit")]
      jit_storage: JitStorage::new(),
      #[cfg(feature = "jit")]
      arena_ff32_v: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_ff32_nx: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_comb32: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_ff64_v: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_ff64_nx: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_comb64: AlignedBuf::empty(),
      #[cfg(feature = "jit")]
      arena_attached_bits: Vec::new(),
      #[cfg(feature = "jit")]
      sig_arena: Vec::new(),
      #[cfg(feature = "jit")]
      arena_jit_storage: ArenaJitStorage::new(),
      #[cfg(feature = "jit")]
      compiled_batch_fn: None,
      last_sim_epoch: AtomicU64::new(0),
      comb_clean: AtomicBool::new(false),
      #[cfg(feature = "jit")]
      fast_tick_native: None,
      #[cfg(feature = "jit")]
      fast_batch_native: None,
      #[cfg(feature = "jit")]
      fast_arena_plan: None,
    }
  }

  // Registers the flat table of live `Bits` signals for zero-copy JIT
  // execution (`signal_ptrs[slot]` points directly into each `Bits`).
  #[cfg(feature = "jit")]
  fn set_signal_table(
    &mut self,
    signals: &Bound<'_, PyList>,
  ) -> PyResult<()> {
    self._signal_objs.clear();
    self.signal_ptrs.clear();
    self.signal_meta.clear();
    self._signal_objs.reserve(signals.len());
    self.signal_ptrs.reserve(signals.len());
    self.signal_meta.reserve(signals.len());

    for item in signals.iter() {
      let b = item.cast::<Bits>()?;
      let (val, next, nbits, nwords) = b.borrow_mut().raw_storage_ptrs();
      self._signal_objs.push(b.clone().unbind());
      self.signal_ptrs.push(SignalPtrs { val, next });
      self.signal_meta.push(SignalMeta { nbits, nwords });
    }
    Ok(())
  }

  // Compiles multiple IR statement segments into one shared Cranelift
  // `JITModule` and registers one `SimStep::NativeFns` step per segment.
  #[cfg(feature = "jit")]
  fn compile_native_steps(
    &mut self,
    segments: &Bound<'_, PyList>,
    tables: &Bound<'_, PyList>,
    err_msgs: Vec<String>,
  ) -> PyResult<Vec<usize>> {
    if segments.len() != err_msgs.len() {
      return Err(PyValueError::new_err(
        "segments and err_msgs length mismatch",
      ));
    }
    let compiled = compile_segments(
      &mut self.jit_storage,
      segments,
      tables,
      &self.signal_meta,
    )?;
    let mut step_ids = Vec::with_capacity(compiled.len());
    for (fns, err_msg) in compiled.into_iter().zip(err_msgs) {
      let idx = self.all_steps.len();
      self.all_steps.push(SimStep::NativeFns { fns, err_msg });
      step_ids.push(idx);
    }
    Ok(step_ids)
  }

  // Allocates 64B-aligned Split-Width SoA Arenas, attaches all <=64-bit
  // live `Bits` signals (zero-copy dual view), and populates `signal_ptrs`,
  // `signal_meta`, and `sig_arena` for `compile_arena_steps`.
  #[cfg(feature = "jit")]
  fn set_arena_layout(
    &mut self,
    py: Python<'_>,
    ff32_objs: &Bound<'_, PyList>,
    comb32_objs: &Bound<'_, PyList>,
    ff64_objs: &Bound<'_, PyList>,
    comb64_objs: &Bound<'_, PyList>,
    signals: &Bound<'_, PyList>,
  ) -> PyResult<()> {
    // Detach any previously attached bits before reallocating arenas.
    for b in self.arena_attached_bits.drain(..) {
      b.bind(py).borrow_mut().detach_arena();
    }

    let n_ff32 = ff32_objs.len();
    let n_comb32 = comb32_objs.len();
    let n_ff64 = ff64_objs.len();
    let n_comb64 = comb64_objs.len();

    self.arena_ff32_v = AlignedBuf::new_zeroed(n_ff32);
    self.arena_ff32_nx = AlignedBuf::new_zeroed(n_ff32);
    self.arena_comb32 = AlignedBuf::new_zeroed(n_comb32);
    self.arena_ff64_v = AlignedBuf::new_zeroed(n_ff64);
    self.arena_ff64_nx = AlignedBuf::new_zeroed(n_ff64);
    self.arena_comb64 = AlignedBuf::new_zeroed(n_comb64);

    let mut ptr_to_loc: HashMap<usize, ArenaSlot> = HashMap::new();

    for (i, item) in ff32_objs.iter().enumerate() {
      if item.is_none() {
        continue; // 64B cache-line alignment padding slot
      }
      let b = item.cast::<Bits>()?;
      let vp = unsafe { self.arena_ff32_v.as_mut_ptr().add(i) };
      let np = unsafe { self.arena_ff32_nx.as_mut_ptr().add(i) };
      b.borrow_mut().attach_arena32(vp, np);
      ptr_to_loc.insert(
        b.as_ptr() as usize,
        ArenaSlot {
          region: ArenaRegion::Ff32,
          idx: i as u32,
        },
      );
      self.arena_attached_bits.push(b.clone().unbind());
    }

    for (i, item) in comb32_objs.iter().enumerate() {
      if item.is_none() {
        continue;
      }
      let b = item.cast::<Bits>()?;
      let vp = unsafe { self.arena_comb32.as_mut_ptr().add(i) };
      b.borrow_mut().attach_arena32(vp, vp);
      ptr_to_loc.insert(
        b.as_ptr() as usize,
        ArenaSlot {
          region: ArenaRegion::Comb32,
          idx: i as u32,
        },
      );
      self.arena_attached_bits.push(b.clone().unbind());
    }

    for (i, item) in ff64_objs.iter().enumerate() {
      if item.is_none() {
        continue;
      }
      let b = item.cast::<Bits>()?;
      let vp = unsafe { self.arena_ff64_v.as_mut_ptr().add(i) };
      let np = unsafe { self.arena_ff64_nx.as_mut_ptr().add(i) };
      b.borrow_mut().attach_arena64(vp, np);
      ptr_to_loc.insert(
        b.as_ptr() as usize,
        ArenaSlot {
          region: ArenaRegion::Ff64,
          idx: i as u32,
        },
      );
      self.arena_attached_bits.push(b.clone().unbind());
    }

    for (i, item) in comb64_objs.iter().enumerate() {
      if item.is_none() {
        continue;
      }
      let b = item.cast::<Bits>()?;
      let vp = unsafe { self.arena_comb64.as_mut_ptr().add(i) };
      b.borrow_mut().attach_arena64(vp, vp);
      ptr_to_loc.insert(
        b.as_ptr() as usize,
        ArenaSlot {
          region: ArenaRegion::Comb64,
          idx: i as u32,
        },
      );
      self.arena_attached_bits.push(b.clone().unbind());
    }

    // Populate signal table (`signal_ptrs`, `signal_meta`, `sig_arena`)
    // AFTER attaching arenas so `raw_storage_ptrs()` reflects arena addresses.
    self._signal_objs.clear();
    self.signal_ptrs.clear();
    self.signal_meta.clear();
    self.sig_arena.clear();
    self._signal_objs.reserve(signals.len());
    self.signal_ptrs.reserve(signals.len());
    self.signal_meta.reserve(signals.len());
    self.sig_arena.reserve(signals.len());

    for (slot_i, item) in signals.iter().enumerate() {
      let b = item.cast::<Bits>()?;
      let (val, next, nbits, nwords) = b.borrow_mut().raw_storage_ptrs();
      let loc = ptr_to_loc
        .get(&(b.as_ptr() as usize))
        .copied()
        .unwrap_or(ArenaSlot {
          region: ArenaRegion::Wide,
          idx: slot_i as u32,
        });
      self._signal_objs.push(b.clone().unbind());
      self.signal_ptrs.push(SignalPtrs { val, next });
      self.signal_meta.push(SignalMeta { nbits, nwords });
      self.sig_arena.push(loc);
    }

    Ok(())
  }

  // Compiles arena-backed IR segments (including SIMD RolledLoops) and an
  // optional fused ping-pong `sim_tick_n(N)` kernel in ONE Cranelift module.
  #[cfg(feature = "jit")]
  #[pyo3(signature = (segments, tables, table_is_u32, err_msgs, batch_spec=None))]
  fn compile_arena_steps(
    &mut self,
    segments: &Bound<'_, PyList>,
    tables: &Bound<'_, PyList>,
    table_is_u32: Vec<bool>,
    err_msgs: Vec<String>,
    batch_spec: Option<&Bound<'_, PyTuple>>,
  ) -> PyResult<Vec<usize>> {
    if segments.len() != err_msgs.len() {
      return Err(PyValueError::new_err(
        "segments and err_msgs length mismatch",
      ));
    }

    let parsed_batch_spec = if let Some(bt) = batch_spec {
      let ff_obj = bt.get_item(0)?;
      let comb_obj = bt.get_item(1)?;
      let post_obj = bt.get_item(2)?;
      let pp: bool = bt.get_item(3)?.extract()?;
      let n32: u32 = bt.get_item(4)?.extract()?;
      let n64: u32 = bt.get_item(5)?.extract()?;
      let wslots: Vec<u32> = bt.get_item(6)?.extract()?;
      Some((
        ff_obj.cast_into::<PyList>()?,
        comb_obj.cast_into::<PyList>()?,
        post_obj.cast_into::<PyList>()?,
        pp,
        n32,
        n64,
        wslots,
      ))
    } else {
      None
    };

    let bspec_ref = parsed_batch_spec.as_ref().map(
      |(ff_l, comb_l, post_l, pp, n32, n64, ws)| {
        (ff_l, comb_l, post_l, *pp, *n32, *n64, ws.clone())
      },
    );

    let bundle = compile_arena_bundle(
      &mut self.arena_jit_storage,
      segments,
      tables,
      &table_is_u32,
      &self.signal_meta,
      &self.sig_arena,
      bspec_ref,
    )?;

    self.compiled_batch_fn = bundle.batch_fn;

    let mut step_ids = Vec::with_capacity(bundle.seg_fns.len());
    for (fns, err_msg) in bundle.seg_fns.into_iter().zip(err_msgs) {
      let idx = self.all_steps.len();
      self.all_steps.push(SimStep::NativeArenaFns { fns, err_msg });
      step_ids.push(idx);
    }
    Ok(step_ids)
  }

  #[cfg(feature = "jit")]
  #[pyo3(signature = (init_up_step, tick_ff_up_step, inport_step=None, err_msg="".to_string()))]
  fn set_fast_arena_plan(
    &mut self,
    init_up_step: usize,
    tick_ff_up_step: usize,
    inport_step: Option<usize>,
    err_msg: String,
  ) -> PyResult<()> {
    let init_up = match self.all_steps.get(init_up_step) {
      Some(SimStep::NativeArenaFns { fns, .. }) => fns.clone(),
      _ => {
        return Err(PyValueError::new_err(
          "init_up_step must be NativeArenaFns",
        ))
      }
    };
    let tick_ff_up = match self.all_steps.get(tick_ff_up_step) {
      Some(SimStep::NativeArenaFns { fns, .. }) => fns.clone(),
      _ => {
        return Err(PyValueError::new_err(
          "tick_ff_up_step must be NativeArenaFns",
        ))
      }
    };
    self.fast_arena_plan = Some(FastArenaPlan {
      init_up,
      tick_ff_up,
      batch_fn: self.compiled_batch_fn,
      inport_idx: inport_step,
      err_msg,
    });
    Ok(())
  }

  #[cfg(feature = "jit")]
  fn jit_code_bytes(&self) -> usize {
    self.jit_storage.total_code_bytes + self.arena_jit_storage.total_code_bytes
  }

  //----------------------------------------------------------------------
  // Step Builders (called once during `RustPrepareSimPass`)
  //----------------------------------------------------------------------

  fn make_py_step(&mut self, callable: Py<PyAny>) -> usize {
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::PyCallable(callable));
    idx
  }

  fn make_flip_step(
    &mut self,
    bits_list: &Bound<'_, PyList>,
    py_objs_list: &Bound<'_, PyList>,
  ) -> PyResult<usize> {
    let mut bits = Vec::with_capacity(bits_list.len());
    for item in bits_list.iter() {
      let b = item.cast::<Bits>()?;
      bits.push(b.clone().unbind());
    }
    let mut py_objs = Vec::with_capacity(py_objs_list.len());
    for item in py_objs_list.iter() {
      py_objs.push(item.unbind());
    }
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::FlipAll { bits, py_objs });
    Ok(idx)
  }

  // Builds a `NetCopy` step from a list of 6-tuples:
  // `(src_or_None, src_lo, dst_bits, dst_lo, width, const_or_None)`.
  fn make_net_copy_step(
    &mut self,
    entries: &Bound<'_, PyList>,
  ) -> PyResult<usize> {
    let mut items = Vec::with_capacity(entries.len());
    for entry in entries.iter() {
      let tup = entry.cast::<PyTuple>()?;
      if tup.len() != 6 {
        return Err(PyValueError::new_err(
          "NetCopy entry must be a 6-tuple",
        ));
      }
      let src_obj = tup.get_item(0)?;
      let src_lo: u16 = tup.get_item(1)?.extract()?;
      let dst_obj = tup.get_item(2)?;
      let dst_lo: u16 = tup.get_item(3)?.extract()?;
      let width: u16 = tup.get_item(4)?.extract()?;
      let const_obj = tup.get_item(5)?;

      let dst_b = dst_obj.cast::<Bits>()?;
      let dst_nb = dst_b.borrow().nbits_raw();
      if src_obj.is_none() {
        if width <= 64 {
          let val = Bits::py_int_to_const_u64(&const_obj, width)?;
          items.push(NetCopyItem::ConstU64 {
            dst: dst_b.clone().unbind(),
            dst_lo,
            width,
            val,
          });
        } else {
          let words = Bits::py_int_to_const_words(&const_obj, width)?;
          items.push(NetCopyItem::ConstWide {
            dst: dst_b.clone().unbind(),
            dst_lo,
            width,
            words,
          });
        }
      } else {
        let src_b = src_obj.cast::<Bits>()?;
        let src_nb = src_b.borrow().nbits_raw();
        if src_lo == 0
          && dst_lo == 0
          && width == src_nb
          && width == dst_nb
        {
          items.push(NetCopyItem::CopyWhole {
            src: src_b.clone().unbind(),
            dst: dst_b.clone().unbind(),
          });
        } else {
          items.push(NetCopyItem::CopySlice {
            src: src_b.clone().unbind(),
            src_lo,
            dst: dst_b.clone().unbind(),
            dst_lo,
            width,
          });
        }
      }
    }
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::NetCopy(items));
    Ok(idx)
  }

  // Builds a native `SccLoop` step. `watch_py` items are 4-tuples:
  // `(host, attr_str_or_None, list_idx, has_clone)`.
  fn make_scc_step(
    &mut self,
    steps: Vec<usize>,
    watch_bits_list: &Bound<'_, PyList>,
    watch_py_list: &Bound<'_, PyList>,
    err_msg: String,
  ) -> PyResult<usize> {
    for &s in &steps {
      if s >= self.all_steps.len() {
        return Err(PyIndexError::new_err("Invalid step index in SCC"));
      }
    }
    let mut watch_bits = Vec::with_capacity(watch_bits_list.len());
    let mut total_watch_words = 0usize;
    for item in watch_bits_list.iter() {
      let b = item.cast::<Bits>()?;
      total_watch_words += b.borrow().num_words();
      watch_bits.push(b.clone().unbind());
    }
    let mut watch_py = Vec::with_capacity(watch_py_list.len());
    for entry in watch_py_list.iter() {
      let tup = entry.cast::<PyTuple>()?;
      let host = tup.get_item(0)?.unbind();
      let attr_obj = tup.get_item(1)?;
      let attr = if attr_obj.is_none() {
        None
      } else {
        Some(attr_obj.cast::<PyString>()?.clone().unbind())
      };
      let list_idx: isize = tup.get_item(2)?.extract()?;
      let has_clone: bool = tup.get_item(3)?.extract()?;
      watch_py.push(PyWatchItem { host, attr, list_idx, has_clone });
    }
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::SccLoop {
      steps,
      watch_bits,
      total_watch_words,
      watch_py,
      err_msg,
    });
    Ok(idx)
  }

  // Builds an `InportCheck` step from 5-tuples:
  // `(host, attr_str_or_None, list_idx, expected_obj, err_msg)`.
  fn make_inport_check_step(
    &mut self,
    entries: &Bound<'_, PyList>,
  ) -> PyResult<usize> {
    let mut items = Vec::with_capacity(entries.len());
    for entry in entries.iter() {
      let tup = entry.cast::<PyTuple>()?;
      let host = tup.get_item(0)?.unbind();
      let attr_obj = tup.get_item(1)?;
      let attr = if attr_obj.is_none() {
        None
      } else {
        Some(attr_obj.cast::<PyString>()?.clone().unbind())
      };
      let list_idx: isize = tup.get_item(2)?.extract()?;
      let expected = tup.get_item(3)?.unbind();
      let err_msg: String = tup.get_item(4)?.extract()?;
      items.push(InportCheckItem {
        host,
        attr,
        list_idx,
        expected,
        err_msg,
      });
    }
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::InportCheck(items));
    Ok(idx)
  }

  fn make_advance_cycle_step(&mut self) -> usize {
    let idx = self.all_steps.len();
    self.all_steps.push(SimStep::AdvanceCycle);
    idx
  }

  fn set_schedules(
    &mut self,
    tick_steps: Vec<usize>,
    eval_comb_steps: Vec<usize>,
    update_steps: Vec<usize>,
    ff_steps: Vec<usize>,
  ) -> PyResult<()> {
    let n = self.all_steps.len();
    for list in [&tick_steps, &eval_comb_steps, &update_steps, &ff_steps]
    {
      for &idx in list {
        if idx >= n {
          return Err(PyIndexError::new_err("Step index out of range"));
        }
      }
    }
    self.tick_steps = tick_steps;
    self.eval_comb_steps = eval_comb_steps;
    self.update_steps = update_steps;
    self.ff_steps = ff_steps;

    #[cfg(feature = "jit")]
    {
      self.fast_tick_native = None;
      self.fast_batch_native = None;
      let mut all_native_fns = Vec::new();
      let mut err_msg = String::new();
      let mut adv_count = 0usize;
      let mut inport_idx: Option<usize> = None;
      let mut pure_native = true;
      for &idx in &self.tick_steps {
        match &self.all_steps[idx] {
          SimStep::NativeFns { fns, err_msg: em } => {
            all_native_fns.extend_from_slice(fns);
            if err_msg.is_empty() && !em.is_empty() {
              err_msg = em.clone();
            }
          }
          SimStep::AdvanceCycle => adv_count += 1,
          SimStep::InportCheck(_) if inport_idx.is_none() => {
            inport_idx = Some(idx);
          }
          _ => {
            pure_native = false;
            break;
          }
        }
      }
      if pure_native && adv_count == 1 && !all_native_fns.is_empty() {
        self.fast_tick_native = Some(FastTickPlan {
          fns: all_native_fns,
          inport_idx,
          err_msg: err_msg.clone(),
        });

        // When `update_steps` and `ff_steps` are also pure native,
        // `sim_tick_n(n)` runs `init_up` once and then loops `n` times
        // over `[ff_only, up]` without redundant back-to-back updates.
        let mut up_fns = Vec::new();
        let mut up_ok = !self.update_steps.is_empty();
        for &idx in &self.update_steps {
          match &self.all_steps[idx] {
            SimStep::NativeFns { fns, .. } => {
              up_fns.extend_from_slice(fns)
            }
            _ => {
              up_ok = false;
              break;
            }
          }
        }
        let mut ff_up_fns = Vec::new();
        let mut ff_ok = !self.ff_steps.is_empty();
        for &idx in &self.ff_steps {
          match &self.all_steps[idx] {
            SimStep::NativeFns { fns, .. } => {
              ff_up_fns.extend_from_slice(fns)
            }
            SimStep::AdvanceCycle => {}
            _ => {
              ff_ok = false;
              break;
            }
          }
        }
        if up_ok && ff_ok && !up_fns.is_empty() && !ff_up_fns.is_empty() {
          ff_up_fns.extend_from_slice(&up_fns);
          self.fast_batch_native = Some(FastBatchPlan {
            init_up: up_fns,
            ff_up: ff_up_fns,
            inport_idx,
            err_msg,
          });
        }
      }
    }
    Ok(())
  }

  //----------------------------------------------------------------------
  // Simulation Execution Entrypoints
  //----------------------------------------------------------------------

  fn run_tick(&self, py: Python<'_>) -> PyResult<()> {
    #[cfg(feature = "jit")]
    if let Some(plan) = &self.fast_arena_plan {
      let f32_i = self.arena_ff32_v.as_mut_ptr();
      let f32_o = self.arena_ff32_nx.as_mut_ptr();
      let c32 = self.arena_comb32.as_mut_ptr();
      let f64_i = self.arena_ff64_v.as_mut_ptr();
      let f64_o = self.arena_ff64_nx.as_mut_ptr();
      let c64 = self.arena_comb64.as_mut_ptr();
      let ptrs = self.signal_ptrs.as_ptr();
      let meta = self.signal_meta.as_ptr();

      let cur_ep = py_write_epoch();
      let dirty = !self.comb_clean.load(Ordering::Relaxed)
        || cur_ep != self.last_sim_epoch.load(Ordering::Relaxed);
      if dirty {
        for &f in &plan.init_up {
          if unsafe {
            f(f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta)
          } != 0
          {
            let msg = if plan.err_msg.is_empty() {
              "Combinational loop detected at runtime after 100 iters!"
            } else {
              plan.err_msg.as_str()
            };
            let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
            return Err(PyErr::from_value(exc));
          }
        }
      }

      // Invalidate `comb_clean` before committing FF updates so an exception
      // during post-edge combinational evaluation cannot leave it stale.
      self.comb_clean.store(false, Ordering::Relaxed);
      for &f in &plan.tick_ff_up {
        if unsafe {
          f(f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta)
        } != 0
        {
          let msg = if plan.err_msg.is_empty() {
            "Combinational loop detected at runtime after 100 iters!"
          } else {
            plan.err_msg.as_str()
          };
          let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
          return Err(PyErr::from_value(exc));
        }
      }

      if let Some(ip_idx) = plan.inport_idx {
        self.exec_step(py, &self.all_steps[ip_idx])?;
      }
      self.comb_clean.store(true, Ordering::Relaxed);
      self
        .last_sim_epoch
        .store(py_write_epoch(), Ordering::Relaxed);
      let prev = self.simulated_cycles.load(Ordering::Relaxed);
      self.simulated_cycles.store(prev + 1, Ordering::Relaxed);
      return Ok(());
    }
    #[cfg(feature = "jit")]
    if let Some(plan) = &self.fast_tick_native {
      let ptrs = self.signal_ptrs.as_ptr();
      let meta = self.signal_meta.as_ptr();
      for &f in &plan.fns {
        // SAFETY: `f` is owned by `self.jit_storage`; `ptrs`/`meta` point
        // to live `Bits` owned by `self._signal_objs` under the GIL.
        let rc = unsafe { f(ptrs, meta) };
        if rc != 0 {
          let msg = if plan.err_msg.is_empty() {
            "Combinational loop detected at runtime after 100 iters!"
          } else {
            plan.err_msg.as_str()
          };
          let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
          return Err(PyErr::from_value(exc));
        }
      }
      if let Some(ip_idx) = plan.inport_idx {
        self.exec_step(py, &self.all_steps[ip_idx])?;
      }
      let prev = self.simulated_cycles.load(Ordering::Relaxed);
      self.simulated_cycles.store(prev + 1, Ordering::Relaxed);
      return Ok(());
    }
    self.exec_step_list(py, &self.tick_steps)
  }

  fn run_tick_n(&self, py: Python<'_>, n: usize) -> PyResult<()> {
    if n == 0 {
      return Ok(());
    }
    #[cfg(feature = "jit")]
    if let Some(plan) = &self.fast_arena_plan {
      if let Some(ip_idx) = plan.inport_idx {
        self.exec_step(py, &self.all_steps[ip_idx])?;
      }
      let f32_i = self.arena_ff32_v.as_mut_ptr();
      let f32_o = self.arena_ff32_nx.as_mut_ptr();
      let c32 = self.arena_comb32.as_mut_ptr();
      let f64_i = self.arena_ff64_v.as_mut_ptr();
      let f64_o = self.arena_ff64_nx.as_mut_ptr();
      let c64 = self.arena_comb64.as_mut_ptr();
      let ptrs = self.signal_ptrs.as_ptr();
      let meta = self.signal_meta.as_ptr();

      let cur_ep = py_write_epoch();
      let dirty = !self.comb_clean.load(Ordering::Relaxed)
        || cur_ep != self.last_sim_epoch.load(Ordering::Relaxed);
      if dirty {
        for &f in &plan.init_up {
          if unsafe {
            f(f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta)
          } != 0
          {
            let msg = if plan.err_msg.is_empty() {
              "Combinational loop detected at runtime after 100 iters!"
            } else {
              plan.err_msg.as_str()
            };
            let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
            return Err(PyErr::from_value(exc));
          }
        }
      }

      if let Some(batch_fn) = plan.batch_fn {
        // Invalidate `comb_clean` before committing FF updates so a mid-batch
        // combinational loop exception cannot leave `comb_clean` stale.
        self.comb_clean.store(false, Ordering::Relaxed);
        let rc = unsafe {
          batch_fn(
            n as u64, f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta,
          )
        };
        if rc != 0 {
          let msg = if plan.err_msg.is_empty() {
            "Combinational loop detected at runtime after 100 iters!"
          } else {
            plan.err_msg.as_str()
          };
          let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
          return Err(PyErr::from_value(exc));
        }
      } else {
        for _ in 0..n {
          // Invalidate `comb_clean` before committing FF updates so an exception
      // during post-edge combinational evaluation cannot leave it stale.
      self.comb_clean.store(false, Ordering::Relaxed);
      for &f in &plan.tick_ff_up {
            if unsafe {
              f(f32_i, f32_o, c32, f64_i, f64_o, c64, ptrs, meta)
            } != 0
            {
              let msg = if plan.err_msg.is_empty() {
                "Combinational loop detected at runtime after 100 iters!"
              } else {
                plan.err_msg.as_str()
              };
              let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
              return Err(PyErr::from_value(exc));
            }
          }
        }
      }

      self.comb_clean.store(true, Ordering::Relaxed);
      self
        .last_sim_epoch
        .store(py_write_epoch(), Ordering::Relaxed);
      let prev = self.simulated_cycles.load(Ordering::Relaxed);
      self.simulated_cycles.store(prev + n as u64, Ordering::Relaxed);
      return Ok(());
    }
    #[cfg(feature = "jit")]
    if let Some(plan) = &self.fast_batch_native {
      if let Some(ip_idx) = plan.inport_idx {
        self.exec_step(py, &self.all_steps[ip_idx])?;
      }
      let ptrs = self.signal_ptrs.as_ptr();
      let meta = self.signal_meta.as_ptr();
      let make_err = |py: Python<'_>| -> PyResult<()> {
        let msg = if plan.err_msg.is_empty() {
          "Combinational loop detected at runtime after 100 iters!"
        } else {
          plan.err_msg.as_str()
        };
        let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
        Err(PyErr::from_value(exc))
      };
      for &f in &plan.init_up {
        // SAFETY: `f` is owned by `self.jit_storage`; `ptrs`/`meta` point
        // to live `Bits` owned by `self._signal_objs` under the GIL.
        if unsafe { f(ptrs, meta) } != 0 {
          return make_err(py);
        }
      }
      for i in 0..n {
        for &f in &plan.ff_up {
          // SAFETY: `f` is owned by `self.jit_storage`; `ptrs`/`meta`
          // point to live `Bits` owned by `self._signal_objs`.
          if unsafe { f(ptrs, meta) } != 0 {
            let prev = self.simulated_cycles.load(Ordering::Relaxed);
            self
              .simulated_cycles
              .store(prev + i as u64, Ordering::Relaxed);
            return make_err(py);
          }
        }
      }
      let prev = self.simulated_cycles.load(Ordering::Relaxed);
      self.simulated_cycles.store(prev + n as u64, Ordering::Relaxed);
      return Ok(());
    }
    #[cfg(feature = "jit")]
    if let Some(plan) = &self.fast_tick_native {
      if let Some(ip_idx) = plan.inport_idx {
        self.exec_step(py, &self.all_steps[ip_idx])?;
      }
      let ptrs = self.signal_ptrs.as_ptr();
      let meta = self.signal_meta.as_ptr();
      for i in 0..n {
        for &f in &plan.fns {
          // SAFETY: `f` is owned by `self.jit_storage`; `ptrs`/`meta`
          // point to live `Bits` owned by `self._signal_objs`.
          let rc = unsafe { f(ptrs, meta) };
          if rc != 0 {
            let prev = self.simulated_cycles.load(Ordering::Relaxed);
            self
              .simulated_cycles
              .store(prev + i as u64, Ordering::Relaxed);
            let msg = if plan.err_msg.is_empty() {
              "Combinational loop detected at runtime after 100 iters!"
            } else {
              plan.err_msg.as_str()
            };
            let exc = self.cyclic_error_cls.bind(py).call1((msg,))?;
            return Err(PyErr::from_value(exc));
          }
        }
      }
      let prev = self.simulated_cycles.load(Ordering::Relaxed);
      self.simulated_cycles.store(prev + n as u64, Ordering::Relaxed);
      return Ok(());
    }
    for _ in 0..n {
      self.exec_step_list(py, &self.tick_steps)?;
    }
    Ok(())
  }

  fn run_eval_comb(&self, py: Python<'_>) -> PyResult<()> {
    self.exec_step_list(py, &self.eval_comb_steps)?;
    self.comb_clean.store(true, Ordering::Relaxed);
    self
      .last_sim_epoch
      .store(py_write_epoch(), Ordering::Relaxed);
    Ok(())
  }

  fn run_update(&self, py: Python<'_>) -> PyResult<()> {
    self.exec_step_list(py, &self.update_steps)?;
    self.comb_clean.store(true, Ordering::Relaxed);
    self
      .last_sim_epoch
      .store(py_write_epoch(), Ordering::Relaxed);
    Ok(())
  }

  fn run_ff(&self, py: Python<'_>) -> PyResult<()> {
    self.comb_clean.store(false, Ordering::Relaxed);
    self.exec_step_list(py, &self.ff_steps)
  }

  fn cycle_count(&self) -> u64 {
    self.simulated_cycles.load(Ordering::Relaxed)
  }

  fn set_cycle_count(&self, n: u64) {
    self.simulated_cycles.store(n, Ordering::Relaxed);
  }
}
