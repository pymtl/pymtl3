//========================================================================
// lib.rs
//========================================================================
// Root entrypoint for the optional `pymtl3._rust` native Python extension
// compiled via PyO3.
//
// In PyO3, all Rust code that shares internal types (`Bits`, Kosaraju
// scheduler, zero-JIT `RustSimEngine`, and the optional Cranelift JIT
// compiler in `jit.rs`) lives in one crate and compiles into a single
// shared library (`pymtl3/_rust.abi3.so`). Python modules import only
// the symbols they need and transparently fall back to pure Python when
// `_rust` is absent or `PYMTL_BITS=1` is set.
//
// Build features (see `Cargo.toml`):
// - `abi3` (default): Universal CPython 3.9+ Limited API binary.
// - `jit`  (default): In-process Cranelift JIT (`RustCompiledPassGroup`).
//                     Disable via `PYMTL_NO_JIT=1` for a lightweight
//                     zero-JIT extension (`RustSimPassGroup` + `Bits`).
//
// Author : Yanghui Ou
//   Date : Dec 10, 2026; Dec 11, 2026

mod bits;
#[cfg(feature = "jit")]
mod jit;
#[cfg(feature = "jit")]
mod jit_arena;
mod scheduler;
mod sim_engine;

use pyo3::prelude::*;

#[pyfunction]
fn has_jit() -> bool {
  cfg!(feature = "jit")
}

//------------------------------------------------------------------------
// _rust (Python Module Entrypoint)
//------------------------------------------------------------------------
// `#[pymodule]` generates CPython's `PyInit__rust` hook. The function
// name MUST match `[lib] name = "_rust"` in `Cargo.toml`.
//
// Rust/PyO3 notes for non-Rust readers:
// - `Bound<'_, PyModule>`: a GIL-bound handle to the Python module object
//   being initialized (automatically reference-counted).
// - `PyResult<()>`: returns `Ok(())` on success or `Err(PyErr)` on error;
//   the trailing `?` operator propagates any Python exception upward.
// - `wrap_pyfunction!(path, m)`: wraps a `#[pyfunction]` Rust function so
//   it can be registered onto module `m`.

#[pymodule]
#[rustfmt::skip]
fn _rust(m: &Bound<'_, PyModule>) -> PyResult<()> {
  m.add_class::<bits::Bits>()?;
  m.add_class::<sim_engine::RustSimEngine>()?;
  m.add_function(wrap_pyfunction!(bits::concat,               m)?)?;
  m.add_function(wrap_pyfunction!(bits::zext,                 m)?)?;
  m.add_function(wrap_pyfunction!(bits::sext,                 m)?)?;
  m.add_function(wrap_pyfunction!(bits::trunc,                m)?)?;
  m.add_function(wrap_pyfunction!(bits::reduce_and,           m)?)?;
  m.add_function(wrap_pyfunction!(bits::reduce_or,            m)?)?;
  m.add_function(wrap_pyfunction!(bits::reduce_xor,           m)?)?;
  m.add_function(wrap_pyfunction!(bits::read_bytearray_bits,  m)?)?;
  m.add_function(wrap_pyfunction!(bits::write_bytearray_bits, m)?)?;
  m.add_function(wrap_pyfunction!(scheduler::schedule_sccs,   m)?)?;
  m.add_function(wrap_pyfunction!(has_jit,                    m)?)?;
  Ok(())
}
