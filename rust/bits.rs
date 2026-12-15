//========================================================================
// bits.rs
//========================================================================
// Fixed-bitwidth `Bits` data type (1..1023 bits), multi-limb arithmetic,
// helper functions (`concat`, `zext`, `sext`, `trunc`, `reduce_*`), and
// fast bytearray helpers exposed to Python as `pymtl3._rust`.
//
// Designed for 100% functional parity with `PythonBits.py` and
// `helpers.py` while accelerating common hardware widths (<= 64 bits)
// with zero heap allocation and wide vectors (65..=1023 bits) with pure
// Rust limb arithmetic (zero external crate dependencies beyond `pyo3`).
//
//------------------------------------------------------------------------
// Reader's Guide (for Python / C++ Hardware Engineers)
//------------------------------------------------------------------------
// Memory representation:
//   - `Bits` holds a tagged union (`enum BitsInner`, strictly 24 bytes):
//     * `Narrow` (1..=64 bits): stores `val` and `next` inline as `u64`
//       with ZERO heap allocation.
//     * `Wide` (65..=1023 bits): heap-allocates a `Box<WideData>` holding
//       fixed-size little-endian `u64` limb arrays (`limbs[0]` = bits
//       0..63, `limbs[1]` = bits 64..127, max 16 limbs for 1023 bits).
//   - Key invariant: unused bits above `nbits - 1` are ALWAYS masked to 0
//     in both `Narrow` and `Wide` representations.
//
// Quick Rust / PyO3 glossary:
//   - `'py` / `Python<'py>`: compile-time lifetime token proving the
//     Python GIL is held (zero runtime cost).
//   - `Bound<'py, T>`: GIL-bound handle to a Python object of type `T`
//     (similar to `PyObject*` with automatic reference counting).
//   - `PyResult<T>` & `?`: `Result<T, PyErr>`; appending `?` returns
//     early and raises the Python exception if an operation fails.
//   - `Option<T>`: either `Some(value)` or `None` (replaces null ptrs).
//   - `Box<[u64]>`: heap-allocated fixed-length array (like `u64[]` with
//     length, freed automatically when dropped).
//   - `cast::<T>()` vs `extract::<T>()`: `cast` is a fast C type pointer
//     check that never allocates a Python error on mismatch; we try
//     `cast::<Bits>()` and `cast::<PyInt>()` first on every hot path.
//   - `slf: &Bound<'_, Self>` + `borrow()` / `borrow_mut()`: PyO3 tracks
//     borrows at runtime (like `RefCell`). Mutating methods (`@=`, `<<=`,
//     `__setitem__`) extract/validate RHS *before* calling `borrow_mut()`
//     so self-aliasing (`b @= b`, `b <<= b`, `b[:] = b`) never panics.
//
// Author : Yanghui Ou, Moyang Wang
//   Date : Dec 10, 2026; Dec 11, 2026; Dec 15, 2026

use std::cmp::Ordering;
use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};

// Monotonic write epoch bumped whenever Python code mutates any `Bits`
// value (`@=`, `<<=`, slice assignment, `_flip`). Used by `RustSimEngine`
// for Sound Epoch-Tracked Dirty-Inport Gating on pure-RTL `sim_tick()`.
static PY_WRITE_EPOCH: AtomicU64 = AtomicU64::new(1);

#[inline(always)]
pub(crate) fn bump_py_write_epoch() {
  PY_WRITE_EPOCH.fetch_add(1, AtomicOrdering::Relaxed);
}

#[inline(always)]
pub(crate) fn py_write_epoch() -> u64 {
  PY_WRITE_EPOCH.load(AtomicOrdering::Relaxed)
}

use pyo3::basic::CompareOp;
use pyo3::exceptions::{
  PyAssertionError, PyIndexError, PyTypeError, PyValueError,
  PyZeroDivisionError,
};
use pyo3::prelude::*;
use pyo3::types::{
  IntoPyDict, PyAny, PyByteArray, PyBytes, PyInt, PySlice, PyTuple,
  PyType,
};

#[rustfmt::skip]
pub const MAX_NBITS : u16   = 1023; // PyMTL3 upper bound (< 1024)
#[rustfmt::skip]
pub(crate) const MAX_LIMBS : usize = 16; // ceil(1023 / 64) == 16 limbs

// Heap-allocated fixed-length array of little-endian 64-bit limbs.
type WideLimbs = Box<[u64]>;

//------------------------------------------------------------------------
// Narrow (1..=64-bit) Bitmask & Range Helpers
//------------------------------------------------------------------------

// Returns a 64-bit mask with the lowest `nbits` bits set to 1.
// Guarding `nbits >= 64` avoids undefined shift overflow (`1u64 << 64`).
#[inline(always)]
pub fn mask64(nbits: u16) -> u64 {
  debug_assert!((1..=64).contains(&nbits));
  if nbits >= 64 {
    u64::MAX
  } else {
    (1u64 << nbits) - 1
  }
}

// Minimum signed integer accepted by `Bits(nbits, v)`, `@=`, and `<<=`.
// Matches `PythonBits._lower`: `Bits1` accepts -1; `BitsN` accepts
// -(2^(N-1)). Uses `i128` so `nbits == 64` never overflows.
#[inline(always)]
fn lower_i128(nbits: u16) -> i128 {
  if nbits == 1 {
    -1
  } else {
    -(1i128 << (nbits - 1))
  }
}

// Maximum unsigned integer accepted by `Bits(nbits, v)` and operators:
// (2^nbits) - 1. Uses `i128` so `1 << 64` fits without overflow.
#[inline(always)]
fn upper_i128(nbits: u16) -> i128 {
  (1i128 << nbits) - 1
}

// Number of 64-bit words (limbs) needed to hold `nbits` bits.
#[inline(always)]
fn num_limbs(nbits: u16) -> usize {
  (nbits as usize).div_ceil(64)
}

// Clears any unused high bits in the top limb so the canonical invariant
// (bits >= `nbits` are always 0) holds after every wide operation.
#[inline(always)]
fn mask_wide(limbs: &mut [u64], nbits: u16) {
  let rem = nbits % 64;
  if rem != 0 {
    if let Some(last) = limbs.last_mut() {
      *last &= (1u64 << rem) - 1;
    }
  }
}

//------------------------------------------------------------------------
// Multi-Limb Arithmetic & Bit Operations (65..=1023 bits, <= 16 limbs)
//------------------------------------------------------------------------
// All multi-limb slices use little-endian word order (`a[0]` holds bits
// 0..63) and assume unused bits above `nbits - 1` are zero.

#[inline]
fn wide_is_zero(a: &[u64]) -> bool {
  a.iter().all(|&w| w == 0)
}

// True iff every bit in `0..nbits` is 1 (used by `reduce_and`).
#[inline]
fn wide_is_all_ones(a: &[u64], nbits: u16) -> bool {
  let last_idx = a.len() - 1;
  if a[..last_idx].iter().any(|&w| w != u64::MAX) {
    return false;
  }
  let rem = nbits % 64;
  let top_mask = if rem == 0 { u64::MAX } else { (1u64 << rem) - 1 };
  a[last_idx] == top_mask
}

// Returns the MSB (`bit nbits - 1`) for two's-complement sign checks.
#[inline]
fn wide_sign_bit(a: &[u64], nbits: u16) -> bool {
  let bit = (nbits as usize) - 1;
  ((a[bit / 64] >> (bit % 64)) & 1) != 0
}

// Unsigned lexicographical comparison from most-significant limb down.
#[inline]
fn wide_cmp(a: &[u64], b: &[u64]) -> Ordering {
  debug_assert_eq!(a.len(), b.len());
  for i in (0..a.len()).rev() {
    match a[i].cmp(&b[i]) {
      Ordering::Equal => continue,
      ord => return ord,
    }
  }
  Ordering::Equal
}

// Ripple-carry addition `(a + b) mod 2^nbits` using `u128` for carry-out.
fn wide_add(a: &[u64], b: &[u64], nbits: u16) -> Box<[u64]> {
  let k = a.len();
  let mut out = vec![0u64; k].into_boxed_slice();
  let mut carry = 0u128;
  for i in 0..k {
    let s = (a[i] as u128) + (b[i] as u128) + carry;
    out[i] = s as u64;
    carry = s >> 64;
  }
  mask_wide(&mut out, nbits);
  out
}

// Ripple-borrow subtraction `(a - b) mod 2^nbits`.
fn wide_sub(a: &[u64], b: &[u64], nbits: u16) -> Box<[u64]> {
  let k = a.len();
  let mut out = vec![0u64; k].into_boxed_slice();
  let mut borrow = 0u64;
  for i in 0..k {
    let (d1, b1) = a[i].overflowing_sub(b[i]);
    let (d2, b2) = d1.overflowing_sub(borrow);
    out[i] = d2;
    borrow = (b1 || b2) as u64;
  }
  mask_wide(&mut out, nbits);
  out
}

// Schoolbook truncated multiplication `(a * b) mod 2^nbits`.
// Since we only need the low `k` limbs, products with `i + j >= k` are
// skipped (`<= 136` multiply-adds even at 1023 bits).
fn wide_mul(a: &[u64], b: &[u64], nbits: u16) -> Box<[u64]> {
  let k = a.len();
  let mut out = vec![0u64; k].into_boxed_slice();
  for i in 0..k {
    if a[i] == 0 {
      continue;
    }
    let ai = a[i] as u128;
    let mut carry = 0u128;
    for j in 0..(k - i) {
      let prod = ai * (b[j] as u128) + (out[i + j] as u128) + carry;
      out[i + j] = prod as u64;
      carry = prod >> 64;
    }
  }
  mask_wide(&mut out, nbits);
  out
}

//------------------------------------------------------------------------
// wide_div_rem
//------------------------------------------------------------------------
// Unsigned multi-limb division returning `Some((quotient, remainder))`,
// or `None` if divisor `b` is zero.
//
// Algorithm:
// 1. If `b` fits in 1 limb (`b < 2^64`), run an O(k) `u128` loop.
// 2. Otherwise run Knuth Algorithm D (TAOCP Vol. 2 / Hacker's Delight)
//    in base 2^32 using stack-allocated `[u32; 33]` buffers (zero heap
//    allocation inside the loop). Base 2^32 lets every two-digit trial
//    division fit comfortably in a single `u64`.

fn wide_div_rem(a: &[u64], b: &[u64]) -> Option<(WideLimbs, WideLimbs)> {
  let k = a.len();
  debug_assert_eq!(k, b.len());
  debug_assert!(k <= MAX_LIMBS);

  let mut b_top = k;
  while b_top > 0 && b[b_top - 1] == 0 {
    b_top -= 1;
  }
  if b_top == 0 {
    return None;
  }

  // Fast path: divisor fits in a single u64 limb (`rem < d` guarantees
  // `(rem << 64) | a[i]` never overflows `u128`).
  if b_top == 1 {
    let d = b[0] as u128;
    let mut q = vec![0u64; k].into_boxed_slice();
    let mut rem = 0u128;
    for i in (0..k).rev() {
      let cur = (rem << 64) | (a[i] as u128);
      q[i] = (cur / d) as u64;
      rem = cur % d;
    }
    let mut r = vec![0u64; k].into_boxed_slice();
    r[0] = rem as u64;
    return Some((q, r));
  }

  if wide_is_zero(a) {
    return Some((
      vec![0u64; k].into_boxed_slice(),
      vec![0u64; k].into_boxed_slice(),
    ));
  }

  if wide_cmp(a, b) == Ordering::Less {
    let q = vec![0u64; k].into_boxed_slice();
    let r = a.to_vec().into_boxed_slice();
    return Some((q, r));
  }

  // Unpack little-endian u64 limbs into base-2^32 digits and strip
  // leading zero digits. Because `b_top >= 2` and `a >= b`, we are
  // guaranteed `n >= 3` and `m >= n`.

  let mut u = [0u32; MAX_LIMBS * 2 + 1];
  let mut v = [0u32; MAX_LIMBS * 2];
  for i in 0..k {
    u[2 * i] = a[i] as u32;
    u[2 * i + 1] = (a[i] >> 32) as u32;
    v[2 * i] = b[i] as u32;
    v[2 * i + 1] = (b[i] >> 32) as u32;
  }
  let mut m = k * 2;
  while m > 0 && u[m - 1] == 0 {
    m -= 1;
  }
  let mut n = k * 2;
  while n > 0 && v[n - 1] == 0 {
    n -= 1;
  }

  // Step D1 (Normalize): shift `u` and `v` left so the MSB of `vn[n-1]`
  // is 1 (`vn[n-1] >= 2^31`). This ensures trial quotient `qhat` is at
  // most 2 above the true quotient digit.

  let shift = v[n - 1].leading_zeros();
  let mut vn = [0u32; MAX_LIMBS * 2];
  let mut un = [0u32; MAX_LIMBS * 2 + 1];
  if shift == 0 {
    vn[..n].copy_from_slice(&v[..n]);
    un[..m].copy_from_slice(&u[..m]);
  } else {
    let rshift = 32 - shift;
    for i in (1..n).rev() {
      vn[i] = (v[i] << shift) | (v[i - 1] >> rshift);
    }
    vn[0] = v[0] << shift;

    un[m] = u[m - 1] >> rshift;
    for i in (1..m).rev() {
      un[i] = (u[i] << shift) | (u[i - 1] >> rshift);
    }
    un[0] = u[0] << shift;
  }

  let mut q32 = [0u32; MAX_LIMBS * 2];
  let vn1 = vn[n - 1] as u64;
  let vn2 = vn[n - 2] as u64;

  // Steps D2..D7: compute one base-2^32 quotient digit per iteration.
  for j in (0..=(m - n)).rev() {
    // D3: Estimate trial quotient `qhat` from top two digits of `un`.
    let num = ((un[j + n] as u64) << 32) | (un[j + n - 1] as u64);
    let mut qhat = num / vn1;
    let mut rhat = num % vn1;
    while qhat >= (1u64 << 32)
      || qhat * vn2 > (rhat << 32) + (un[j + n - 2] as u64)
    {
      qhat -= 1;
      rhat += vn1;
      if rhat >= (1u64 << 32) {
        break;
      }
    }

    // D4: Multiply and subtract `un[j..=j+n] -= qhat * vn[0..n]`.
    // Using two's-complement arithmetic shift `t >> 32` keeps `t_lo` in
    // `0..2^32` and propagates the exact signed borrow to the next digit.
    let mut borrow: i64 = 0;
    for i in 0..n {
      let p = qhat * (vn[i] as u64);
      let t = (un[j + i] as i64) - (p as u32 as i64) - borrow;
      un[j + i] = t as u32;
      borrow = ((p >> 32) as i64) - (t >> 32);
    }
    let t = (un[j + n] as i64) - borrow;
    un[j + n] = t as u32;

    // D6: Rare (~2 / 2^32) add-back if `qhat` was still 1 too large.
    if t < 0 {
      qhat -= 1;
      let mut carry: u64 = 0;
      for i in 0..n {
        let s = (un[j + i] as u64) + (vn[i] as u64) + carry;
        un[j + i] = s as u32;
        carry = s >> 32;
      }
      un[j + n] = un[j + n].wrapping_add(carry as u32);
    }
    q32[j] = qhat as u32;
  }

  // Step D8 (Unnormalize): shift remainder back right by `shift`.
  let mut r32 = [0u32; MAX_LIMBS * 2];
  if shift == 0 {
    r32[..n].copy_from_slice(&un[..n]);
  } else {
    let lshift = 32 - shift;
    for i in 0..(n - 1) {
      r32[i] = (un[i] >> shift) | (un[i + 1] << lshift);
    }
    r32[n - 1] = un[n - 1] >> shift;
  }

  // Repack base-2^32 digits back into little-endian u64 limbs.
  let mut q = vec![0u64; k].into_boxed_slice();
  let mut r = vec![0u64; k].into_boxed_slice();
  for i in 0..k {
    q[i] = (q32[2 * i] as u64) | ((q32[2 * i + 1] as u64) << 32);
    r[i] = (r32[2 * i] as u64) | ((r32[2 * i + 1] as u64) << 32);
  }
  Some((q, r))
}

