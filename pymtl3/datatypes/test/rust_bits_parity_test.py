"""
=========================================================================
rust_bits_parity_test.py
=========================================================================
Differential parity test suite comparing Rust `pymtl3._rust.Bits`
against native pure-Python `PythonBits.Bits` across boundary bitwidths
(1..1023), operators, slicing, simulation ops, BitStruct interop,
helpers, error handling, and Hypothesis randomized inputs.

Author : Yanghui Ou
  Date : Dec 10, 2026
"""
import copy
import os
import pickle

from hypothesis import given, settings, strategies as st
import pytest

from pymtl3.datatypes import helpers as pymtl_helpers
from pymtl3.datatypes.bits_import import (
  Bits as ImportedBits,
  Bits1,
  Bits4,
  Bits8,
  Bits32,
  Bits64,
  Bits128,
  mk_bits,
)
from pymtl3.datatypes.bitstructs import bitstruct
from pymtl3.datatypes.PythonBits import Bits as PyBits

try:
  from pymtl3 import _rust
except ImportError:
  pytest.skip( "pymtl3._rust extension not built", allow_module_level=True )

RsBits = _rust.Bits

BOUNDARY_WIDTHS = [
  1, 2, 3, 4, 7, 8, 15, 16, 17, 31, 32, 33,
  63, 64, 65, 66, 127, 128, 129, 191, 192, 255, 256, 384, 512, 1022, 1023,
]

#-------------------------------------------------------------------------
# Helpers
#-------------------------------------------------------------------------

def assert_bits_eq( rb, pb ):
  assert rb.nbits == pb.nbits
  assert rb.uint() == pb.uint()
  assert rb.int() == pb.int()
  assert int( rb ) == int( pb )
  assert bool( rb ) == bool( pb )
  assert hash( rb ) == hash( pb )
  assert repr( rb ) == repr( pb )
  assert str( rb ) == str( pb )
  assert rb.hex() == pb.hex()
  assert rb.oct() == pb.oct()
  assert rb.bin() == pb.bin()
  assert rb.to_vcd_str() == pb.to_vcd_str()

def run_both_expect_same( fn_rs, fn_py ):
  rs_err = None
  py_err = None
  rs_val = None
  py_val = None
  try:
    rs_val = fn_rs()
  except Exception as e:
    rs_err = e
  try:
    py_val = fn_py()
  except Exception as e:
    py_err = e

  if rs_err is not None or py_err is not None:
    assert rs_err is not None, (
      f"Python raised {type(py_err).__name__}({py_err}) "
      f"but Rust returned {rs_val!r}"
    )
    assert py_err is not None, (
      f"Rust raised {type(rs_err).__name__}({rs_err}) "
      f"but Python returned {py_val!r}"
    )
    assert type( rs_err ) is type( py_err ), (
      f"Exception mismatch: Rust {type(rs_err).__name__}({rs_err}) "
      f"vs Python {type(py_err).__name__}({py_err})"
    )
    return

  if isinstance( py_val, PyBits ):
    assert isinstance( rs_val, RsBits )
    assert_bits_eq( rs_val, py_val )
  else:
    assert rs_val == py_val

#-------------------------------------------------------------------------
# Backend selection check
#-------------------------------------------------------------------------

def test_backend_selection():
  if os.getenv("PYMTL_BITS") == "1":
    assert ImportedBits is PyBits
  else:
    assert ImportedBits is RsBits

#-------------------------------------------------------------------------
# Construction, bounds, huge ints, trunc_int, invalid args
#-------------------------------------------------------------------------

