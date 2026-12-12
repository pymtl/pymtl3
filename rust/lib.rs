//========================================================================
// lib.rs
//========================================================================
// Root entrypoint for the optional `pymtl3._rust` native Python extension
// compiled via PyO3.
//
// Author : Yanghui Ou
//   Date : Dec 10, 2026

use pyo3::prelude::*;

#[pymodule]
fn _rust(_m: &Bound<'_, PyModule>) -> PyResult<()> {
  Ok(())
}