//------------------------------------------------------------------------
// Multi-Limb Shifts & Bit-Slice Operations
//------------------------------------------------------------------------

// Logical left shift `(a << shift) mod 2^nbits`. Shifts >= `nbits` return
// zero immediately (matching `PythonBits.__lshift__`).
fn wide_shl(a: &[u64], shift: usize, nbits: u16) -> Box<[u64]> {
  let k = a.len();
  let mut out = vec![0u64; k].into_boxed_slice();
  if shift >= nbits as usize {
    return out;
  }
  let word_sh = shift / 64;
  let bit_sh = shift % 64;
  if bit_sh == 0 {
    out[word_sh..k].copy_from_slice(&a[..(k - word_sh)]);
  } else {
    for i in word_sh..k {
      let lo = a[i - word_sh] << bit_sh;
      let hi =
        if i > word_sh { a[i - word_sh - 1] >> (64 - bit_sh) } else { 0 };
      out[i] = lo | hi;
    }
  }
  mask_wide(&mut out, nbits);
  out
}

// Logical right shift `a >> shift`. Shifts >= `nbits` return zero.
fn wide_shr(a: &[u64], shift: usize, nbits: u16) -> Box<[u64]> {
  let k = a.len();
  let mut out = vec![0u64; k].into_boxed_slice();
  if shift >= nbits as usize {
    return out;
  }
  let word_sh = shift / 64;
  let bit_sh = shift % 64;
  if bit_sh == 0 {
    out[..(k - word_sh)].copy_from_slice(&a[word_sh..k]);
  } else {
    for i in 0..(k - word_sh) {
      let lo = a[i + word_sh] >> bit_sh;
      let hi = if i + word_sh + 1 < k {
        a[i + word_sh + 1] << (64 - bit_sh)
      } else {
        0
      };
      out[i] = lo | hi;
    }
  }
  out
}

// Extracts bits `[start .. start + width)` from wide `limbs`, returning a
// `Narrow` `Bits` if `width <= 64` or a `Wide` `Bits` if `width > 64`.
fn wide_get_slice(limbs: &[u64], start: usize, width: u16) -> Bits {
  let word_off = start / 64;
  let bit_off = start % 64;
  if width <= 64 {
    let lo = limbs[word_off] >> bit_off;
    let hi = if bit_off != 0 && word_off + 1 < limbs.len() {
      limbs[word_off + 1] << (64 - bit_off)
    } else {
      0
    };
    Bits::from_u64_unchecked(width, lo | hi)
  } else {
    let out_k = num_limbs(width);
    let mut out = vec![0u64; out_k].into_boxed_slice();
    for (i, slot) in out.iter_mut().enumerate() {
      let src_idx = word_off + i;
      let lo =
        if src_idx < limbs.len() { limbs[src_idx] >> bit_off } else { 0 };
      let hi = if bit_off != 0 && src_idx + 1 < limbs.len() {
        limbs[src_idx + 1] << (64 - bit_off)
      } else {
        0
      };
      *slot = lo | hi;
    }
    mask_wide(&mut out, width);
    Bits::from_wide_unchecked(width, out)
  }
}

// Replaces bits `[start .. start + width)` in `dst` with `src` (whose
// bits >= `width` are already masked to 0): first clears the destination
// bit window, then ORs in `src` shifted left by `start`.
fn wide_set_slice(
  dst: &mut [u64],
  start: usize,
  width: u16,
  src: &[u64],
) {
  let end = start + (width as usize);
  let first_w = start / 64;
  let last_w = (end - 1) / 64;
  let first_bit = start % 64;
  let last_bit = end % 64;

  // Step 1: clear bits `[start .. end)` in `dst`.
  if first_w == last_w {
    let m = mask64(width) << first_bit;
    dst[first_w] &= !m;
  } else {
    dst[first_w] &= !(u64::MAX << first_bit);
    for w in &mut dst[(first_w + 1)..last_w] {
      *w = 0;
    }
    let top_mask =
      if last_bit == 0 { u64::MAX } else { (1u64 << last_bit) - 1 };
    dst[last_w] &= !top_mask;
  }

  // Step 2: OR in `src` shifted left by `start`.
  wide_or_shifted(dst, start, src);
}

// ORs `src` into `dst` starting at bit offset `start` (used by both
// `wide_set_slice` and `concat` on zero-initialized output limbs).
#[inline]
fn wide_or_shifted(dst: &mut [u64], start: usize, src: &[u64]) {
  let word_off = start / 64;
  let bit_off = start % 64;
  for (i, &w) in src.iter().enumerate() {
    if word_off + i < dst.len() {
      dst[word_off + i] |= w << bit_off;
    }
    if bit_off != 0 && word_off + i + 1 < dst.len() {
      dst[word_off + i + 1] |= w >> (64 - bit_off);
    }
  }
}

//------------------------------------------------------------------------
// Pure-Rust Formatting & Python `int` Conversion for Wide Bits
//------------------------------------------------------------------------

// Formats `limbs` as zero-padded lowercase hex (`ceil(nbits / 4)` chars).
// Because 4 divides 64, no hex nibble ever straddles two `u64` limbs.
fn wide_format_hex(limbs: &[u64], nbits: u16) -> String {
  const HEX: &[u8; 16] = b"0123456789abcdef";
  let digits = ((nbits as usize) - 1) / 4 + 1;
  let mut s = String::with_capacity(digits);
  for d in (0..digits).rev() {
    let bit = d * 4;
    let w = bit / 64;
    let o = bit % 64;
    let nib =
      if w < limbs.len() { ((limbs[w] >> o) & 0xF) as usize } else { 0 };
    s.push(HEX[nib] as char);
  }
  s
}

// Formats `limbs` as `"0o..."` (`ceil(nbits / 3)` digits).
// Because 3 does not divide 64, a 3-bit octal digit starting at bit
// offset 62 or 63 straddles `limbs[w]` and `limbs[w + 1]`.
fn wide_format_oct(limbs: &[u64], nbits: u16) -> String {
  const OCT: &[u8; 8] = b"01234567";
  let digits = ((nbits as usize) - 1) / 3 + 1;
  let mut s = String::with_capacity(digits + 2);
  s.push_str("0o");
  for d in (0..digits).rev() {
    let bit = d * 3;
    let w = bit / 64;
    let o = bit % 64;
    let v = if w < limbs.len() {
      let lo = limbs[w] >> o;
      let hi = if o > 61 && w + 1 < limbs.len() {
        limbs[w + 1] << (64 - o)
      } else {
        0
      };
      ((lo | hi) & 7) as usize
    } else {
      0
    };
    s.push(OCT[v] as char);
  }
  s
}

// Formats `limbs` as binary with caller-supplied prefix and suffix
// (`"0b"`/`""` for `bin()`, or `"b"`/`" "` for `to_vcd_str()`).
fn wide_format_bin(
  limbs: &[u64],
  nbits: u16,
  prefix: &str,
  suffix: &str,
) -> String {
  let mut s =
    String::with_capacity((nbits as usize) + prefix.len() + suffix.len());
  s.push_str(prefix);
  for bit in (0..(nbits as usize)).rev() {
    let w = bit / 64;
    let o = bit % 64;
    s.push(if ((limbs[w] >> o) & 1) != 0 { '1' } else { '0' });
  }
  s.push_str(suffix);
  s
}

// Converts wide `limbs` to an unsigned Python `int` via a stack
// `[u8; 128]` buffer (1023 bits = 128 bytes max, zero heap alloc).
fn wide_to_py_uint<'py>(
  py: Python<'py>,
  limbs: &[u64],
  nbits: u16,
) -> PyResult<Bound<'py, PyAny>> {
  let nbytes = (nbits as usize).div_ceil(8);
  let mut buf = [0u8; 128];
  for (i, &w) in limbs.iter().enumerate() {
    let b = w.to_le_bytes();
    let off = i * 8;
    let take = (nbytes.saturating_sub(off)).min(8);
    buf[off..off + take].copy_from_slice(&b[..take]);
  }
  let int_type = py.get_type::<PyInt>();
  int_type.call_method1(
    "from_bytes",
    (PyBytes::new(py, &buf[..nbytes]), "little"),
  )
}

// Converts wide `limbs` to a two's-complement signed Python `int`.
// When the sign bit (`nbits - 1`) is 1, sign-extends unused upper bits
// of the final byte to 1s and calls `int.from_bytes(..., signed=True)`.
fn wide_to_py_sint<'py>(
  py: Python<'py>,
  limbs: &[u64],
  nbits: u16,
) -> PyResult<Bound<'py, PyAny>> {
  if !wide_sign_bit(limbs, nbits) {
    return wide_to_py_uint(py, limbs, nbits);
  }
  let nbytes = (nbits as usize).div_ceil(8);
  let mut buf = [0u8; 128];
  for (i, &w) in limbs.iter().enumerate() {
    let b = w.to_le_bytes();
    let off = i * 8;
    let take = (nbytes.saturating_sub(off)).min(8);
    buf[off..off + take].copy_from_slice(&b[..take]);
  }
  let rem_bits = (nbits as usize) % 8;
  if rem_bits != 0 {
    buf[nbytes - 1] |= !((1u8 << rem_bits) - 1);
  }
  let int_type = py.get_type::<PyInt>();
  let kwargs = [("signed", true)].into_py_dict(py)?;
  int_type.call_method(
    "from_bytes",
    (PyBytes::new(py, &buf[..nbytes]), "little"),
    Some(&kwargs),
  )
}

//------------------------------------------------------------------------
// Python <-> Integer Conversion Helpers
//------------------------------------------------------------------------
// Fast paths avoid Python method calls for common `int` values, while
// preserving Python's exact `int(obj)` coercion (`float`, `str`, custom
// `__int__`) and raising `ValueError` (never `OverflowError`) when an
// integer exceeds the bitwidth range.

#[inline]
fn to_py_int<'py>(
  obj: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyInt>> {
  if let Ok(pi) = obj.cast::<PyInt>() {
    return Ok(pi.clone());
  }
  let py = obj.py();
  let res = py.get_type::<PyInt>().call1((obj,))?;
  Ok(res.cast_into::<PyInt>()?)
}