@pytest.mark.parametrize( "nbits", BOUNDARY_WIDTHS )
def test_construction_boundaries( nbits ):
  up = (1 << nbits) - 1
  lo = -1 if nbits == 1 else -(1 << (nbits - 1))

  assert_bits_eq( RsBits( nbits ), PyBits( nbits ) )

  for v in [ 0, 1, up, up - 1, lo, lo + 1, -1, True, False, 1 << (nbits - 1) ]:
    if lo <= v <= up:
      assert_bits_eq( RsBits( nbits, v ), PyBits( nbits, v ) )

  for bad in [ up + 1, up + (1 << 100), lo - 1, lo - (1 << 100),
               1 << 2000, -(1 << 2000) ]:
    run_both_expect_same(
      lambda b=bad: RsBits( nbits, b ),
      lambda b=bad: PyBits( nbits, b ),
    )
    assert_bits_eq(
      RsBits( nbits, bad, trunc_int=True ),
      PyBits( nbits, bad, trunc_int=True ),
    )
    assert_bits_eq(
      RsBits( nbits, bad, True ),
      PyBits( nbits, bad, True ),
    )

  rb = RsBits( nbits, up )
  pb = PyBits( nbits, up )
  assert_bits_eq( RsBits( nbits, rb ), PyBits( nbits, pb ) )

  if os.getenv("PYMTL_BITS") != "1":
    BN = mk_bits( nbits )
    bn = BN( up )
    assert isinstance( bn, BN )
    assert isinstance( bn, RsBits )
    assert bn.nbits == nbits
    assert BN.nbits == nbits
    assert_bits_eq( bn, pb )

  other_nb = 2 if nbits == 1 else nbits - 1
  run_both_expect_same(
    lambda: RsBits( nbits, RsBits( other_nb, 1 ) ),
    lambda: PyBits( nbits, PyBits( other_nb, 1 ) ),
  )
  run_both_expect_same(
    lambda: RsBits( nbits, RsBits( other_nb, 1 ), trunc_int=True ),
    lambda: PyBits( nbits, PyBits( other_nb, 1 ), trunc_int=True ),
  )

def test_construction_invalid_nbits_and_types():
  for bad_nb in [ -10, -1, 0, 1024, 2048, 1 << 100 ]:
    run_both_expect_same(
      lambda n=bad_nb: RsBits( n ),
      lambda n=bad_nb: PyBits( n ),
    )

  run_both_expect_same( lambda: RsBits( 4, None ),   lambda: PyBits( 4, None )   )
  run_both_expect_same( lambda: RsBits( 128, None ), lambda: PyBits( 128, None ) )

  assert_bits_eq( RsBits( 8, "42" ), PyBits( 8, "42" ) )
  assert_bits_eq( RsBits( 8, 3.9 ),  PyBits( 8, 3.9 )  )
  big_s = "123456789012345678901234567890"
  assert_bits_eq( RsBits( 128, big_s ), PyBits( 128, big_s ) )
  run_both_expect_same(
    lambda: RsBits( 8, "notanint" ),
    lambda: PyBits( 8, "notanint" ),
  )
  run_both_expect_same(
    lambda: RsBits( 128, "notanint" ),
    lambda: PyBits( 128, "notanint" ),
  )

  assert_bits_eq( RsBits( RsBits( 4, 8 ), 5 ),   PyBits( PyBits( 4, 8 ), 5 )   )
  assert_bits_eq( RsBits( RsBits( 8, 100 ), 5 ), PyBits( PyBits( 8, 100 ), 5 ) )

#-------------------------------------------------------------------------
# Arithmetic, bitwise, shift, reflected, and comparison operators
#-------------------------------------------------------------------------