// Converts a Python `int` to a masked `u64` for `1 <= nbits <= 64`.
// - `allow_negative == false`: requires `0 <= v <= 2^nbits - 1` (binops).
// - `allow_negative == true`: allows `lower(nbits) <= v <= 2^nbits - 1`
//   (constructor, `@=`, `<<=`, slice `__setitem__`).
// - `trunc_int == true`: skips range check and keeps low `nbits` bits.
fn py_int_to_u64_checked(
  pi: &Bound<'_, PyInt>,
  nbits: u16,
  allow_negative: bool,
  trunc_int: bool,
  op_ctx: &str,
) -> PyResult<u64> {
  let m = mask64(nbits);

  // Fast path 1: fits in signed `i64` (covers almost all literals).
  if let Ok(v) = pi.extract::<i64>() {
    if trunc_int {
      return Ok((v as u64) & m);
    }
    if !allow_negative {
      if v < 0 || (v as u64) > m {
        return Err(PyValueError::new_err(format!(
          "Integer {:#x} is not a valid {} operand with Bits{}!\nSuggestion: 0 <= x <= {:#x}",
          v, op_ctx, nbits, m
        )));
      }
      return Ok(v as u64);
    } else {
      let vi = v as i128;
      let lo = lower_i128(nbits);
      let up = upper_i128(nbits);
      if vi < lo || vi > up {
        return Err(PyValueError::new_err(format!(
          "Value {:#x} is too wide for Bits{}!\n(Bits{} only accepts {:#x} <= value <= {:#x})",
          vi, nbits, nbits, lo, up
        )));
      }
      return Ok((v as u64) & m);
    }
  }

  // Fast path 2: fits in unsigned `u64` (covers `[2^63, 2^64 - 1]`).
  if let Ok(u) = pi.extract::<u64>() {
    if trunc_int || u <= m {
      return Ok(u & m);
    }
    return Err(PyValueError::new_err(format!(
      "Value {:#x} is too wide for Bits{}!",
      u, nbits
    )));
  }

  // Slow path: `v < i64::MIN` or `v > u64::MAX`. Always out of range for
  // `nbits <= 64` unless `trunc_int` is set.
  if !trunc_int {
    return Err(PyValueError::new_err(format!(
      "Value {} is too wide for Bits{}!",
      pi, nbits
    )));
  }
  let masked = pi.call_method1("__and__", (m,))?;
  masked.extract::<u64>()
}

// Converts a Python `int` to little-endian `u64` limbs for `nbits > 64`.
// Exact bit-length invariants (avoids Python `1 << nbits` allocations):
// - `v >= 0`: `v < 2^nbits`      <=> `v.bit_length() <= nbits`
// - `v < 0`:  `v >= -2^(nbits-1)` <=> `(~v).bit_length() <= nbits - 1`
fn py_int_to_wide_checked(
  pi: &Bound<'_, PyInt>,
  nbits: u16,
  allow_negative: bool,
  trunc_int: bool,
  op_ctx: &str,
) -> PyResult<Box<[u64]>> {
  let k = num_limbs(nbits);

  // Fast path 1: non-negative `u64` (always < 2^nbits since nbits >= 65).
  if let Ok(u) = pi.extract::<u64>() {
    let mut limbs = vec![0u64; k].into_boxed_slice();
    limbs[0] = u;
    return Ok(limbs);
  }

  // Fast path 2: non-negative `u128`.
  if let Ok(u) = pi.extract::<u128>() {
    if trunc_int || nbits >= 128 || (u >> nbits) == 0 {
      let mut limbs = vec![0u64; k].into_boxed_slice();
      limbs[0] = u as u64;
      limbs[1] = (u >> 64) as u64;
      mask_wide(&mut limbs, nbits);
      return Ok(limbs);
    }
    return Err(PyValueError::new_err(format!(
      "Integer {:#x} is not a valid {} operand with Bits{}!",
      u, op_ctx, nbits
    )));
  }

  // Fast path 3: negative `i128` in `[-2^127, -1]`.
  if let Ok(v) = pi.extract::<i128>() {
    if v < 0 && !trunc_int {
      if !allow_negative {
        return Err(PyValueError::new_err(format!(
          "Integer {:#x} is not a valid {} operand with Bits{}!",
          v, op_ctx, nbits
        )));
      }
      if nbits < 128 {
        let inv = !v as u128;
        if (inv >> (nbits - 1)) != 0 {
          return Err(PyValueError::new_err(format!(
            "Value {:#x} is too wide for Bits{}!",
            v, nbits
          )));
        }
      }
    }
    let fill = if v < 0 { u64::MAX } else { 0u64 };
    let mut limbs = vec![fill; k].into_boxed_slice();
    let u = v as u128;
    limbs[0] = u as u64;
    limbs[1] = (u >> 64) as u64;
    mask_wide(&mut limbs, nbits);
    return Ok(limbs);
  }

  // General path: arbitrary-precision Python `int` (> 128 bits).
  let py = pi.py();
  let is_neg = pi.lt(0i32)?;

  if !trunc_int {
    if is_neg {
      if !allow_negative {
        return Err(PyValueError::new_err(format!(
          "Integer {} is not a valid {} operand with Bits{}!",
          pi, op_ctx, nbits
        )));
      }
      let inv = pi.call_method0("__invert__")?;
      let bl: usize = inv.call_method0("bit_length")?.extract()?;
      if bl > (nbits as usize) - 1 {
        return Err(PyValueError::new_err(format!(
          "Value {} is too wide for Bits{}!",
          pi, nbits
        )));
      }
    } else {
      let bl: usize = pi.call_method0("bit_length")?.extract()?;
      if bl > nbits as usize {
        return Err(PyValueError::new_err(format!(
          "Value {} is too wide for Bits{}!",
          pi, nbits
        )));
      }
    }
  }

  let nbytes = (nbits as usize).div_ceil(8);
  let bytes_obj = if !trunc_int {
    if is_neg {
      let kwargs = [("signed", true)].into_py_dict(py)?;
      pi.call_method("to_bytes", (nbytes, "little"), Some(&kwargs))?
    } else {
      pi.call_method1("to_bytes", (nbytes, "little"))?
    }
  } else {
    let one = 1u8.into_pyobject(py)?;
    let mask = one
      .call_method1("__lshift__", (nbits,))?
      .call_method1("__sub__", (1u8,))?;
    let masked = pi.call_method1("__and__", (&mask,))?;
    masked.call_method1("to_bytes", (nbytes, "little"))?
  };

  let bytes = bytes_obj.cast::<PyBytes>()?.as_bytes();
  let mut limbs = vec![0u64; k].into_boxed_slice();
  for (i, chunk) in bytes.chunks(8).enumerate() {
    let mut word = 0u64;
    for (j, &b) in chunk.iter().enumerate() {
      word |= (b as u64) << (j * 8);
    }
    limbs[i] = word;
  }
  mask_wide(&mut limbs, nbits);
  Ok(limbs)
}

//------------------------------------------------------------------------
// Helper Enums for PyO3 Argument & Comparison Semantics
//------------------------------------------------------------------------

// Lets `Bits(nbits, v=0, trunc_int=False)` distinguish an omitted `v`
// (default 0) from an explicit `Bits(4, None)` (which must raise
// `TypeError`, matching `int(None)` in `PythonBits.py`) without giving up
// CPython fastcall.
enum MaybeVal<'py> {
  DefaultZero,
  Provided(Bound<'py, PyAny>),
}

impl<'a, 'py> FromPyObject<'a, 'py> for MaybeVal<'py> {
  type Error = PyErr;

  fn extract(ob: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
    Ok(MaybeVal::Provided(ob.to_owned()))
  }
}

// Distinguishes comparison RHS outcomes matching `PythonBits.py`:
// - `Err(PyValueError)` (width mismatch or out-of-range int): always
//   propagated even for `==` / `!=`.
// - `Ok(CmpRhs::NonInt(err))` (e.g. `None`, `"abc"`, `object()`): returns
//   `Bits(1, 0)` for `==`, `Bits(1, 1)` for `!=`, and raises `err` for
//   ordering comparisons `<`, `<=`, `>`, `>=`.
enum CmpRhs<T> {
  Val(T),
  NonInt(PyErr),
}

//------------------------------------------------------------------------
// Bits Struct (Compact 24-Byte Representation)
//------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct WideData {
  val: Box<[u64]>,
  next: Box<[u64]>,
}

#[derive(Debug)]
enum BitsInner {
  Narrow { nbits: u16, val: u64, next: u64 },
  Wide { nbits: u16, data: Box<WideData> },
  Arena32 { nbits: u16, val: *mut u32, next: *mut u32 },
  Arena64 { nbits: u16, val: *mut u64, next: *mut u64 },
}

enum BitsView<'a> {
  Narrow(u16, u64),
  Wide(u16, &'a [u64]),
}

// `#[pyclass(subclass)]` allows Python `Bits1`..`Bits512` classes in
// `bits_import.py` to subclass `Bits` with `__slots__ = ()`.
#[pyclass(subclass, module = "pymtl3._rust")]
#[derive(Debug)]
pub struct Bits {
  inner: BitsInner,
}

// SAFETY: Raw pointers inside `Arena32` / `Arena64` belong to the active
// `RustSimEngine` arena, are detached before the engine drops, and are
// only dereferenced while holding the Python GIL.
unsafe impl Send for Bits {}
unsafe impl Sync for Bits {}

impl Clone for Bits {
  fn clone(&self) -> Self {
    match self.view() {
      BitsView::Narrow(nbits, val) => Bits::from_u64_unchecked(nbits, val),
      BitsView::Wide(nbits, limbs) => {
        Bits::from_wide_unchecked(nbits, limbs.to_vec().into_boxed_slice())
      }
    }
  }
}

// Compile-time check (like C++ `static_assert`): keeps `Bits` strictly 24
// bytes even with `Arena32`/`Arena64` so `Bits1`..`Bits64` fit in
// CPython's 64-byte allocator pool.
const _: () = assert!(std::mem::size_of::<Bits>() == 24);

//------------------------------------------------------------------------
// Internal Rust Methods & Operand Extractors
//------------------------------------------------------------------------

impl Bits {
  #[inline(always)]
  pub fn from_u64_unchecked(nbits: u16, val: u64) -> Self {
    debug_assert!((1..=64).contains(&nbits));
    Bits {
      inner: BitsInner::Narrow {
        nbits,
        val: val & mask64(nbits),
        next: 0,
      },
    }
  }

  #[inline(always)]
  fn from_wide_unchecked(nbits: u16, val: Box<[u64]>) -> Self {
    debug_assert!(nbits > 64 && nbits <= MAX_NBITS);
    let k = val.len();
    Bits {
      inner: BitsInner::Wide {
        nbits,
        data: Box::new(WideData {
          val,
          next: vec![0u64; k].into_boxed_slice(),
        }),
      },
    }
  }

  #[inline(always)]
  fn view(&self) -> BitsView<'_> {
    match &self.inner {
      BitsInner::Narrow { nbits, val, .. } => BitsView::Narrow(*nbits, *val),
      BitsInner::Arena32 { nbits, val, .. } => {
        // SAFETY: Arena slot is valid while attached; GIL is held.
        BitsView::Narrow(*nbits, unsafe { **val as u64 })
      }
      BitsInner::Arena64 { nbits, val, .. } => {
        // SAFETY: Arena slot is valid while attached; GIL is held.
        BitsView::Narrow(*nbits, unsafe { **val })
      }
      BitsInner::Wide { nbits, data } => BitsView::Wide(*nbits, &data.val),
    }
  }

  #[inline(always)]
  pub fn nbits_raw(&self) -> u16 {
    match &self.inner {
      BitsInner::Narrow { nbits, .. }
      | BitsInner::Wide { nbits, .. }
      | BitsInner::Arena32 { nbits, .. }
      | BitsInner::Arena64 { nbits, .. } => *nbits,
    }
  }

  #[inline(always)]
  pub fn val_u64(&self) -> u64 {
    match &self.inner {
      BitsInner::Narrow { val, .. } => *val,
      BitsInner::Arena32 { val, .. } => unsafe { **val as u64 },
      BitsInner::Arena64 { val, .. } => unsafe { **val },
      BitsInner::Wide { data, .. } => data.val[0],
    }
  }

  #[inline(always)]
  fn set_val_u64(&mut self, v: u64) {
    match &mut self.inner {
      BitsInner::Narrow { nbits, val, .. } => *val = v & mask64(*nbits),
      BitsInner::Arena32 { nbits, val, .. } => unsafe {
        **val = (v & mask64(*nbits)) as u32;
      },
      BitsInner::Arena64 { nbits, val, .. } => unsafe {
        **val = v & mask64(*nbits);
      },
      BitsInner::Wide { .. } => unreachable!(),
    }
  }

  #[inline(always)]
  fn set_next_u64(&mut self, v: u64) {
    match &mut self.inner {
      BitsInner::Narrow { nbits, next, .. } => *next = v & mask64(*nbits),
      BitsInner::Arena32 { nbits, next, .. } => unsafe {
        **next = (v & mask64(*nbits)) as u32;
      },
      BitsInner::Arena64 { nbits, next, .. } => unsafe {
        **next = v & mask64(*nbits);
      },
      BitsInner::Wide { .. } => unreachable!(),
    }
  }

  #[inline(always)]
  fn next_u64(&self) -> u64 {
    match &self.inner {
      BitsInner::Narrow { next, .. } => *next,
      BitsInner::Arena32 { next, .. } => unsafe { **next as u64 },
      BitsInner::Arena64 { next, .. } => unsafe { **next },
      BitsInner::Wide { data, .. } => data.next[0],
    }
  }

  // Attaches a <= 32-bit `Bits` object to a contiguous 4-byte arena slot,
  // preserving its current `val` and `next`.
  #[cfg(feature = "jit")]
  pub(crate) fn attach_arena32(
    &mut self,
    val_ptr: *mut u32,
    next_ptr: *mut u32,
  ) {
    let nbits = self.nbits_raw();
    debug_assert!(nbits <= 32);
    let cur_v = self.val_u64() as u32;
    let cur_n = self.next_u64() as u32;
    unsafe {
      if next_ptr != val_ptr {
        *next_ptr = cur_n;
      }
      *val_ptr = cur_v;
    }
    self.inner = BitsInner::Arena32 {
      nbits,
      val: val_ptr,
      next: next_ptr,
    };
  }

  // Attaches a <= 64-bit `Bits` object to a contiguous 8-byte arena slot,
  // preserving its current `val` and `next`.
  #[cfg(feature = "jit")]
  pub(crate) fn attach_arena64(
    &mut self,
    val_ptr: *mut u64,
    next_ptr: *mut u64,
  ) {
    let nbits = self.nbits_raw();
    debug_assert!(nbits <= 64);
    let cur_v = self.val_u64();
    let cur_n = self.next_u64();
    unsafe {
      if next_ptr != val_ptr {
        *next_ptr = cur_n;
      }
      *val_ptr = cur_v;
    }
    self.inner = BitsInner::Arena64 {
      nbits,
      val: val_ptr,
      next: next_ptr,
    };
  }

  // Detaches an arena-backed `Bits` back into standalone inline `Narrow`
  // storage before the owning `RustSimEngine` drops its arena buffers.
  #[cfg(feature = "jit")]
  pub(crate) fn detach_arena(&mut self) {
    match self.inner {
      BitsInner::Arena32 { nbits, val, next } => {
        let cur_v = unsafe { *val as u64 };
        let cur_n = unsafe { *next as u64 };
        self.inner = BitsInner::Narrow {
          nbits,
          val: cur_v,
          next: cur_n,
        };
      }
      BitsInner::Arena64 { nbits, val, next } => {
        let cur_v = unsafe { *val };
        let cur_n = unsafe { *next };
        self.inner = BitsInner::Narrow {
          nbits,
          val: cur_v,
          next: cur_n,
        };
      }
      _ => {}
    }
  }

  #[inline(always)]
  fn wide_limbs(&self) -> &[u64] {
    match &self.inner {
      BitsInner::Wide { data, .. } => &data.val,
      _ => unreachable!(),
    }
  }

  //----------------------------------------------------------------------
  // Internal Simulation Runtime Helpers (`pub(crate)`)
  //----------------------------------------------------------------------
  // Used directly by `sim_engine.rs` (`FlipAll`, `NetCopy`, `SccLoop`)
  // without crossing back through Python method dispatch.

  // Commits `next` -> `val` in place at posedge (used by `FlipAll`).
  #[inline(always)]
  pub(crate) fn flip_in_place(&mut self) {
    match &mut self.inner {
      BitsInner::Narrow { val, next, .. } => *val = *next,
      BitsInner::Arena32 { val, next, .. } => unsafe { **val = **next },
      BitsInner::Arena64 { val, next, .. } => unsafe { **val = **next },
      BitsInner::Wide { data, .. } => {
        data.val.copy_from_slice(&data.next);
      }
    }
  }

  // Returns raw `(val_ptr, next_ptr, nbits, nwords)` pointers into this
  // `Bits` storage for zero-copy JIT execution. Both pointers stay valid
  // and stable as long as the owning `Py<Bits>` stays alive.
  #[cfg(feature = "jit")]
  #[inline(always)]
  pub(crate) fn raw_storage_ptrs(
    &mut self,
  ) -> (*mut u64, *mut u64, u32, u32) {
    match &mut self.inner {
      BitsInner::Narrow { nbits, val, next } => {
        (val as *mut u64, next as *mut u64, u32::from(*nbits), 1u32)
      }
      BitsInner::Arena32 { nbits, val, next } => {
        (*val as *mut u64, *next as *mut u64, u32::from(*nbits), 1u32)
      }
      BitsInner::Arena64 { nbits, val, next } => {
        (*val, *next, u32::from(*nbits), 1u32)
      }
      BitsInner::Wide { nbits, data } => (
        data.val.as_mut_ptr(),
        data.next.as_mut_ptr(),
        u32::from(*nbits),
        data.val.len() as u32,
      ),
    }
  }

  // Number of 64-bit words needed to snapshot this `Bits` value.
  #[inline(always)]
  pub(crate) fn num_words(&self) -> usize {
    match &self.inner {
      BitsInner::Wide { data, .. } => data.val.len(),
      _ => 1,
    }
  }

  // Copies current value words into `out[..self.num_words()]`.
  #[inline(always)]
  pub(crate) fn snapshot_words(&self, out: &mut [u64]) {
    match self.view() {
      BitsView::Narrow(_, val) => out[0] = val,
      BitsView::Wide(_, limbs) => {
        out[..limbs.len()].copy_from_slice(limbs);
      }
    }
  }

  // Returns `true` iff current value matches `snap[..self.num_words()]`.
  #[inline(always)]
  pub(crate) fn matches_snapshot(&self, snap: &[u64]) -> bool {
    match self.view() {
      BitsView::Narrow(_, val) => val == snap[0],
      BitsView::Wide(_, limbs) => limbs == &snap[..limbs.len()],
    }
  }

  // Extracts bits `[lo .. lo + width)` into `out` (returns limb count).
  // Reading into a stack `[u64; 16]` buffer first makes slice copies
  // 100% safe even when `src` and `dst` alias the same `Bits` object.
  #[inline]
  pub(crate) fn read_slice_into(
    &self,
    lo: u16,
    width: u16,
    out: &mut [u64; MAX_LIMBS],
  ) -> usize {
    let start = lo as usize;
    if width <= 64 {
      let v = match self.view() {
        BitsView::Narrow(_, val) => (val >> start) & mask64(width),
        BitsView::Wide(_, limbs) => {
          let w = start / 64;
          let o = start % 64;
          let lo_part = limbs[w] >> o;
          let hi_part = if o != 0 && w + 1 < limbs.len() {
            limbs[w + 1] << (64 - o)
          } else {
            0
          };
          (lo_part | hi_part) & mask64(width)
        }
      };
      out[0] = v;
      return 1;
    }

    let out_k = num_limbs(width);
    let limbs = self.wide_limbs();
    let word_off = start / 64;
    let bit_off = start % 64;
    for (i, slot) in out[..out_k].iter_mut().enumerate() {
      let idx = word_off + i;
      let lo_part =
        if idx < limbs.len() { limbs[idx] >> bit_off } else { 0 };
      let hi_part = if bit_off != 0 && idx + 1 < limbs.len() {
        limbs[idx + 1] << (64 - bit_off)
      } else {
        0
      };
      *slot = lo_part | hi_part;
    }
    mask_wide(&mut out[..out_k], width);
    out_k
  }

  // Writes pre-masked `src` words into bits `[lo .. lo + width)`.
  #[inline]
  pub(crate) fn write_slice_from(
    &mut self,
    lo: u16,
    width: u16,
    src: &[u64],
  ) {
    let start = lo as usize;
    match &mut self.inner {
      BitsInner::Narrow { nbits, val, .. } => {
        if start == 0 && width == *nbits {
          *val = src[0] & mask64(*nbits);
        } else {
          let m = mask64(width) << start;
          *val = (*val & !m) | ((src[0] & mask64(width)) << start);
        }
      }
      BitsInner::Arena32 { nbits, val, .. } => unsafe {
        if start == 0 && width == *nbits {
          **val = (src[0] & mask64(*nbits)) as u32;
        } else {
          let m = mask64(width) << start;
          let cur = **val as u64;
          **val = ((cur & !m) | ((src[0] & mask64(width)) << start)) as u32;
        }
      },
      BitsInner::Arena64 { nbits, val, .. } => unsafe {
        if start == 0 && width == *nbits {
          **val = src[0] & mask64(*nbits);
        } else {
          let m = mask64(width) << start;
          **val = (**val & !m) | ((src[0] & mask64(width)) << start);
        }
      },
      BitsInner::Wide { nbits, data } => {
        if start == 0 && width == *nbits {
          let k = data.val.len();
          data.val[..src.len().min(k)]
            .copy_from_slice(&src[..src.len().min(k)]);
          for w in &mut data.val[src.len().min(k)..k] {
            *w = 0;
          }
          mask_wide(&mut data.val, *nbits);
        } else {
          wide_set_slice(&mut data.val, start, width, src);
        }
      }
    }
  }

  // Fast whole-signal copy (`dst @= src`) when `src` and `dst` are
  // distinct `Bits` of identical bitwidth.
  #[inline(always)]
  pub(crate) fn copy_whole_from(&mut self, src: &Bits) {
    if self.nbits_raw() <= 64 && src.nbits_raw() <= 64 {
      self.set_val_u64(src.val_u64());
      return;
    }
    match (&mut self.inner, &src.inner) {
      (
        BitsInner::Wide { data: dst_d, .. },
        BitsInner::Wide { data: src_d, .. },
      ) => {
        dst_d.val.copy_from_slice(&src_d.val);
      }
      _ => {
        let mut buf = [0u64; MAX_LIMBS];
        let w = self.nbits_raw();
        let k = src.read_slice_into(0, w, &mut buf);
        self.write_slice_from(0, w, &buf[..k]);
      }
    }
  }

  // Converts a Python `int` to little-endian limbs for constant net
  // writes (wide `> 64`-bit constants).
  pub(crate) fn py_int_to_const_words(
    obj: &Bound<'_, PyAny>,
    nbits: u16,
  ) -> PyResult<WideLimbs> {
    let pi = to_py_int(obj)?;
    py_int_to_wide_checked(&pi, nbits, true, false, "net const")
  }

  // Converts a Python `int` to a masked `u64` for narrow constant net
  // writes (`<= 64`-bit constants).
  pub(crate) fn py_int_to_const_u64(
    obj: &Bound<'_, PyAny>,
    nbits: u16,
  ) -> PyResult<u64> {
    let pi = to_py_int(obj)?;
    py_int_to_u64_checked(&pi, nbits, true, false, "net const")
  }

  fn to_py_uint<'py>(
    &self,
    py: Python<'py>,
  ) -> PyResult<Bound<'py, PyAny>> {
    match self.view() {
      BitsView::Narrow(_, val) => Ok(val.into_pyobject(py)?.into_any()),
      BitsView::Wide(nbits, limbs) => wide_to_py_uint(py, limbs, nbits),
    }
  }

  //----------------------------------------------------------------------
  // Narrow (<= 64-bit) operand extractors
  //----------------------------------------------------------------------
  // Order of checks on every binary/assignment op:
  // 1. `other.cast::<Bits>()` (fast C pointer check; zero error alloc)
  // 2. `other.cast::<PyInt>()` (fast `PyLong_Check`; covers `int`/`bool`)
  // 3. Duck-typed `.nbits` + `._uint` / `.to_bits()` (for `BitStruct`,
  //    `PythonBits`, or external signal handles)
  // 4. Generic `int(other)` coercion

  fn extract_binop_u64(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<u64> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(ob_ref.val_u64());
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return py_int_to_u64_checked(pi, nbits, false, false, op_name);
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(uint_attr) = other.getattr("_uint") {
        let u: u64 = uint_attr.extract()?;
        return Ok(u & mask64(nbits));
      }
    }
    let pi = to_py_int(other)?;
    py_int_to_u64_checked(&pi, nbits, false, false, op_name)
  }

  fn extract_cmp_u64(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<CmpRhs<u64>> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(CmpRhs::Val(ob_ref.val_u64()));
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return Ok(CmpRhs::Val(py_int_to_u64_checked(
        pi, nbits, false, false, op_name,
      )?));
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(uint_attr) = other.getattr("_uint") {
        let u: u64 = uint_attr.extract()?;
        return Ok(CmpRhs::Val(u & mask64(nbits)));
      }
    }
    let pi = match to_py_int(other) {
      Ok(pi) => pi,
      Err(e) => return Ok(CmpRhs::NonInt(e)),
    };
    Ok(CmpRhs::Val(py_int_to_u64_checked(
      &pi, nbits, false, false, op_name,
    )?))
  }

  fn extract_assign_u64(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<u64> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Bitwidth of LHS must be equal to RHS during {} assignment, but here LHS Bits{} vs RHS Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(ob_ref.val_u64());
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return py_int_to_u64_checked(pi, nbits, true, false, op_name);
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Bitwidth of LHS must be equal to RHS during {} assignment, but here LHS Bits{} vs RHS Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(to_bits_fn) = other.getattr("to_bits") {
        let bits_obj = to_bits_fn.call0()?;
        if let Ok(b) = bits_obj.cast::<Bits>() {
          return Ok(b.borrow().val_u64());
        }
        let u: u64 = bits_obj.getattr("_uint")?.extract()?;
        return Ok(u & mask64(nbits));
      }
    }
    let pi = to_py_int(other)?;
    py_int_to_u64_checked(&pi, nbits, true, false, op_name)
  }

  //----------------------------------------------------------------------
  // Wide (65..=1023-bit) operand extractors
  //----------------------------------------------------------------------

  fn extract_binop_wide(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<Box<[u64]>> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(ob_ref.wide_limbs().to_vec().into_boxed_slice());
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return py_int_to_wide_checked(pi, nbits, false, false, op_name);
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(uint_attr) = other.getattr("_uint") {
        let pi = to_py_int(&uint_attr)?;
        return py_int_to_wide_checked(&pi, nbits, false, true, op_name);
      }
    }
    let pi = to_py_int(other)?;
    py_int_to_wide_checked(&pi, nbits, false, false, op_name)
  }

  fn extract_cmp_wide(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<CmpRhs<Box<[u64]>>> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(CmpRhs::Val(
        ob_ref.wide_limbs().to_vec().into_boxed_slice(),
      ));
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return Ok(CmpRhs::Val(py_int_to_wide_checked(
        pi, nbits, false, false, op_name,
      )?));
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Operands of '{}' operation must have matching bitwidth, but here Bits{} != Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(uint_attr) = other.getattr("_uint") {
        let pi = to_py_int(&uint_attr)?;
        return Ok(CmpRhs::Val(py_int_to_wide_checked(
          &pi, nbits, false, true, op_name,
        )?));
      }
    }
    let pi = match to_py_int(other) {
      Ok(pi) => pi,
      Err(e) => return Ok(CmpRhs::NonInt(e)),
    };
    Ok(CmpRhs::Val(py_int_to_wide_checked(
      &pi, nbits, false, false, op_name,
    )?))
  }

  fn extract_assign_wide(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<Box<[u64]>> {
    if let Ok(ob) = other.cast::<Bits>() {
      let ob_ref = ob.borrow();
      let rhs_nb = ob_ref.nbits_raw();
      if rhs_nb != nbits {
        return Err(PyValueError::new_err(format!(
          "Bitwidth of LHS must be equal to RHS during {} assignment, but here LHS Bits{} vs RHS Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      return Ok(ob_ref.wide_limbs().to_vec().into_boxed_slice());
    }
    if let Ok(pi) = other.cast::<PyInt>() {
      return py_int_to_wide_checked(pi, nbits, true, false, op_name);
    }
    if let Ok(nb_attr) = other.getattr("nbits") {
      let rhs_nb: i64 = nb_attr.extract()?;
      if rhs_nb != nbits as i64 {
        return Err(PyValueError::new_err(format!(
          "Bitwidth of LHS must be equal to RHS during {} assignment, but here LHS Bits{} vs RHS Bits{}.",
          op_name, nbits, rhs_nb
        )));
      }
      if let Ok(to_bits_fn) = other.getattr("to_bits") {
        let bits_obj = to_bits_fn.call0()?;
        if let Ok(b) = bits_obj.cast::<Bits>() {
          return Ok(b.borrow().wide_limbs().to_vec().into_boxed_slice());
        }
        let uint_attr = bits_obj.getattr("_uint")?;
        let pi = to_py_int(&uint_attr)?;
        return py_int_to_wide_checked(&pi, nbits, false, true, op_name);
      }
    }
    let pi = to_py_int(other)?;
    py_int_to_wide_checked(&pi, nbits, true, false, op_name)
  }

  //----------------------------------------------------------------------
  // Shift & slice parsing helpers
  //----------------------------------------------------------------------

  // Validates `other` (matching width or `0 <= other <= 2^nbits - 1`) and
  // saturates shift counts >= `nbits` to `nbits` (which always shifts out
  // all bits to zero without risking shift overflow).
  fn extract_shift_amount(
    nbits: u16,
    other: &Bound<'_, PyAny>,
    op_name: &str,
  ) -> PyResult<usize> {
    if nbits <= 64 {
      let v = Self::extract_binop_u64(nbits, other, op_name)?;
      Ok(if v >= nbits as u64 { nbits as usize } else { v as usize })
    } else {
      let limbs = Self::extract_binop_wide(nbits, other, op_name)?;
      if limbs[1..].iter().any(|&w| w != 0) || limbs[0] >= nbits as u64 {
        Ok(nbits as usize)
      } else {
        Ok(limbs[0] as usize)
      }
    }
  }

  // Parses a Python `slice` into validated `(start, stop)` where
  // `0 <= start < stop <= nbits` and `step` is absent/falsy.
  fn parse_slice(
    nbits: u16,
    sl: &Bound<'_, PySlice>,
  ) -> PyResult<(usize, usize)> {
    let step = sl.getattr("step")?;
    if !step.is_none() && step.is_truthy()? {
      return Err(PyIndexError::new_err("Index cannot contain step"));
    }
    let start_obj = sl.getattr("start")?;
    let stop_obj = sl.getattr("stop")?;

    let start: isize = if start_obj.is_none() {
      0
    } else {
      match Self::extract_index_isize(&start_obj) {
        Some(v) => v,
        None => {
          return Err(PyIndexError::new_err(format!(
            "Invalid access: [{}:{}] in a Bits{} instance",
            start_obj, stop_obj, nbits
          )));
        }
      }
    };

    let stop: isize = if stop_obj.is_none() {
      nbits as isize
    } else {
      match Self::extract_index_isize(&stop_obj) {
        Some(v) => v,
        None => {
          return Err(PyIndexError::new_err(format!(
            "Invalid access: [{}:{}] in a Bits{} instance",
            start_obj, stop_obj, nbits
          )));
        }
      }
    };

    if start < 0 || stop <= start || stop > nbits as isize {
      return Err(PyIndexError::new_err(format!(
        "Invalid access: [{}:{}] in a Bits{} instance",
        start_obj, stop_obj, nbits
      )));
    }
    Ok((start as usize, stop as usize))
  }

  // Extracts a bit index as `Option<isize>`. Values that overflow `isize`
  // return `None` so callers turn them into `IndexError` (not
  // `OverflowError`), since valid bit indices are strictly `< 1024`.
  fn extract_index_isize(obj: &Bound<'_, PyAny>) -> Option<isize> {
    if let Ok(b) = obj.cast::<Bits>() {
      let b_ref = b.borrow();
      return match b_ref.view() {
        BitsView::Narrow(_, val) => {
          if val <= isize::MAX as u64 {
            Some(val as isize)
          } else {
            None
          }
        }
        BitsView::Wide(_, limbs) => {
          if limbs[1..].iter().all(|&w| w == 0)
            && limbs[0] <= isize::MAX as u64
          {
            Some(limbs[0] as isize)
          } else {
            None
          }
        }
      };
    }
    if let Ok(pi) = obj.cast::<PyInt>() {
      return pi.extract::<isize>().ok();
    }
    let pi = to_py_int(obj).ok()?;
    pi.extract::<isize>().ok()
  }
}

//------------------------------------------------------------------------
// Python-Exposed Methods (`#[pymethods]`)
//------------------------------------------------------------------------

#[pymethods]
impl Bits {
  //----------------------------------------------------------------------
  // Constructor: Bits(nbits, v=0, trunc_int=False)
  //----------------------------------------------------------------------

  #[new]
  #[pyo3(signature = (nbits, v = MaybeVal::DefaultZero, trunc_int = false))]
  fn py_new(
    nbits: &Bound<'_, PyAny>,
    v: MaybeVal<'_>,
    trunc_int: bool,
  ) -> PyResult<Self> {
    let nb: i64 = if let Ok(n) = nbits.extract::<i64>() {
      n
    } else {
      let pi = to_py_int(nbits)?;
      match pi.extract::<i64>() {
        Ok(n) => n,
        Err(_) => {
          return Err(PyValueError::new_err(format!(
            "Only support 1 <= nbits < 1024, not {}",
            pi
          )));
        }
      }
    };

    if !(1..1024).contains(&nb) {
      return Err(PyValueError::new_err(format!(
        "Only support 1 <= nbits < 1024, not {}",
        nb
      )));
    }
    let nbits = nb as u16;

    if nbits <= 64 {
      let val = match v {
        MaybeVal::DefaultZero => 0u64,
        MaybeVal::Provided(obj) => {
          if let Ok(other) = obj.cast::<Bits>() {
            let o = other.borrow();
            let rhs_nb = o.nbits_raw();
            if rhs_nb != nbits {
              return Err(PyValueError::new_err(if nbits < rhs_nb {
                format!(
                  "The Bits{} object on RHS is too wide to be used to construct Bits{}!\n- Suggestion: directly use trunc( value, {}/Bits{} )",
                  rhs_nb, nbits, nbits, nbits
                )
              } else {
                format!(
                  "The Bits{} object on RHS is too narrow to be used to construct Bits{}!\n- Suggestion: directly use zext/sext(value, {}/Bits{} )",
                  rhs_nb, nbits, nbits, nbits
                )
              }));
            }
            o.val_u64()
          } else if let Ok(pi) = obj.cast::<PyInt>() {
            py_int_to_u64_checked(pi, nbits, true, trunc_int, "Bits")?
          } else {
            let pi = to_py_int(&obj)?;
            py_int_to_u64_checked(&pi, nbits, true, trunc_int, "Bits")?
          }
        }
      };
      Ok(Bits::from_u64_unchecked(nbits, val))
    } else {
      let k = num_limbs(nbits);
      let limbs = match v {
        MaybeVal::DefaultZero => vec![0u64; k].into_boxed_slice(),
        MaybeVal::Provided(obj) => {
          if let Ok(other) = obj.cast::<Bits>() {
            let o = other.borrow();
            let rhs_nb = o.nbits_raw();
            if rhs_nb != nbits {
              return Err(PyValueError::new_err(if nbits < rhs_nb {
                format!(
                  "The Bits{} object on RHS is too wide to be used to construct Bits{}!\n- Suggestion: directly use trunc( value, {}/Bits{} )",
                  rhs_nb, nbits, nbits, nbits
                )
              } else {
                format!(
                  "The Bits{} object on RHS is too narrow to be used to construct Bits{}!\n- Suggestion: directly use zext/sext(value, {}/Bits{} )",
                  rhs_nb, nbits, nbits, nbits
                )
              }));
            }
            o.wide_limbs().to_vec().into_boxed_slice()
          } else if let Ok(pi) = obj.cast::<PyInt>() {
            py_int_to_wide_checked(pi, nbits, true, trunc_int, "Bits")?
          } else {
            let pi = to_py_int(&obj)?;
            py_int_to_wide_checked(&pi, nbits, true, trunc_int, "Bits")?
          }
        }
      };
      Ok(Bits::from_wide_unchecked(nbits, limbs))
    }
  }

  //----------------------------------------------------------------------
  // Properties, Conversions, Hashing, Copying, and Pickling
  //----------------------------------------------------------------------

  #[getter]
  fn nbits(&self) -> u16 {
    self.nbits_raw()
  }

  #[getter]
  fn _nbits(&self) -> u16 {
    self.nbits_raw()
  }

  // Internal unsigned getter (keeps interop with `PythonBits` if mixed).
  #[getter]
  fn _uint<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
    self.to_py_uint(py)
  }

  fn uint<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
    self.to_py_uint(py)
  }

  // Interprets the bitvector as a two's-complement signed Python `int`.
  fn int<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let sign_bit = 1u64 << (nbits - 1);
        if (val & sign_bit) != 0 {
          let signed = (val as i128) - (1i128 << nbits);
          Ok(signed.into_pyobject(py)?.into_any())
        } else {
          Ok(val.into_pyobject(py)?.into_any())
        }
      }
      BitsView::Wide(nbits, limbs) => wide_to_py_sint(py, limbs, nbits),
    }
  }

  fn __int__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
    self.to_py_uint(py)
  }

  fn __index__<'py>(
    &self,
    py: Python<'py>,
  ) -> PyResult<Bound<'py, PyAny>> {
    self.to_py_uint(py)
  }

  fn __bool__(&self) -> bool {
    match self.view() {
      BitsView::Narrow(_, val) => val != 0,
      BitsView::Wide(_, limbs) => !wide_is_zero(limbs),
    }
  }

  // Delegates to Python's exact `hash((nbits, uint))` so `hash(Bits)` is
  // bit-identical to `PythonBits` across all CPython versions.
  fn __hash__(&self, py: Python<'_>) -> PyResult<isize> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        (nbits, val).into_pyobject(py)?.hash()
      }
      BitsView::Wide(nbits, limbs) => {
        let u = wide_to_py_uint(py, limbs, nbits)?;
        PyTuple::new(py, [nbits.into_pyobject(py)?.into_any(), u])?.hash()
      }
    }
  }

  fn clone(&self) -> Self {
    <Self as Clone>::clone(self)
  }

  fn __copy__(&self) -> Self {
    self.clone()
  }

  fn __deepcopy__(&self, _memo: &Bound<'_, PyAny>) -> Self {
    self.clone()
  }

  // Supports `pickle.dumps` / `pickle.loads` for both base `Bits` and
  // generated `BitsN` subclasses (e.g. `Bits32`).
  fn __reduce__<'py>(
    slf: &Bound<'py, Self>,
  ) -> PyResult<Bound<'py, PyTuple>> {
    let py = slf.py();
    let b = slf.borrow();
    let u = b.to_py_uint(py)?;
    let cls = slf.get_type();
    let bits_cls = py.get_type::<Bits>();
    if cls.is(&bits_cls) {
      let args = PyTuple::new(
        py,
        [b.nbits_raw().into_pyobject(py)?.into_any(), u],
      )?;
      PyTuple::new(py, [bits_cls.into_any(), args.into_any()])
    } else {
      let args = PyTuple::new(py, [u])?;
      PyTuple::new(py, [cls.into_any(), args.into_any()])
    }
  }

  fn to_bits(slf: Py<Self>) -> Py<Self> {
    slf
  }

  //----------------------------------------------------------------------
  // PyMTL3 Simulation Operators (`@=`, `<<=`, `_flip`)
  //----------------------------------------------------------------------
  // Notice these take `slf: &Bound<'_, Self>` instead of `&mut self` and
  // check `slf.is(v)` / extract RHS *before* calling `slf.borrow_mut()`,
  // preventing runtime borrow panics on `b @= b` and `b <<= b` (which
  // `PrepareSimPass` executes on every flip-flop signal during init).

  fn __imatmul__(
    slf: &Bound<'_, Self>,
    v: &Bound<'_, PyAny>,
  ) -> PyResult<()> {
    if slf.is(v) {
      bump_py_write_epoch();
      return Ok(());
    }
    let nbits = slf.borrow().nbits_raw();
    if nbits <= 64 {
      let new_v = Self::extract_assign_u64(nbits, v, "@=")?;
      slf.borrow_mut().set_val_u64(new_v);
    } else {
      let limbs = Self::extract_assign_wide(nbits, v, "@=")?;
      if let BitsInner::Wide { ref mut data, .. } = slf.borrow_mut().inner
      {
        // Copy in place so raw JIT pointers stay valid.
        data.val.copy_from_slice(&limbs);
      }
    }
    bump_py_write_epoch();
    Ok(())
  }

  fn __ilshift__(
    slf: &Bound<'_, Self>,
    v: &Bound<'_, PyAny>,
  ) -> PyResult<()> {
    if slf.is(v) {
      let mut br = slf.borrow_mut();
      if br.nbits_raw() <= 64 {
        let cur = br.val_u64();
        br.set_next_u64(cur);
      } else if let BitsInner::Wide { ref mut data, .. } = br.inner {
        data.next.copy_from_slice(&data.val);
      }
      bump_py_write_epoch();
      return Ok(());
    }
    let nbits = slf.borrow().nbits_raw();
    if nbits <= 64 {
      let new_v = Self::extract_assign_u64(nbits, v, "<<=")?;
      slf.borrow_mut().set_next_u64(new_v);
    } else {
      let limbs = Self::extract_assign_wide(nbits, v, "<<=")?;
      if let BitsInner::Wide { ref mut data, .. } = slf.borrow_mut().inner
      {
        // Copy in place so raw JIT pointers stay valid.
        data.next.copy_from_slice(&limbs);
      }
    }
    bump_py_write_epoch();
    Ok(())
  }

  fn _flip(&mut self) {
    self.flip_in_place();
    bump_py_write_epoch();
  }

  //----------------------------------------------------------------------
  // Arithmetic, Bitwise, and Shift Operators
  //----------------------------------------------------------------------

  fn __add__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "+")?;
        Ok(Bits::from_u64_unchecked(nbits, val.wrapping_add(r)))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "+")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_add(limbs, &r, nbits)))
      }
    }
  }

  fn __radd__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    self.__add__(other)
  }

  fn __sub__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "-")?;
        Ok(Bits::from_u64_unchecked(nbits, val.wrapping_sub(r)))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "-")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_sub(limbs, &r, nbits)))
      }
    }
  }

  fn __rsub__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let l = Self::extract_binop_u64(nbits, other, "-")?;
        Ok(Bits::from_u64_unchecked(nbits, l.wrapping_sub(val)))
      }
      BitsView::Wide(nbits, limbs) => {
        let l = Self::extract_binop_wide(nbits, other, "-")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_sub(&l, limbs, nbits)))
      }
    }
  }

  fn __mul__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "*")?;
        Ok(Bits::from_u64_unchecked(nbits, val.wrapping_mul(r)))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "*")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_mul(limbs, &r, nbits)))
      }
    }
  }

  fn __rmul__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    self.__mul__(other)
  }

  fn __floordiv__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "//")?;
        if r == 0 {
          return Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          ));
        }
        Ok(Bits::from_u64_unchecked(nbits, val / r))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "//")?;
        match wide_div_rem(limbs, &r) {
          Some((q, _)) => Ok(Bits::from_wide_unchecked(nbits, q)),
          None => Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          )),
        }
      }
    }
  }

  fn __rfloordiv__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let l = Self::extract_binop_u64(nbits, other, "//")?;
        if val == 0 {
          return Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          ));
        }
        Ok(Bits::from_u64_unchecked(nbits, l / val))
      }
      BitsView::Wide(nbits, limbs) => {
        let l = Self::extract_binop_wide(nbits, other, "//")?;
        match wide_div_rem(&l, limbs) {
          Some((q, _)) => Ok(Bits::from_wide_unchecked(nbits, q)),
          None => Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          )),
        }
      }
    }
  }

  fn __mod__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "%")?;
        if r == 0 {
          return Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          ));
        }
        Ok(Bits::from_u64_unchecked(nbits, val % r))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "%")?;
        match wide_div_rem(limbs, &r) {
          Some((_, rem)) => Ok(Bits::from_wide_unchecked(nbits, rem)),
          None => Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          )),
        }
      }
    }
  }

  fn __rmod__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let l = Self::extract_binop_u64(nbits, other, "%")?;
        if val == 0 {
          return Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          ));
        }
        Ok(Bits::from_u64_unchecked(nbits, l % val))
      }
      BitsView::Wide(nbits, limbs) => {
        let l = Self::extract_binop_wide(nbits, other, "%")?;
        match wide_div_rem(&l, limbs) {
          Some((_, rem)) => Ok(Bits::from_wide_unchecked(nbits, rem)),
          None => Err(PyZeroDivisionError::new_err(
            "integer division or modulo by zero",
          )),
        }
      }
    }
  }

  fn __and__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "&")?;
        Ok(Bits::from_u64_unchecked(nbits, val & r))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "&")?;
        let out: Box<[u64]> =
          limbs.iter().zip(r.iter()).map(|(&a, &b)| a & b).collect();
        Ok(Bits::from_wide_unchecked(nbits, out))
      }
    }
  }

  fn __rand__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    self.__and__(other)
  }

  fn __or__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "|")?;
        Ok(Bits::from_u64_unchecked(nbits, val | r))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "|")?;
        let out: Box<[u64]> =
          limbs.iter().zip(r.iter()).map(|(&a, &b)| a | b).collect();
        Ok(Bits::from_wide_unchecked(nbits, out))
      }
    }
  }

  fn __ror__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    self.__or__(other)
  }

  fn __xor__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let r = Self::extract_binop_u64(nbits, other, "^")?;
        Ok(Bits::from_u64_unchecked(nbits, val ^ r))
      }
      BitsView::Wide(nbits, limbs) => {
        let r = Self::extract_binop_wide(nbits, other, "^")?;
        let out: Box<[u64]> =
          limbs.iter().zip(r.iter()).map(|(&a, &b)| a ^ b).collect();
        Ok(Bits::from_wide_unchecked(nbits, out))
      }
    }
  }

  fn __rxor__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    self.__xor__(other)
  }

  fn __invert__(&self) -> Self {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        Bits::from_u64_unchecked(nbits, !val)
      }
      BitsView::Wide(nbits, limbs) => {
        let mut out: Box<[u64]> = limbs.iter().map(|&a| !a).collect();
        mask_wide(&mut out, nbits);
        Bits::from_wide_unchecked(nbits, out)
      }
    }
  }

  fn __lshift__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let sh = Self::extract_shift_amount(nbits, other, "<<")?;
        let res = if sh >= nbits as usize {
          0
        } else {
          (val << sh) & mask64(nbits)
        };
        Ok(Bits::from_u64_unchecked(nbits, res))
      }
      BitsView::Wide(nbits, limbs) => {
        let sh = Self::extract_shift_amount(nbits, other, "<<")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_shl(limbs, sh, nbits)))
      }
    }
  }

  fn __rshift__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
    match self.view() {
      BitsView::Narrow(nbits, val) => {
        let sh = Self::extract_shift_amount(nbits, other, ">>")?;
        let res = if sh >= nbits as usize { 0 } else { val >> sh };
        Ok(Bits::from_u64_unchecked(nbits, res))
      }
      BitsView::Wide(nbits, limbs) => {
        let sh = Self::extract_shift_amount(nbits, other, ">>")?;
        Ok(Bits::from_wide_unchecked(nbits, wide_shr(limbs, sh, nbits)))
      }
    }
  }

  //----------------------------------------------------------------------
  // Comparisons (Always Return `Bits(1, 0)` or `Bits(1, 1)`)
  //----------------------------------------------------------------------

  fn __richcmp__(
    &self,
    other: &Bound<'_, PyAny>,
    op: CompareOp,
  ) -> PyResult<Self> {
    #[rustfmt::skip]
    let op_name = match op {
      CompareOp::Eq => "==",
      CompareOp::Ne => "!=",
      CompareOp::Lt => "<",
      CompareOp::Le => "<=",
      CompareOp::Gt => ">",
      CompareOp::Ge => ">=",
    };

    let ord = match self.view() {
      BitsView::Narrow(nbits, val) => {
        match Self::extract_cmp_u64(nbits, other, op_name)? {
          CmpRhs::Val(rhs) => val.cmp(&rhs),
          CmpRhs::NonInt(err) => {
            return match op {
              CompareOp::Eq => Ok(Bits::from_u64_unchecked(1, 0)),
              CompareOp::Ne => Ok(Bits::from_u64_unchecked(1, 1)),
              _ => Err(err),
            };
          }
        }
      }
      BitsView::Wide(nbits, limbs) => {
        match Self::extract_cmp_wide(nbits, other, op_name)? {
          CmpRhs::Val(rhs) => wide_cmp(limbs, &rhs),
          CmpRhs::NonInt(err) => {
            return match op {
              CompareOp::Eq => Ok(Bits::from_u64_unchecked(1, 0)),
              CompareOp::Ne => Ok(Bits::from_u64_unchecked(1, 1)),
              _ => Err(err),
            };
          }
        }
      }
    };

    #[rustfmt::skip]
    let res = match op {
      CompareOp::Eq => ord.is_eq(),
      CompareOp::Ne => ord.is_ne(),
      CompareOp::Lt => ord.is_lt(),
      CompareOp::Le => ord.is_le(),
      CompareOp::Gt => ord.is_gt(),
      CompareOp::Ge => ord.is_ge(),
    };
    Ok(Bits::from_u64_unchecked(1, res as u64))
  }

  //----------------------------------------------------------------------
  // Indexing & Slicing (`x[i]`, `x[lo:hi]`, `x[i] = v`, `x[lo:hi] = v`)
  //----------------------------------------------------------------------

  fn __getitem__(&self, idx: &Bound<'_, PyAny>) -> PyResult<Self> {
    let nbits = self.nbits_raw();
    if let Ok(sl) = idx.cast::<PySlice>() {
      let (start, stop) = Self::parse_slice(nbits, sl)?;
      let width = (stop - start) as u16;
      return match self.view() {
        BitsView::Narrow(_, val) => Ok(Bits::from_u64_unchecked(
          width,
          (val >> start) & mask64(width),
        )),
        BitsView::Wide(_, limbs) => Ok(wide_get_slice(limbs, start, width)),
      };
    }

    let i = match Self::extract_index_isize(idx) {
      Some(v) if v >= 0 && v < nbits as isize => v as usize,
      _ => {
        // Non-integer index (e.g. `None`) raises `TypeError` via `int()`;
        // out-of-range integer (including huge ints) raises `IndexError`.
        if idx.cast::<Bits>().is_err() && idx.cast::<PyInt>().is_err() {
          let _ = to_py_int(idx)?;
        }
        return Err(PyIndexError::new_err(format!(
          "Invalid access: [{}] in a Bits{} instance",
          idx, nbits
        )));
      }
    };

    match self.view() {
      BitsView::Narrow(_, val) => {
        Ok(Bits::from_u64_unchecked(1, (val >> i) & 1))
      }
      BitsView::Wide(_, limbs) => Ok(Bits::from_u64_unchecked(
        1,
        (limbs[i / 64] >> (i % 64)) & 1,
      )),
    }
  }

  // Takes `slf: &Bound<'_, Self>` and extracts `idx` and `v` before
  // acquiring `borrow_mut()` so `b[:] = b` and `b[0] = b` are safe.
  fn __setitem__(
    slf: &Bound<'_, Self>,
    idx: &Bound<'_, PyAny>,
    v: &Bound<'_, PyAny>,
  ) -> PyResult<()> {
    let nbits = slf.borrow().nbits_raw();

    if let Ok(sl) = idx.cast::<PySlice>() {
      let (start, stop) = Self::parse_slice(nbits, sl)?;
      let width = (stop - start) as u16;

      if width <= 64 {
        let rhs: u64 = if let Ok(ob) = v.cast::<Bits>() {
          let o = ob.borrow();
          let rhs_nb = o.nbits_raw();
          if rhs_nb != width {
            return Err(PyValueError::new_err(format!(
              "Cannot fit a Bits{} object into a {}-bit slice [{}:{}]",
              rhs_nb, width, start, stop
            )));
          }
          o.val_u64()
        } else {
          let pi = to_py_int(v)?;
          py_int_to_u64_checked(&pi, width, true, false, "slice")?
        };

        slf.borrow_mut().write_slice_from(start as u16, width, &[rhs]);
        bump_py_write_epoch();
      } else {
        // Wide slice (`width > 64`) inside a wide `Bits`.
        let rhs: Box<[u64]> = if let Ok(ob) = v.cast::<Bits>() {
          let o = ob.borrow();
          let rhs_nb = o.nbits_raw();
          if rhs_nb != width {
            return Err(PyValueError::new_err(format!(
              "Cannot fit a Bits{} object into a {}-bit slice [{}:{}]",
              rhs_nb, width, start, stop
            )));
          }
          o.wide_limbs().to_vec().into_boxed_slice()
        } else {
          let pi = to_py_int(v)?;
          py_int_to_wide_checked(&pi, width, true, false, "slice")?
        };

        if let BitsInner::Wide { ref mut data, .. } =
          slf.borrow_mut().inner
        {
          wide_set_slice(&mut data.val, start, width, &rhs);
        }
        bump_py_write_epoch();
      }
      return Ok(());
    }

    // Single-bit assignment (`x[i] = v`).
    let i = match Self::extract_index_isize(idx) {
      Some(x) if x >= 0 && x < nbits as isize => x as usize,
      _ => {
        if idx.cast::<Bits>().is_err() && idx.cast::<PyInt>().is_err() {
          let _ = to_py_int(idx)?;
        }
        return Err(PyIndexError::new_err(format!(
          "Invalid access: [{}] in a Bits{} instance",
          idx, nbits
        )));
      }
    };

    let bit_val: u64 = if let Ok(ob) = v.cast::<Bits>() {
      let o = ob.borrow();
      let rhs_nb = o.nbits_raw();
      if rhs_nb > 1 {
        return Err(PyValueError::new_err(format!(
          "Cannot fit a Bits{} object into the 1-bit slice",
          rhs_nb
        )));
      }
      o.val_u64() & 1
    } else {
      let pi = to_py_int(v)?;
      match pi.extract::<i64>() {
        Ok(iv) if (-1..=1).contains(&iv) => (iv as u64) & 1,
        _ => {
          return Err(PyValueError::new_err(format!(
            "Value {} is too big for the 1-bit slice!",
            pi
          )));
        }
      }
    };

    slf.borrow_mut().write_slice_from(i as u16, 1, &[bit_val]);
    bump_py_write_epoch();
    Ok(())
  }

  //----------------------------------------------------------------------
  // String & Waveform Formatting (`__repr__`, `__str__`, `hex`, `oct`,
  // `bin`, `to_vcd_str`)
  //----------------------------------------------------------------------

  fn __repr__(&self) -> String {
    let nbits = self.nbits_raw();
    let hex_digits = ((nbits as usize) - 1) / 4 + 1;
    match self.view() {
      BitsView::Narrow(_, val) => {
        format!("Bits{}(0x{:0width$x})", nbits, val, width = hex_digits)
      }
      BitsView::Wide(_, limbs) => {
        format!("Bits{}(0x{})", nbits, wide_format_hex(limbs, nbits))
      }
    }
  }

  fn __str__(&self) -> String {
    let nbits = self.nbits_raw();
    let hex_digits = ((nbits as usize) - 1) / 4 + 1;
    match self.view() {
      BitsView::Narrow(_, val) => {
        format!("{:0width$x}", val, width = hex_digits)
      }
      BitsView::Wide(_, limbs) => wide_format_hex(limbs, nbits),
    }
  }

  fn hex(&self) -> String {
    let nbits = self.nbits_raw();
    let hex_digits = ((nbits as usize) - 1) / 4 + 1;
    match self.view() {
      BitsView::Narrow(_, val) => {
        format!("0x{:0width$x}", val, width = hex_digits)
      }
      BitsView::Wide(_, limbs) => {
        format!("0x{}", wide_format_hex(limbs, nbits))
      }
    }
  }

  fn oct(&self) -> String {
    let nbits = self.nbits_raw();
    let oct_digits = ((nbits as usize) - 1) / 3 + 1;
    match self.view() {
      BitsView::Narrow(_, val) => {
        format!("0o{:0width$o}", val, width = oct_digits)
      }
      BitsView::Wide(_, limbs) => wide_format_oct(limbs, nbits),
    }
  }

  fn bin(&self) -> String {
    let nbits = self.nbits_raw();
    match self.view() {
      BitsView::Narrow(_, val) => {
        format!("0b{:0width$b}", val, width = nbits as usize)
      }
      BitsView::Wide(_, limbs) => wide_format_bin(limbs, nbits, "0b", ""),
    }
  }

  // VCD encoding: single-bit nets emit `"0"`/`"1"` (no trailing space);
  // multi-bit nets emit `"b<bits> "` (trailing space before VCD symbol).
  fn to_vcd_str(&self) -> String {
    let nbits = self.nbits_raw();
    if nbits == 1 {
      if self.val_u64() != 0 {
        "1".to_string()
      } else {
        "0".to_string()
      }
    } else {
      match self.view() {
        BitsView::Narrow(_, val) => {
          format!("b{:0width$b} ", val, width = nbits as usize)
        }
        BitsView::Wide(_, limbs) => wide_format_bin(limbs, nbits, "b", " "),
      }
    }
  }
}