@pytest.mark.parametrize( "nbits", BOUNDARY_WIDTHS )
def test_operators_boundary_values( nbits ):
  up = (1 << nbits) - 1
  vals = sorted( set([
    0, 1, up,
    up >> 1,
    1 << (nbits - 1),
    (1 << (nbits - 1)) - 1 if nbits > 1 else 0,
    0x5555555555555555555555555555555555 & up,
    0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa & up,
  ]) )

  for a in vals:
    ra = RsBits( nbits, a )
    pa = PyBits( nbits, a )
    assert_bits_eq( ~ra, ~pa )

    for b in vals:
      rb = RsBits( nbits, b )
      pb = PyBits( nbits, b )

      assert_bits_eq( ra + rb,  pa + pb  )
      assert_bits_eq( ra - rb,  pa - pb  )
      assert_bits_eq( ra * rb,  pa * pb  )
      assert_bits_eq( ra & rb,  pa & pb  )
      assert_bits_eq( ra | rb,  pa | pb  )
      assert_bits_eq( ra ^ rb,  pa ^ pb  )
      assert_bits_eq( ra << rb, pa << pb )
      assert_bits_eq( ra >> rb, pa >> pb )
      run_both_expect_same( lambda: ra // rb, lambda: pa // pb )
      run_both_expect_same( lambda: ra % rb,  lambda: pa % pb  )

      assert_bits_eq( ra == rb, pa == pb )
      assert_bits_eq( ra != rb, pa != pb )
      assert_bits_eq( ra < rb,  pa < pb  )
      assert_bits_eq( ra <= rb, pa <= pb )
      assert_bits_eq( ra > rb,  pa > pb  )
      assert_bits_eq( ra >= rb, pa >= pb )

      assert_bits_eq( ra + b,  pa + b  )
      assert_bits_eq( b + ra,  b + pa  )
      assert_bits_eq( ra - b,  pa - b  )
      assert_bits_eq( b - ra,  b - pa  )
      assert_bits_eq( ra * b,  pa * b  )
      assert_bits_eq( b * ra,  b * pa  )
      assert_bits_eq( ra & b,  pa & b  )
      assert_bits_eq( b & ra,  b & pa  )
      assert_bits_eq( ra | b,  pa | b  )
      assert_bits_eq( b | ra,  b | pa  )
      assert_bits_eq( ra ^ b,  pa ^ b  )
      assert_bits_eq( b ^ ra,  b ^ pa  )
      assert_bits_eq( ra << b, pa << b )
      if b < 10000:
        assert_bits_eq( ra >> b, pa >> b )
      run_both_expect_same( lambda: ra // b, lambda: pa // b )
      run_both_expect_same( lambda: b // ra, lambda: b // pa )
      run_both_expect_same( lambda: ra % b,  lambda: pa % b  )
      run_both_expect_same( lambda: b % ra,  lambda: b % pa  )

      assert_bits_eq( ra == b, pa == b )
      assert_bits_eq( b == ra, b == pa )
      assert_bits_eq( ra != b, pa != b )
      assert_bits_eq( b != ra, b != pa )
      assert_bits_eq( ra < b,  pa < b  )
      assert_bits_eq( b < ra,  b < pa  )
      assert_bits_eq( ra <= b, pa <= b )
      assert_bits_eq( b <= ra, b <= pa )
      assert_bits_eq( ra > b,  pa > b  )
      assert_bits_eq( b > ra,  b > pa  )
      assert_bits_eq( ra >= b, pa >= b )
      assert_bits_eq( b >= ra, b >= pa )

@pytest.mark.parametrize( "nbits", [ 1, 4, 64, 65, 128, 256 ] )
def test_operator_error_parity( nbits ):
  up       = (1 << nbits) - 1
  ra       = RsBits( nbits, 1 )
  pa       = PyBits( nbits, 1 )
  other_nb = 2 if nbits == 1 else nbits - 1
  rw       = RsBits( other_nb, 1 )
  pw       = PyBits( other_nb, 1 )

  ops = [
    lambda x, y: x + y,
    lambda x, y: x - y,
    lambda x, y: x * y,
    lambda x, y: x // y,
    lambda x, y: x % y,
    lambda x, y: x & y,
    lambda x, y: x | y,
    lambda x, y: x ^ y,
    lambda x, y: x << y,
    lambda x, y: x >> y,
    lambda x, y: x == y,
    lambda x, y: x != y,
    lambda x, y: x < y,
    lambda x, y: x <= y,
    lambda x, y: x > y,
    lambda x, y: x >= y,
  ]

  for op in ops:
    run_both_expect_same( lambda o=op: o( ra, rw ),       lambda o=op: o( pa, pw )       )
    run_both_expect_same( lambda o=op: o( ra, -1 ),       lambda o=op: o( pa, -1 )       )
    run_both_expect_same( lambda o=op: o( ra, up + 1 ),   lambda o=op: o( pa, up + 1 )   )
    run_both_expect_same(
      lambda o=op: o( ra, 1 << 2000 ),
      lambda o=op: o( pa, 1 << 2000 ),
    )
    for bad in [ None, "abc", object() ]:
      run_both_expect_same(
        lambda o=op, b=bad: o( ra, b ),
        lambda o=op, b=bad: o( pa, b ),
      )

  rops = [
    lambda x, y: y + x,
    lambda x, y: y - x,
    lambda x, y: y * x,
    lambda x, y: y // x,
    lambda x, y: y % x,
    lambda x, y: y & x,
    lambda x, y: y | x,
    lambda x, y: y ^ x,
  ]
  for op in rops:
    run_both_expect_same( lambda o=op: o( ra, -1 ),     lambda o=op: o( pa, -1 )     )
    run_both_expect_same( lambda o=op: o( ra, up + 1 ), lambda o=op: o( pa, up + 1 ) )
    run_both_expect_same(
      lambda o=op: o( ra, 1 << 2000 ),
      lambda o=op: o( pa, 1 << 2000 ),
    )

#-------------------------------------------------------------------------
# Indexing, slicing, and self-aliasing
#-------------------------------------------------------------------------

@pytest.mark.parametrize( "nbits", [ 1, 4, 32, 64, 65, 128, 193, 512 ] )
def test_getitem_setitem_narrow_and_wide( nbits ):
  seed = ((1 << nbits) - 1) & int( "deadbeefcafebabe0123456789abcdef" * 8, 16 )
  ra   = RsBits( nbits, seed )
  pa   = PyBits( nbits, seed )

  idxs = sorted( set([
    0, nbits - 1, nbits // 2, min( 63, nbits - 1 ), min( 64, nbits - 1 ),
  ]) )
  for i in idxs:
    assert_bits_eq( ra[i], pa[i] )
    assert_bits_eq( ra[RsBits( 16, i )], pa[PyBits( 16, i )] )

  for bad_i in [ -1, nbits, nbits + 10, 1 << 100 ]:
    run_both_expect_same( lambda idx=bad_i: ra[idx], lambda idx=bad_i: pa[idx] )
    run_both_expect_same(
      lambda idx=bad_i: ra.__setitem__( idx, 1 ),
      lambda idx=bad_i: pa.__setitem__( idx, 1 ),
    )

  for i in idxs:
    for v in [ 0, 1, -1 ]:
      ra[i] = v
      pa[i] = v
      assert_bits_eq( ra, pa )
    ra[i] = RsBits( 1, 0 )
    pa[i] = PyBits( 1, 0 )
    assert_bits_eq( ra, pa )
    for bad_v in [ 2, -2, 1 << 100 ]:
      run_both_expect_same(
        lambda idx=i, bv=bad_v: ra.__setitem__( idx, bv ),
        lambda idx=i, bv=bad_v: pa.__setitem__( idx, bv ),
      )
    run_both_expect_same(
      lambda idx=i: ra.__setitem__( idx, RsBits( 2, 1 ) ),
      lambda idx=i: pa.__setitem__( idx, PyBits( 2, 1 ) ),
    )

  slice_bounds = [ (None, None), (0, nbits) ]
  if nbits >= 4:
    slice_bounds += [ (0, 1), (1, 3), (None, nbits - 1), (1, None) ]
  if nbits >= 65:
    slice_bounds += [ (60, 65), (0, 65), (1, 65), (63, 65), (64, 65) ]
  if nbits >= 128:
    slice_bounds += [ (0, 64), (64, 128), (3, 127), (60, 128), (1, 128), (30, 100) ]
  if nbits >= 193:
    slice_bounds += [ (61, 190), (0, 193), (64, 192), (128, 193) ]

  for lo, hi in slice_bounds:
    sl   = slice( lo, hi )
    w    = (nbits if hi is None else hi) - (0 if lo is None else lo)
    fill = ((1 << w) - 1) & int( "a55a5aa5123456789abcdef0fedcba98" * 8, 16 )
    assert_bits_eq( ra[sl], pa[sl] )

    ra[sl] = RsBits( w, fill )
    pa[sl] = PyBits( w, fill )
    assert_bits_eq( ra, pa )

    ra[sl] = fill ^ 1
    pa[sl] = fill ^ 1
    assert_bits_eq( ra, pa )

    ra[sl] = -1
    pa[sl] = -1
    assert_bits_eq( ra, pa )

    run_both_expect_same(
      lambda s=sl, ww=w: ra.__setitem__( s, 1 << ww ),
      lambda s=sl, ww=w: pa.__setitem__( s, 1 << ww ),
    )
    wrong_w = 2 if w == 1 else w - 1
    run_both_expect_same(
      lambda s=sl, ww=wrong_w: ra.__setitem__( s, RsBits( ww, 0 ) ),
      lambda s=sl, ww=wrong_w: pa.__setitem__( s, PyBits( ww, 0 ) ),
    )

  run_both_expect_same( lambda: ra[0:nbits:1], lambda: pa[0:nbits:1] )
  run_both_expect_same( lambda: ra[-1:nbits],  lambda: pa[-1:nbits]  )
  run_both_expect_same( lambda: ra[0:nbits + 1], lambda: pa[0:nbits + 1] )
  if nbits >= 2:
    run_both_expect_same( lambda: ra[1:1],     lambda: pa[1:1]     )
    run_both_expect_same( lambda: ra[nbits:1], lambda: pa[nbits:1] )

def test_self_aliasing():
  for nbits in [ 1, 8, 64, 65, 128 ]:
    val = (1 << nbits) - 1
    rb  = RsBits( nbits, val )
    rb @= rb
    assert rb.uint() == val
    rb <<= rb
    rb._flip()
    assert rb.uint() == val
    rb[:] = rb
    assert rb.uint() == val

  b1    = RsBits( 1, 1 )
  b1[0] = b1
  assert b1 == 1
  b1[b1 - 1] = b1
  assert b1 == 1

#-------------------------------------------------------------------------
# Simulation ops (@=, <<=, _flip) + BitStruct interop
#-------------------------------------------------------------------------

def test_simulation_ops_and_bitstruct_interop():
  @bitstruct
  class NarrowMsg:
    a : Bits8
    b : Bits8

  @bitstruct
  class WideMsg:
    x : Bits128
    y : Bits32
    z : Bits8

  r16 = RsBits( 16, 0 )
  p16 = PyBits( 16, 0 )
  nm  = NarrowMsg( 0x12, 0x34 )
  r16 @= nm
  p16 @= nm
  assert_bits_eq( r16, p16 )
  assert r16 == 0x1234

  nm2 = NarrowMsg( 0xab, 0xcd )
  r16 <<= nm2
  p16 <<= nm2
  assert_bits_eq( r16, p16 )
  r16._flip()
  p16._flip()
  assert_bits_eq( r16, p16 )
  assert r16 == 0xabcd

  r168 = RsBits( 168, 0 )
  p168 = PyBits( 168, 0 )
  wm   = WideMsg( 0x1234567890abcdef_fedcba0987654321, 0xdeadbeef, 0x5a )
  r168 @= wm
  p168 @= wm
  assert_bits_eq( r168, p168 )

  wm2 = WideMsg( 0xaaaaaaaaaaaaaaaa_5555555555555555, 0x11223344, 0xff )
  r168 <<= wm2
  p168 <<= wm2
  assert_bits_eq( r168, p168 )
  r168._flip()
  p168._flip()
  assert_bits_eq( r168, p168 )

  for nbits in [ 1, 8, 64, 65, 128 ]:
    lo = -1 if nbits == 1 else -(1 << (nbits - 1))
    up = (1 << nbits) - 1
    r  = RsBits( nbits, 0 )
    p  = PyBits( nbits, 0 )
    r @= lo
    p @= lo
    assert_bits_eq( r, p )
    r <<= -1
    p <<= -1
    r._flip()
    p._flip()
    assert_bits_eq( r, p )
    run_both_expect_same(
      lambda: r.__imatmul__( up + 1 ), lambda: p.__imatmul__( up + 1 ),
    )
    run_both_expect_same(
      lambda: r.__imatmul__( lo - 1 ), lambda: p.__imatmul__( lo - 1 ),
    )
    run_both_expect_same(
      lambda: r.__ilshift__( up + 1 ), lambda: p.__ilshift__( up + 1 ),
    )
    run_both_expect_same(
      lambda: r.__ilshift__( lo - 1 ), lambda: p.__ilshift__( lo - 1 ),
    )

#-------------------------------------------------------------------------
# Copy, deepcopy, pickle, to_bits
#-------------------------------------------------------------------------

@pytest.mark.parametrize( "nbits", [ 1, 8, 64, 65, 128, 512 ] )
def test_copy_deepcopy_pickle( nbits ):
  val = ((1 << nbits) - 1) & int( "cafe1234dead5678beef9abc" * 8, 16 )
  a   = RsBits( nbits, val )
  assert a.to_bits() is a

  for c in [ a.clone(), copy.copy( a ), copy.deepcopy( a ),
             pickle.loads( pickle.dumps( a ) ) ]:
    assert c is not a
    assert c == a
    assert c.nbits == nbits

  if os.getenv("PYMTL_BITS") != "1":
    BN          = mk_bits( nbits )
    bn          = BN( val )
    bn_unpicked = pickle.loads( pickle.dumps( bn ) )
    assert type( bn_unpicked ) is BN
    assert bn_unpicked == bn

#-------------------------------------------------------------------------
# Helper functions (concat, zext, sext, trunc, reduce_*, bytearray)
#-------------------------------------------------------------------------

def test_helpers_narrow_and_wide():
  a = RsBits( 32, 0xdeadbeef )
  b = RsBits( 32, 0xcafebabe )
  c = RsBits( 1, 1 )
  d = RsBits( 128, 0x1234567890abcdef_0123456789abcdef )

  res = _rust.concat( a, b, c, d )
  exp = (0xdeadbeef << 161) | (0xcafebabe << 129) | (1 << 128) | d.uint()
  assert_bits_eq( res, PyBits( 193, exp ) )
  assert_bits_eq( _rust.concat( a, b ), PyBits( 64, (0xdeadbeef << 32) | 0xcafebabe ) )

  assert_bits_eq( _rust.zext( RsBits( 8, 0x8f ), 16 ),  PyBits( 16, 0x8f )  )
  assert_bits_eq( _rust.zext( RsBits( 8, 0x8f ), 128 ), PyBits( 128, 0x8f ) )
  assert_bits_eq(
    _rust.zext( RsBits( 65, (1 << 64) | 5 ), 130 ),
    PyBits( 130, (1 << 64) | 5 ),
  )

  assert_bits_eq( _rust.sext( RsBits( 8, 0x8f ), 16 ),       PyBits( 16, -113 )       )
  assert_bits_eq( _rust.sext( RsBits( 8, 0x7f ), 16 ),       PyBits( 16, 0x7f )       )
  assert_bits_eq( _rust.sext( RsBits( 8, 0x8f ), 128 ),      PyBits( 128, -113 )      )
  assert_bits_eq( _rust.sext( RsBits( 64, 1 << 63 ), 128 ),  PyBits( 128, -(1 << 63) ) )
  assert_bits_eq( _rust.sext( RsBits( 65, 1 << 64 ), 130 ),  PyBits( 130, -(1 << 64) ) )
  assert_bits_eq( _rust.sext( RsBits( 65, 5 ), 130 ),        PyBits( 130, 5 )         )

  assert_bits_eq( _rust.trunc( d, 32 ), PyBits( 32, 0x89abcdef ) )
  assert_bits_eq( _rust.trunc( d, 65 ), PyBits( 65, d.uint() & ((1 << 65) - 1) ) )

  if os.getenv("PYMTL_BITS") != "1":
    z_cls = pymtl_helpers.zext( RsBits( 8, 0x8f ), Bits128 )
    s_cls = pymtl_helpers.sext( RsBits( 8, 0xff ), Bits128 )
    t_cls = pymtl_helpers.trunc( d, Bits32 )
    assert isinstance( z_cls, Bits128 ) and z_cls == 0x8f
    assert isinstance( s_cls, Bits128 ) and s_cls == (1 << 128) - 1
    assert isinstance( t_cls, Bits32  ) and t_cls == 0x89abcdef
    for fn in [
      pymtl_helpers.reduce_and, pymtl_helpers.reduce_or, pymtl_helpers.reduce_xor,
    ]:
      assert isinstance( fn( RsBits( 8, 0xff ) ), Bits1 )

  assert _rust.reduce_and( RsBits( 129, (1 << 129) - 1 ) ) == 1
  assert _rust.reduce_and( RsBits( 129, (1 << 129) - 2 ) ) == 0
  assert _rust.reduce_or(  RsBits( 129, 0 )              ) == 0
  assert _rust.reduce_or(  RsBits( 129, 1 << 128 )       ) == 1
  assert _rust.reduce_xor( RsBits( 129, (1 << 128) | 3 ) ) == 1
  assert _rust.reduce_xor( RsBits( 129, (1 << 128) | 1 ) ) == 0
  with pytest.raises( TypeError ):
    _rust.reduce_and( 5 )
  assert _rust.reduce_or( 5 )      == 1
  assert _rust.reduce_or( 0 )      == 0
  assert _rust.reduce_xor( 0b1011 ) == 1

  buf    = bytearray( 64 )
  val32  = RsBits( 32, 0x12345678 )
  val128 = RsBits( 128, 0xdeadbeefcafebabe_0123456789abcdef )
  _rust.write_bytearray_bits( buf, 4, 4, val32 )
  assert _rust.read_bytearray_bits( buf, 4, 4 ) == val32
  _rust.write_bytearray_bits( buf, 16, 16, val128 )
  assert _rust.read_bytearray_bits( buf, 16, 16 ) == val128

#-------------------------------------------------------------------------
# Knuth Algorithm D add-back & normalization edge cases
#-------------------------------------------------------------------------

def test_knuth_d_addback_and_wide_div_edges():
  cases = [
    ( 160, 0x7fffffff_80000001_00000000_00000000,
           0x80000000_ffffffff_ffffffff ),
    ( 128, (1 << 128) - 1, (1 << 127) | 1 ),
    ( 128, (1 << 128) - 1, (1 << 96) | 0xffffffff_ffffffff ),
    ( 192, (1 << 191) - 1, (1 << 96) | 0xffffffff_ffffffff_ffffffff ),
    ( 256, ((1 << 128) + 3) * ((1 << 120) + 7), (1 << 128) + 3 ),
    ( 256, ((1 << 128) + 3) * ((1 << 120) + 7) - 1, (1 << 128) + 3 ),
    ( 1023, (1 << 1023) - 1, (1 << 512) - 1 ),
    ( 1023, (1 << 1023) - 1, (1 << 511) | 0xdeadbeef ),
  ]
  for nbits, a, b in cases:
    ra = RsBits( nbits, a )
    rb = RsBits( nbits, b )
    pa = PyBits( nbits, a )
    pb = PyBits( nbits, b )
    assert_bits_eq( ra // rb, pa // pb )
    assert_bits_eq( ra % rb,  pa % pb  )
    assert_bits_eq( a // rb,  a // pb  )
    assert_bits_eq( a % rb,   a % pb   )

#-------------------------------------------------------------------------
# Hypothesis differential fuzzing
#-------------------------------------------------------------------------

@st.composite
def width_and_pair( draw ):
  nbits = draw( st.sampled_from([
    1, 2, 3, 7, 8, 15, 32, 63, 64, 65, 100, 127, 128, 129, 255, 256, 512,
  ]) )
  up = (1 << nbits) - 1
  a  = draw( st.integers( min_value=0, max_value=up ) )
  b  = draw( st.integers( min_value=0, max_value=up ) )
  return nbits, a, b

@given( data=width_and_pair() )
@settings( max_examples=200, deadline=None )
def test_hypothesis_differential_ops( data ):
  nbits, a, b = data
  ra, rb = RsBits( nbits, a ), RsBits( nbits, b )
  pa, pb = PyBits( nbits, a ), PyBits( nbits, b )

  assert_bits_eq( ra,       pa       )
  assert_bits_eq( ~ra,      ~pa      )
  assert_bits_eq( ra + rb,  pa + pb  )
  assert_bits_eq( ra - rb,  pa - pb  )
  assert_bits_eq( ra * rb,  pa * pb  )
  assert_bits_eq( ra & rb,  pa & pb  )
  assert_bits_eq( ra | rb,  pa | pb  )
  assert_bits_eq( ra ^ rb,  pa ^ pb  )
  assert_bits_eq( ra == rb, pa == pb )
  assert_bits_eq( ra != rb, pa != pb )
  assert_bits_eq( ra < rb,  pa < pb  )
  assert_bits_eq( ra <= rb, pa <= pb )
  assert_bits_eq( ra > rb,  pa > pb  )
  assert_bits_eq( ra >= rb, pa >= pb )

  if b != 0:
    assert_bits_eq( ra // rb, pa // pb )
    assert_bits_eq( ra % rb,  pa % pb  )
  if a != 0:
    assert_bits_eq( b // ra, b // pa )
    assert_bits_eq( b % ra,  b % pa  )

  sh = b % (nbits + 5)
  if sh <= (1 << nbits) - 1:
    assert_bits_eq( ra << sh, pa << sh )
    assert_bits_eq( ra >> sh, pa >> sh )

@given(
  nbits      = st.sampled_from([ 4, 17, 64, 65, 128, 193, 300 ]),
  seed       = st.integers( min_value=0, max_value=(1 << 300) - 1 ),
  start_frac = st.floats( min_value=0.0, max_value=0.95 ),
  len_frac   = st.floats( min_value=0.01, max_value=1.0 ),
  rhs_seed   = st.integers( min_value=0, max_value=(1 << 300) - 1 ),
)
@settings( max_examples=150, deadline=None )
def test_hypothesis_differential_slices( nbits, seed, start_frac, len_frac, rhs_seed ):
  mask  = (1 << nbits) - 1
  ra    = RsBits( nbits, seed & mask )
  pa    = PyBits( nbits, seed & mask )
  start = min( nbits - 1, int( start_frac * nbits ) )
  max_l = nbits - start
  width = max( 1, min( max_l, int( len_frac * max_l ) + 1 ) )
  stop  = start + width

  assert_bits_eq( ra[start:stop], pa[start:stop] )

  rhs_val = rhs_seed & ((1 << width) - 1)
  ra[start:stop] = RsBits( width, rhs_val )
  pa[start:stop] = PyBits( width, rhs_val )
  assert_bits_eq( ra, pa )