//------------------------------------------------------------------------
// Helper Functions (`pymtl3/datatypes/helpers.py` Parity)
//------------------------------------------------------------------------

//------------------------------------------------------------------------
// concat(*args)
//------------------------------------------------------------------------
// Concatenates bitvectors in MSB-to-LSB order: `concat(a, b)` places `a`
// in the upper bits and `b` in the lower bits. Supports arbitrary mixes
// of narrow/wide `Bits` and duck-typed objects with `.nbits` + `.uint()`.

#[pyfunction]
#[pyo3(signature = (*args))]
pub fn concat(args: &Bound<'_, PyTuple>) -> PyResult<Bits> {
  if args.is_empty() {
    return Err(PyValueError::new_err(
      "Only support 1 <= nbits < 1024, not 0",
    ));
  }

  // First pass: sum total output bitwidth.
  let mut total_bits: usize = 0;
  for item in args.iter() {
    if let Ok(b) = item.cast::<Bits>() {
      total_bits += b.borrow().nbits_raw() as usize;
    } else {
      let xnb: usize = item.getattr("nbits")?.extract()?;
      total_bits += xnb;
    }
  }

  if !(1..1024).contains(&total_bits) {
    return Err(PyValueError::new_err(format!(
      "Only support 1 <= nbits < 1024, not {}",
      total_bits
    )));
  }
  let total_u16 = total_bits as u16;

  // Fast path: result fits in <= 64 bits (single `u64` accumulator).
  if total_u16 <= 64 {
    let mut acc: u64 = 0;
    for item in args.iter() {
      if let Ok(b) = item.cast::<Bits>() {
        let br = b.borrow();
        let nb = br.nbits_raw();
        acc = if nb == 64 {
          br.val_u64()
        } else {
          (acc << nb) | br.val_u64()
        };
      } else {
        let nb: u16 = item.getattr("nbits")?.extract()?;
        let u: u64 = item.call_method0("uint")?.extract()?;
        acc = if nb == 64 { u } else { (acc << nb) | (u & mask64(nb)) };
      }
    }
    return Ok(Bits::from_u64_unchecked(total_u16, acc));
  }

  // Wide path: 65..=1023 bits. Walk arguments MSB-to-LSB, placing each
  // argument's limbs at `bit_pos` inside a zeroed limb array.
  let k = num_limbs(total_u16);
  let mut out = vec![0u64; k].into_boxed_slice();
  let mut bit_pos = total_bits;

  for item in args.iter() {
    if let Ok(b) = item.cast::<Bits>() {
      let br = b.borrow();
      let nb = br.nbits_raw() as usize;
      bit_pos -= nb;
      match br.view() {
        BitsView::Narrow(_, val) => {
          wide_or_shifted(&mut out, bit_pos, &[val]);
        }
        BitsView::Wide(_, limbs) => {
          wide_or_shifted(&mut out, bit_pos, limbs);
        }
      }
    } else {
      let nb: u16 = item.getattr("nbits")?.extract()?;
      bit_pos -= nb as usize;
      let u_obj = item.call_method0("uint")?;
      let pi = to_py_int(&u_obj)?;
      if nb <= 64 {
        let u = py_int_to_u64_checked(&pi, nb, false, true, "concat")?;
        wide_or_shifted(&mut out, bit_pos, &[u]);
      } else {
        let limbs =
          py_int_to_wide_checked(&pi, nb, false, true, "concat")?;
        wide_or_shifted(&mut out, bit_pos, &limbs);
      }
    }
  }
  mask_wide(&mut out, total_u16);
  Ok(Bits::from_wide_unchecked(total_u16, out))
}

//------------------------------------------------------------------------
// zext(value, new_width)
//------------------------------------------------------------------------
// Zero-extends `value` to `new_width` (an `int` returning base `Bits`, or
// a `BitsN` subclass returning an instance of `BitsN`).

#[pyfunction]
pub fn zext<'py>(
  py: Python<'py>,
  value: &Bound<'py, PyAny>,
  new_width: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
  if let Ok(pi) = new_width.cast::<PyInt>() {
    let target: i64 = pi.extract()?;
    if let Ok(b) = value.cast::<Bits>() {
      let br = b.borrow();
      let src_nb = br.nbits_raw();
      if target < src_nb as i64 {
        return Err(PyAssertionError::new_err(format!(
          "zext target {} < {}",
          target, src_nb
        )));
      }
      if !(1..1024).contains(&target) {
        return Err(PyValueError::new_err(format!(
          "Only support 1 <= nbits < 1024, not {}",
          target
        )));
      }
      let target_u16 = target as u16;
      let res = if target_u16 <= 64 {
        Bits::from_u64_unchecked(target_u16, br.val_u64())
      } else {
        let mut limbs =
          vec![0u64; num_limbs(target_u16)].into_boxed_slice();
        match br.view() {
          BitsView::Narrow(_, val) => limbs[0] = val,
          BitsView::Wide(_, src) => {
            limbs[..src.len()].copy_from_slice(src);
          }
        }
        Bits::from_wide_unchecked(target_u16, limbs)
      };
      return Ok(Py::new(py, res)?.into_bound(py).into_any());
    }
    let src_nb: i64 = value.getattr("nbits")?.extract()?;
    if target < src_nb {
      return Err(PyAssertionError::new_err(format!(
        "zext target {} < {}",
        target, src_nb
      )));
    }
    let u = value.call_method0("uint")?;
    return py.get_type::<Bits>().call1((target, u));
  }

  let cls = new_width.cast::<PyType>().map_err(|_| {
    PyAssertionError::new_err("new_width must be int or Bits subclass")
  })?;
  if !cls.is_subclass_of::<Bits>()? {
    return Err(PyAssertionError::new_err(
      "new_width must be int or Bits subclass",
    ));
  }
  let u = value.call_method0("uint")?;
  cls.call1((u,))
}

//------------------------------------------------------------------------
// sext(value, new_width)
//------------------------------------------------------------------------
// Sign-extends `value` to `new_width` (replicates MSB `src_nb - 1` into
// all upper bit positions up to `new_width - 1`).

#[pyfunction]
pub fn sext<'py>(
  py: Python<'py>,
  value: &Bound<'py, PyAny>,
  new_width: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
  if let Ok(pi) = new_width.cast::<PyInt>() {
    let target: i64 = pi.extract()?;
    if let Ok(b) = value.cast::<Bits>() {
      let br = b.borrow();
      let src_nb = br.nbits_raw();
      if target < src_nb as i64 {
        return Err(PyAssertionError::new_err(format!(
          "sext target {} < {}",
          target, src_nb
        )));
      }
      if !(1..1024).contains(&target) {
        return Err(PyValueError::new_err(format!(
          "Only support 1 <= nbits < 1024, not {}",
          target
        )));
      }
      let target_u16 = target as u16;
      let res = if target_u16 <= 64 {
        let v = br.val_u64();
        let sign = (v >> (src_nb - 1)) & 1;
        let ext = if sign != 0 {
          (v | !mask64(src_nb)) & mask64(target_u16)
        } else {
          v
        };
        Bits::from_u64_unchecked(target_u16, ext)
      } else {
        let sign = match br.view() {
          BitsView::Narrow(_, val) => ((val >> (src_nb - 1)) & 1) != 0,
          BitsView::Wide(_, src) => wide_sign_bit(src, src_nb),
        };
        let fill = if sign { u64::MAX } else { 0u64 };
        let mut limbs =
          vec![fill; num_limbs(target_u16)].into_boxed_slice();
        match br.view() {
          BitsView::Narrow(_, val) => {
            limbs[0] = if sign { val | !mask64(src_nb) } else { val };
          }
          BitsView::Wide(_, src) => {
            let k = src.len();
            limbs[..k].copy_from_slice(src);
            if sign {
              let rem = src_nb % 64;
              if rem != 0 {
                limbs[k - 1] |= !((1u64 << rem) - 1);
              }
            }
          }
        }
        mask_wide(&mut limbs, target_u16);
        Bits::from_wide_unchecked(target_u16, limbs)
      };
      return Ok(Py::new(py, res)?.into_bound(py).into_any());
    }
    let src_nb: i64 = value.getattr("nbits")?.extract()?;
    if target < src_nb {
      return Err(PyAssertionError::new_err(format!(
        "sext target {} < {}",
        target, src_nb
      )));
    }
    let iv = value.call_method0("int")?;
    return py.get_type::<Bits>().call1((target, iv));
  }

  let cls = new_width.cast::<PyType>().map_err(|_| {
    PyAssertionError::new_err("new_width must be int or Bits subclass")
  })?;
  if !cls.is_subclass_of::<Bits>()? {
    return Err(PyAssertionError::new_err(
      "new_width must be int or Bits subclass",
    ));
  }
  let iv = value.call_method0("int")?;
  cls.call1((iv,))
}

//------------------------------------------------------------------------
// trunc(value, new_width)
//------------------------------------------------------------------------
// Truncates `value` to its lowest `new_width` bits.

#[pyfunction]
pub fn trunc<'py>(
  py: Python<'py>,
  value: &Bound<'py, PyAny>,
  new_width: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
  if let Ok(pi) = new_width.cast::<PyInt>() {
    let target: i64 = pi.extract()?;
    if let Ok(b) = value.cast::<Bits>() {
      let br = b.borrow();
      let src_nb = br.nbits_raw();
      if target > src_nb as i64 {
        return Err(PyAssertionError::new_err(format!(
          "trunc target {} > {}",
          target, src_nb
        )));
      }
      if !(1..1024).contains(&target) {
        return Err(PyValueError::new_err(format!(
          "Only support 1 <= nbits < 1024, not {}",
          target
        )));
      }
      let target_u16 = target as u16;
      let res = if target_u16 <= 64 {
        Bits::from_u64_unchecked(
          target_u16,
          br.val_u64() & mask64(target_u16),
        )
      } else {
        let out_k = num_limbs(target_u16);
        let mut limbs =
          br.wide_limbs()[..out_k].to_vec().into_boxed_slice();
        mask_wide(&mut limbs, target_u16);
        Bits::from_wide_unchecked(target_u16, limbs)
      };
      return Ok(Py::new(py, res)?.into_bound(py).into_any());
    }
    let src_nb: i64 = value.getattr("nbits")?.extract()?;
    if target > src_nb {
      return Err(PyAssertionError::new_err(format!(
        "trunc target {} > {}",
        target, src_nb
      )));
    }
    let u = value.call_method0("uint")?;
    let kwargs = [("trunc_int", true)].into_py_dict(py)?;
    return py.get_type::<Bits>().call((target, u), Some(&kwargs));
  }

  let cls = new_width.cast::<PyType>().map_err(|_| {
    PyAssertionError::new_err("new_width must be int or Bits subclass")
  })?;
  if !cls.is_subclass_of::<Bits>()? {
    return Err(PyAssertionError::new_err(
      "new_width must be int or Bits subclass",
    ));
  }
  let u = value.call_method0("uint")?;
  let kwargs = [("trunc_int", true)].into_py_dict(py)?;
  cls.call((u,), Some(&kwargs))
}

//------------------------------------------------------------------------
// Bitwise Reductions (`reduce_and`, `reduce_or`, `reduce_xor`)
//------------------------------------------------------------------------

// Returns `Bits(1, 1)` iff all `nbits` bits are 1. Rejects plain `int`
// with `TypeError` (an `int` has no fixed bitwidth).
#[pyfunction]
pub fn reduce_and(val: &Bound<'_, PyAny>) -> PyResult<Bits> {
  if let Ok(b) = val.cast::<Bits>() {
    let br = b.borrow();
    let all_ones = match br.view() {
      BitsView::Narrow(nbits, val) => val == mask64(nbits),
      BitsView::Wide(nbits, limbs) => wide_is_all_ones(limbs, nbits),
    };
    return Ok(Bits::from_u64_unchecked(1, all_ones as u64));
  }
  let nbits: u16 = match val.getattr("nbits") {
    Ok(attr) => attr.extract()?,
    Err(_) => {
      return Err(PyTypeError::new_err("Cannot call reduce_and on int"))
    }
  };
  let pi = to_py_int(val)?;
  let py = val.py();
  let one = 1u8.into_pyobject(py)?;
  let mask = one
    .call_method1("__lshift__", (nbits,))?
    .call_method1("__sub__", (1u8,))?;
  Ok(Bits::from_u64_unchecked(1, pi.as_any().eq(&mask)? as u64))
}

// Returns `Bits(1, 1)` iff any bit is non-zero (also accepts plain `int`
// for parity with `helpers.py` and `helpers_test.py`).
#[pyfunction]
pub fn reduce_or(val: &Bound<'_, PyAny>) -> PyResult<Bits> {
  if let Ok(b) = val.cast::<Bits>() {
    return Ok(Bits::from_u64_unchecked(1, b.borrow().__bool__() as u64));
  }
  let pi = to_py_int(val)?;
  Ok(Bits::from_u64_unchecked(1, pi.is_truthy()? as u64))
}

// Returns odd-parity bit (`popcount(val) & 1`) using hardware `POPCNT`
// via Rust's `u64::count_ones()`.
#[pyfunction]
pub fn reduce_xor(val: &Bound<'_, PyAny>) -> PyResult<Bits> {
  if let Ok(b) = val.cast::<Bits>() {
    let br = b.borrow();
    let parity = match br.view() {
      BitsView::Narrow(_, val) => val.count_ones() & 1,
      BitsView::Wide(_, limbs) => {
        let mut acc = 0u64;
        for &w in limbs.iter() {
          acc ^= w;
        }
        acc.count_ones() & 1
      }
    };
    return Ok(Bits::from_u64_unchecked(1, parity as u64));
  }
  let pi = to_py_int(val)?;
  if let Ok(u) = pi.extract::<u64>() {
    return Ok(Bits::from_u64_unchecked(1, (u.count_ones() & 1) as u64));
  }
  let bl: usize = pi.call_method0("bit_length")?.extract()?;
  if bl == 0 {
    return Ok(Bits::from_u64_unchecked(1, 0));
  }
  let nbytes = bl.div_ceil(8);
  let bytes_obj = pi.call_method1("to_bytes", (nbytes, "little"))?;
  let bytes = bytes_obj.cast::<PyBytes>()?.as_bytes();
  let mut xor_byte = 0u8;
  for &byte in bytes {
    xor_byte ^= byte;
  }
  Ok(Bits::from_u64_unchecked(1, (xor_byte.count_ones() & 1) as u64))
}

//------------------------------------------------------------------------
// Fast Bytearray Helpers (`fast_bytearray_funcs.py` Parity)
//------------------------------------------------------------------------

// Reads `nbytes` little-endian bytes starting at `arr[addr]` into a
// `Bits(nbytes * 8)` value (used by PyMTL3 CL memory models).
#[pyfunction]
pub fn read_bytearray_bits(
  arr: &Bound<'_, PyAny>,
  addr: &Bound<'_, PyAny>,
  nbytes: usize,
) -> PyResult<Bits> {
  let nbits = nbytes * 8;
  if !(1..1024).contains(&nbits) {
    return Err(PyValueError::new_err(format!(
      "Only support 1 <= nbits < 1024, not {}",
      nbits
    )));
  }
  let begin: usize = to_py_int(addr)?.extract()?;
  let nbits_u16 = nbits as u16;

  // Fast path: direct contiguous slice read from Python `bytearray`.
  if let Ok(ba) = arr.cast::<PyByteArray>() {
    // SAFETY: The GIL is held for the lifetime of `ba` and no Python code
    // runs while `slice` is borrowed, so the bytearray buffer cannot
    // resize or be mutated concurrently.
    let slice = unsafe { ba.as_bytes() };
    if begin + nbytes > slice.len() {
      return Err(PyIndexError::new_err("bytearray index out of range"));
    }
    let sub = &slice[begin..begin + nbytes];
    if nbits_u16 <= 64 {
      let mut val = 0u64;
      for (i, &b) in sub.iter().enumerate() {
        val |= (b as u64) << (i * 8);
      }
      return Ok(Bits::from_u64_unchecked(nbits_u16, val));
    } else {
      let mut limbs = vec![0u64; num_limbs(nbits_u16)].into_boxed_slice();
      for (i, chunk) in sub.chunks(8).enumerate() {
        let mut w = 0u64;
        for (j, &b) in chunk.iter().enumerate() {
          w |= (b as u64) << (j * 8);
        }
        limbs[i] = w;
      }
      return Ok(Bits::from_wide_unchecked(nbits_u16, limbs));
    }
  }

  // Generic indexable fallback (e.g. Python `list` or custom buffer).
  if nbits_u16 <= 64 {
    let mut val = 0u64;
    for i in 0..nbytes {
      let b: u8 = arr.get_item(begin + i)?.extract()?;
      val |= (b as u64) << (i * 8);
    }
    Ok(Bits::from_u64_unchecked(nbits_u16, val))
  } else {
    let mut limbs = vec![0u64; num_limbs(nbits_u16)].into_boxed_slice();
    for i in 0..nbytes {
      let b: u8 = arr.get_item(begin + i)?.extract()?;
      limbs[i / 8] |= (b as u64) << ((i % 8) * 8);
    }
    Ok(Bits::from_wide_unchecked(nbits_u16, limbs))
  }
}

// Writes the lowest `nbytes` little-endian bytes of `data` (`Bits` or
// `int`) into `arr[addr .. addr + nbytes]`.
#[pyfunction]
pub fn write_bytearray_bits(
  arr: &Bound<'_, PyAny>,
  addr: &Bound<'_, PyAny>,
  nbytes: usize,
  data: &Bound<'_, PyAny>,
) -> PyResult<()> {
  let begin: usize = to_py_int(addr)?.extract()?;

  // Stack buffer avoids heap allocation for all transfers <= 128 bytes.
  let mut stack_bytes = [0u8; 128];
  let byte_slice: &[u8];
  let owned_bytes: Vec<u8>;

  if let Ok(b) = data.cast::<Bits>() {
    let br = b.borrow();
    if nbytes <= 128 {
      match br.view() {
        BitsView::Narrow(_, val) => {
          let v = val.to_le_bytes();
          let take = nbytes.min(8);
          stack_bytes[..take].copy_from_slice(&v[..take]);
        }
        BitsView::Wide(_, limbs) => {
          for (i, &w) in limbs.iter().enumerate() {
            let off = i * 8;
            if off >= nbytes {
              break;
            }
            let take = (nbytes - off).min(8);
            stack_bytes[off..off + take]
              .copy_from_slice(&w.to_le_bytes()[..take]);
          }
        }
      }
      byte_slice = &stack_bytes[..nbytes];
    } else {
      let mut v = vec![0u8; nbytes];
      match br.view() {
        BitsView::Narrow(_, val) => {
          v[..8].copy_from_slice(&val.to_le_bytes());
        }
        BitsView::Wide(_, limbs) => {
          for (i, &w) in limbs.iter().enumerate() {
            let off = i * 8;
            if off >= nbytes {
              break;
            }
            let take = (nbytes - off).min(8);
            v[off..off + take].copy_from_slice(&w.to_le_bytes()[..take]);
          }
        }
      }
      owned_bytes = v;
      byte_slice = &owned_bytes;
    }
  } else {
    let pi = to_py_int(data)?;
    if let Ok(u) = pi.extract::<u64>() {
      if nbytes <= 128 {
        let take = nbytes.min(8);
        stack_bytes[..take].copy_from_slice(&u.to_le_bytes()[..take]);
        byte_slice = &stack_bytes[..nbytes];
      } else {
        let mut v = vec![0u8; nbytes];
        v[..8].copy_from_slice(&u.to_le_bytes());
        owned_bytes = v;
        byte_slice = &owned_bytes;
      }
    } else {
      let py = data.py();
      let one = 1u8.into_pyobject(py)?;
      let mask = one
        .call_method1("__lshift__", (nbytes * 8,))?
        .call_method1("__sub__", (1u8,))?;
      let masked = pi.call_method1("__and__", (&mask,))?;
      let b_obj = masked.call_method1("to_bytes", (nbytes, "little"))?;
      owned_bytes = b_obj.cast::<PyBytes>()?.as_bytes().to_vec();
      byte_slice = &owned_bytes;
    }
  }

  if let Ok(ba) = arr.cast::<PyByteArray>() {
    // SAFETY: The GIL is held and all Python conversions finished above,
    // so no Python code can re-enter or resize `ba` during this copy.
    let slice = unsafe { ba.as_bytes_mut() };
    if begin + nbytes > slice.len() {
      return Err(PyIndexError::new_err("bytearray index out of range"));
    }
    slice[begin..begin + nbytes].copy_from_slice(byte_slice);
    return Ok(());
  }

  for (i, &b) in byte_slice.iter().enumerate() {
    arr.set_item(begin + i, b)?;
  }
  Ok(())
}
