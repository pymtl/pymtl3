"""
========================================================================
CppSim_test.py
========================================================================
Comprehensive correctness and equivalence tests for CppSimPassGroup and
CppCompiledPassGroup vs PyMTL3's original DefaultPassGroup.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import pytest

from pymtl3 import *
from pymtl3.datatypes import Bits
from pymtl3.datatypes._cpp_ext import load_cpp_ext
from pymtl3.dsl.errors import UpblkCyclicError

try:
  _cpp_ext = load_cpp_ext()
except ImportError:
  pytest.skip(
      "_pymtl3_cpp_sim extension not built; run "
      "`python pymtl3/passes/sim_cpp/build.py` to enable C++ sim tests",
      allow_module_level=True,
  )

_HAS_CPP_BITS = issubclass(Bits, _cpp_ext.Bits)
from pymtl3.passes.sim_cpp import (
    CppCompiledPassGroup,
    CppGenDAGPass,
    CppPrepareSimPass,
    CppSchedulePass,
    CppSimPassGroup,
)

from examples.ex02_cksum.ChecksumFL import checksum
from examples.ex02_cksum.ChecksumRTL import ChecksumRTL
from examples.ex02_cksum.utils import words_to_b128
from examples.ex03_proc.NullXcel import NullXcelRTL
from examples.ex03_proc.ProcCL import ProcCL
from examples.ex03_proc.ProcRTL import ProcRTL
from examples.ex03_proc.test.harness import TestHarness
from examples.ex03_proc.ubmark.proc_ubmark_cksum_roll import ubmark_cksum_roll
from examples.ex03_proc.ubmark.proc_ubmark_vvadd_opt import ubmark_vvadd_opt
from examples.ex03_proc.ubmark.proc_ubmark_vvadd_unopt import ubmark_vvadd_unopt


PASS_GROUPS = [
    CppSimPassGroup,
    pytest.param(
        CppCompiledPassGroup,
        marks=pytest.mark.skipif(
            not _HAS_CPP_BITS,
            reason="CppCompiledPassGroup requires PYMTL_CPP_BITS=1",
        ),
    ),
]


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_false_cyclic_dependency_and_hybrid_scc(pg_cls):
  class Top(Component):
    def construct(s):
      s.a = Wire(32)
      s.b = Wire(32)
      s.c = Wire(32)
      s.d = Wire(32)
      s.e = Wire(32)
      s.f = Wire(32)
      s.g = Wire(32)
      s.h = Wire(32)
      s.i = Wire(32)
      s.j = Wire(32)

      @update
      def up1():
        s.a @= 10 + s.i
        s.b @= s.d + 1

      @update
      def up2():
        s.c @= s.a + 1
        s.e @= s.d + 1

      @update
      def up3():
        s.d @= s.c + 1

      @update
      def up4():
        s.f @= s.d + 1

      @update
      def up5():
        s.g @= s.c + 1
        s.h @= s.j + 1

      @update
      def up6():
        s.i @= s.i + 1

      @update
      def up7():
        s.j @= s.g + 1

  ref = Top()
  ref.apply(DefaultPassGroup())
  ref.sim_reset()

  dut = Top()
  dut.apply(pg_cls())
  dut.sim_reset()

  for _ in range(10):
    ref.sim_tick()
    dut.sim_tick()
    for name in ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j"):
      assert getattr(dut, name) == getattr(ref, name)


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_pure_rtl_combinational_loop_error(pg_cls):
  class Top(Component):
    def construct(s):
      s.b = Wire(32)
      s.c = Wire(32)
      s.d = Wire(32)

      @update
      def up1():
        s.b @= s.d + 1

      @update
      def up2():
        s.c @= s.b + 1

      @update
      def up3():
        s.d @= s.c + 1

  dut = Top()
  dut.apply(pg_cls())
  with pytest.raises(UpblkCyclicError):
    dut.sim_reset()


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_sequential_break_loop(pg_cls):
  class Top(Component):
    def construct(s):
      s.b = Wire(Bits32)
      s.c = Wire(Bits32)

      @update
      def up1():
        s.b @= s.c + 1

      @update_ff
      def up2():
        if s.reset:
          s.c <<= 0
        else:
          s.c <<= s.b + 1

  ref = Top()
  ref.apply(DefaultPassGroup())
  ref.sim_reset()

  dut = Top()
  dut.apply(pg_cls())
  dut.sim_reset()

  for _ in range(20):
    ref.sim_tick()
    dut.sim_tick()
    assert dut.b == ref.b
    assert dut.c == ref.c
  assert dut.c == 40


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_very_deep_dag_2000(pg_cls):
  class Inner(Component):
    def construct(s):
      s.in_ = InPort(32)
      s.out = OutPort(32)

      @update
      def up():
        s.out @= s.in_ + 1

  class Top(Component):
    def construct(s, N=2000):
      s.in_ = InPort(32)
      s.out = OutPort(32)
      s.inners = [Inner() for _ in range(N)]
      s.inners[0].in_ //= s.in_
      for i in range(N - 1):
        s.inners[i].out //= s.inners[i + 1].in_
      s.out //= s.inners[-1].out

  dut = Top(N=2000)
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.in_ @= 42
  dut.sim_eval_combinational()
  assert dut.out == 2042
  dut.sim_tick()
  assert dut.out == 2042


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_bitstruct_and_nested_list_fields(pg_cls):
  @bitstruct
  class SomeMsgA:
    a: [Bits8, Bits8]
    b: [Bits32, Bits32]

  @bitstruct
  class SomeMsgB:
    msg_a: [SomeMsgA, SomeMsgA]
    b: [Bits32, Bits32]

  class Top(Component):
    def construct(s):
      s.struct = [Wire(SomeMsgB) for _ in range(2)]
      s.a = Wire(32)
      s.b = Wire(32)

      @update
      def up_out():
        s.struct[0].msg_a[1].b[1] @= 8
        s.struct[1].msg_a[0].b[0] @= 13
        s.b @= s.a + 1

      @update
      def up_abcd():
        s.a @= s.struct[0].msg_a[1].b[1] + s.struct[1].msg_a[0].b[0]

  dut = Top()
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.sim_tick()
  assert dut.a == 21
  assert dut.b == 22


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_scalar_bitstruct_subfield_connect( pg_cls ):
  @bitstruct
  class Header:
    src: Bits4
    dst: Bits4

  @bitstruct
  class Packet:
    hdr    : Header
    payload: Bits16

  class Top( Component ):
    def construct( s ):
      s.in_pkt  = InPort ( Packet )
      s.out_dst = OutPort( Bits4  )
      s.out_pay = OutPort( Bits16 )

      s.out_dst //= s.in_pkt.hdr.dst
      s.out_pay //= s.in_pkt.payload

  dut = Top()
  dut.apply( pg_cls() )
  dut.sim_reset()
  dut.in_pkt @= Packet( Header( 3, 9 ), 0x1234 )
  dut.sim_eval_combinational()
  assert dut.out_dst == 9
  assert dut.out_pay == 0x1234
  dut.sim_tick()
  assert dut.out_dst == 9
  assert dut.out_pay == 0x1234


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_const_connect_nested_struct(pg_cls):
  @bitstruct
  class SomeMsg1:
    a: Bits8
    b: Bits32

  @bitstruct
  class SomeMsg2:
    a: SomeMsg1
    b: Bits32

  class Top(Component):
    def construct(s):
      s.out = OutPort(SomeMsg2)
      connect(s.out, SomeMsg2(SomeMsg1(1, 2), 3))

  dut = Top()
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.sim_tick()
  assert dut.out == SomeMsg2(SomeMsg1(1, 2), 3)


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_inport_identity_check(pg_cls):
  class A(Component):
    def construct(s):
      s.in_ = InPort(8)
      s.out = OutPort(8)
      s.out //= s.in_

  dut = A()
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.in_ = 5  # Wrong: used = instead of @=
  with pytest.raises(AssertionError, match="Please use @="):
    dut.sim_tick()


def test_update_once_cyclic_error():
  class A(Component):
    @method_port
    def recv(s, v):
      s.v = v

    def construct(s):
      s.send = CallerPort()
      s.v = None

      @update_once
      def up():
        if s.v is not None:
          s.send(s.v)

      s.add_constraints(M(s.recv) < U(up))

  class Top(Component):
    def construct(s):
      s.a = A()
      s.b = A()
      s.a.send //= s.b.recv
      s.b.send //= s.a.recv

  t = Top()
  t.elaborate()
  t.apply(CppGenDAGPass())
  with pytest.raises(UpblkCyclicError):
    t.apply(CppSchedulePass())


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_checksum_rtl_wide_128bit(pg_cls):
  test_vectors = [
      [0, 0, 0, 0, 0, 0, 0, 0],
      [1, 2, 3, 4, 5, 6, 7, 8],
      [0xffff, 0xffff, 0x1234, 0x5678, 0x9abc, 0xdef0, 0x4242, 0x1337],
      [100, 200, 300, 400, 500, 600, 700, 800],
  ]
  dut = ChecksumRTL()
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.send.rdy @= 1

  for raw_words in test_vectors:
    words = [Bits16(w) for w in raw_words]
    expected = checksum(words)
    while not dut.recv.rdy:
      dut.recv.en @= 0
      dut.sim_tick()
    dut.recv.en @= 1
    dut.recv.msg @= words_to_b128(words)
    dut.sim_tick()
    while not dut.send.en:
      dut.recv.en @= 0
      dut.sim_tick()
    assert dut.send.msg == expected
    dut.recv.en @= 0
    dut.sim_tick()

  if pg_cls is CppCompiledPassGroup:
    assert dut._sim.cpp_stats["python_blocks"] == 0


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
@pytest.mark.parametrize("ubmark", [ubmark_vvadd_unopt, ubmark_vvadd_opt, ubmark_cksum_roll])
def test_proc_rtl_ubmarks(pg_cls, ubmark):
  mem_image = ubmark.gen_mem_image()
  model = TestHarness(ProcRTL, NullXcelRTL, 0, 0, 0, 1)
  model.apply(pg_cls(linetrace=False))
  model.load(mem_image)
  model.sim_reset()
  while not model.done() and model.sim_cycle_count() < 20000:
    model.sim_tick()
  assert model.sim_cycle_count() < 20000
  assert ubmark.verify(model.mem.mem.mem)


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_proc_rtl_with_random_delays(pg_cls):
  mem_image = ubmark_vvadd_unopt.gen_mem_image()
  model = TestHarness(ProcRTL, NullXcelRTL, 3, 4, 0.5, 4)
  model.apply(pg_cls(linetrace=False))
  model.load(mem_image)
  model.sim_reset()
  while not model.done() and model.sim_cycle_count() < 20000:
    model.sim_tick()
  assert model.sim_cycle_count() < 20000
  assert ubmark_vvadd_unopt.verify(model.mem.mem.mem)


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_proc_cl_pure_python_blocks(pg_cls):
  mem_image = ubmark_vvadd_unopt.gen_mem_image()
  model = TestHarness(ProcCL, NullXcelRTL, 0, 0, 0, 1)
  model.apply(pg_cls(linetrace=False))
  model.load(mem_image)
  model.sim_reset()
  while not model.done() and model.sim_cycle_count() < 20000:
    model.sim_tick()
  assert model.sim_cycle_count() < 20000
  assert ubmark_vvadd_unopt.verify(model.mem.mem.mem)


@pytest.mark.parametrize("pg_cls", PASS_GROUPS)
def test_sim_tick_n_batch_execution(pg_cls):
  class Counter(Component):
    def construct(s):
      s.out = OutPort(Bits32)

      @update_ff
      def up():
        if s.reset:
          s.out <<= 0
        else:
          s.out <<= s.out + 1

  dut = Counter()
  dut.apply(pg_cls())
  dut.sim_reset()
  dut.sim_tick_n(5000)
  assert dut.out == 5000
  assert dut.sim_cycle_count() == 5003  # 3 reset cycles + 5000 ticks


#-------------------------------------------------------------------------
# Arena / Compiler Soundness Regression Tests (ISCA PC Audit)
#-------------------------------------------------------------------------

def test_ping_pong_64bit_only_odd_cycles():
  class Stage64( Component ):
    def construct( s ):
      s.in_ = InPort( Bits64 )
      s.out = OutPort( Bits64 )
      @update_ff
      def up_ff():
        if s.reset:
          s.out <<= 0
        else:
          s.out <<= s.in_ + 1

  class Chain64( Component ):
    def construct( s, N=8 ):
      s.seed = Wire( Bits64 )
      s.elems = [ Stage64() for _ in range( N ) ]
      s.out = OutPort( Bits64 )
      s.elems[0].in_ //= s.seed
      for i in range( 1, N ):
        s.elems[i].in_ //= s.elems[i-1].out
      @update_ff
      def up_seed():
        if s.reset:
          s.seed <<= 1
        else:
          s.seed <<= s.seed + 3
      @update
      def up_out():
        s.out @= s.elems[N-1].out

  ref = Chain64( 8 )
  ref.apply( DefaultPassGroup() )
  dut = Chain64( 8 )
  dut.apply( CppCompiledPassGroup() )

  for n in ( 1, 3, 7, 15, 31 ):
    ref.sim_reset()
    dut.sim_reset()
    for _ in range( n ):
      ref.sim_tick()
    dut.sim_tick_n( n )
    assert int( dut.out ) == int( ref.out )


def test_if_conversion_intra_branch_war_hazard():
  class WarHazard( Component ):
    def construct( s ):
      s.cond = InPort( Bits1 )
      s.x = InPort( Bits32 )
      s.y = InPort( Bits32 )
      s.a = OutPort( Bits32 )
      s.b = OutPort( Bits32 )
      @update
      def up_war():
        s.b @= 10
        if s.cond:
          s.a @= s.b + 1
          s.b @= s.x
        else:
          s.b @= s.y
          s.a @= s.b + 2

  ref = WarHazard()
  ref.apply( DefaultPassGroup() )
  dut = WarHazard()
  dut.apply( CppCompiledPassGroup() )
  ref.sim_reset()
  dut.sim_reset()

  for cond, x, y in ( (0, 5, 20), (1, 7, 30), (0, 11, 40), (1, 13, 50) ):
    ref.cond @= cond; ref.x @= x; ref.y @= y
    dut.cond @= cond; dut.x @= x; dut.y @= y
    ref.sim_tick()
    dut.sim_tick()
    assert int( dut.a ) == int( ref.a ) and int( dut.b ) == int( ref.b )


def test_cross_iteration_comb_ff_no_unsound_fusion():
  class CrossIterNode( Component ):
    def construct( s ):
      s.a = InPort( Bits32 )
      s.b = InPort( Bits32 )
      s.w = OutPort( Bits32 )
      s.q = OutPort( Bits32 )
      @update
      def up_comb():
        s.w @= s.a ^ 0x5a5a5a5a
      @update_ff
      def up_ff():
        if s.reset:
          s.q <<= 1
        else:
          s.q <<= s.w + s.b

  class CrossIterRing( Component ):
    def construct( s, N=8 ):
      s.nodes = [ CrossIterNode() for _ in range( N ) ]
      s.out = OutPort( Bits32 )
      for i in range( N ):
        s.nodes[i].a //= s.nodes[i].q
        s.nodes[i].b //= s.nodes[(i + 1) % N].w
      @update
      def up_out():
        acc = Bits32( 0 )
        for i in range( N ):
          acc ^= s.nodes[i].q
        s.out @= acc

  ref = CrossIterRing( 8 )
  ref.apply( DefaultPassGroup() )
  dut = CrossIterRing( 8 )
  dut.apply( CppCompiledPassGroup() )
  ref.sim_reset()
  dut.sim_reset()
  for _ in range( 25 ):
    ref.sim_tick()
  dut.sim_tick_n( 25 )
  assert int( dut.out ) == int( ref.out )


def test_cpp_epoch_dirty_inport_lshift_flip():
  class SimplePass( Component ):
    def construct( s ):
      s.in_ = InPort( Bits32 )
      s.out = OutPort( Bits32 )
      s.reg_ = Wire( Bits32 )
      @update
      def up_c():
        s.out @= s.in_ + s.reg_
      @update_ff
      def up_f():
        if s.reset:
          s.reg_ <<= 0
        else:
          s.reg_ <<= s.in_

  dut = SimplePass()
  dut.apply( CppCompiledPassGroup() )
  dut.sim_reset()
  dut.sim_tick()
  # Mutate via <<= and _flip() (not @=): epoch must bump so init_up re-evaluates!
  dut.in_ <<= 42
  dut.in_._flip()
  dut.sim_tick()
  assert int( dut.reg_ ) == 42
  assert int( dut.out ) == 84


def test_cpp_small_mux_sext_and_multicore_riscv_4core_parity():
  from benchmarks.multicore_riscv import MultiCoreRiscvTop
  for nc in ( 1, 2, 4 ):
    ref = MultiCoreRiscvTop( nc ); ref.elaborate(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
    dut = MultiCoreRiscvTop( nc ); dut.elaborate(); dut.apply( CppCompiledPassGroup() ); dut.sim_reset()
    for _ in range( 300 ):
      ref.sim_tick()
    dut.sim_tick_n( 300 )
    assert int( dut.sig_out ) == int( ref.sig_out )
    assert int( dut.total_commits ) == int( ref.total_commits )
    assert dut._sim.cpp_stats["ping_pong_safe"] is True
    if nc == 4:
      assert dut._sim.cpp_stats["rolled_batches"] >= 80
    # Verify mid-run sim_reset() works cleanly
    ref.sim_reset()
    dut.sim_reset()
    for _ in range( 100 ):
      ref.sim_tick()
    dut.sim_tick_n( 100 )
    assert int( dut.sig_out ) == int( ref.sig_out )
    assert int( dut.total_commits ) == int( ref.total_commits )


def test_cpp_inplace_c32_slab_soundness_positive_and_negative():
  class SafeMemCore( Component ):
    def construct( s ):
      s.idx = Wire( Bits4 )
      s.rf  = [ Wire( Bits32 ) for _ in range( 16 ) ]
      s.ram = [ Wire( Bits32 ) for _ in range( 16 ) ]
      s.rf_rd = Wire( Bits32 )
      s.out   = OutPort( Bits32 )
      @update
      def up_rd():
        s.rf_rd @= s.rf[ ( s.idx + 3 ) & 15 ]
      @update_ff
      def up_rf():
        if s.reset:
          s.idx <<= 0
        else:
          s.idx <<= s.idx + 1
          s.rf[ s.idx ] <<= zext( s.idx, 32 ) * 0x101 + s.rf_rd + 1
      @update_ff
      def up_ram():
        if s.reset:
          s.out <<= 0
        else:
          old_v = s.ram[ s.idx ]
          s.out <<= s.out ^ old_v ^ s.rf_rd
          s.ram[ s.idx ] <<= old_v + s.rf_rd + 7

  class SafeMemTop( Component ):
    def construct( s ):
      s.core = SafeMemCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref = SafeMemTop(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
  dut = SafeMemTop(); dut.apply( CppCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 80 ):
    ref.sim_tick()
  dut.sim_tick_n( 80 )
  assert int( dut.out ) == int( ref.out )
  assert dut._sim.cpp_stats["ping_pong_safe"] is True

  class CrossFfCore( Component ):
    def construct( s ):
      s.idx = Wire( Bits4 )
      s.mem = [ Wire( Bits32 ) for _ in range( 16 ) ]
      s.out = OutPort( Bits32 )
      @update_ff
      def up_w():
        if s.reset:
          s.idx <<= 0
        else:
          s.idx <<= s.idx + 1
          s.mem[ s.idx ] <<= zext( s.idx, 32 ) * 17 + 3
      @update_ff
      def up_r():
        if s.reset:
          s.out <<= 0
        else:
          s.out <<= s.out ^ s.mem[ s.idx ]

  class CrossFfTop( Component ):
    def construct( s ):
      s.core = CrossFfCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref2 = CrossFfTop(); ref2.apply( DefaultPassGroup() ); ref2.sim_reset()
  dut2 = CrossFfTop(); dut2.apply( CppCompiledPassGroup() ); dut2.sim_reset()
  for _ in range( 60 ):
    ref2.sim_tick()
  dut2.sim_tick_n( 60 )
  assert int( dut2.out ) == int( ref2.out )
  assert dut2._sim.cpp_stats["ping_pong_safe"] is False

  class RawSameFfCore( Component ):
    def construct( s ):
      s.idx = Wire( Bits4 )
      s.mem = [ Wire( Bits32 ) for _ in range( 16 ) ]
      s.out = OutPort( Bits32 )
      @update_ff
      def up_raw():
        if s.reset:
          s.idx <<= 0
          s.out <<= 0
        else:
          s.idx <<= s.idx + 1
          s.mem[ s.idx ] <<= zext( s.idx, 32 ) * 31 + 5
          s.out <<= s.out ^ s.mem[ s.idx ]

  class RawSameFfTop( Component ):
    def construct( s ):
      s.core = RawSameFfCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref3 = RawSameFfTop(); ref3.apply( DefaultPassGroup() ); ref3.sim_reset()
  dut3 = RawSameFfTop(); dut3.apply( CppCompiledPassGroup() ); dut3.sim_reset()
  for _ in range( 60 ):
    ref3.sim_tick()
  dut3.sim_tick_n( 60 )
  assert int( dut3.out ) == int( ref3.out )
  assert dut3._sim.cpp_stats["ping_pong_safe"] is False


def test_cpp_false_bitstruct_scc_decycling_soundness():
  @bitstruct
  class PairMsg:
    a: Bits16
    b: Bits16

  class FalseCycleMod( Component ):
    def construct( s ):
      s.in_  = InPort( PairMsg )
      s.out  = OutPort( PairMsg )
      s.reg_ = Wire( Bits16 )
      @update
      def up_split():
        s.out.a @= s.reg_ + 1
        s.out.b @= s.in_.a ^ 0x1234
      @update_ff
      def up_ff():
        if s.reset:
          s.reg_ <<= 5
        else:
          s.reg_ <<= s.in_.b + 3

  class FalseCycleTop( Component ):
    def construct( s ):
      s.m = FalseCycleMod()
      s.m.in_.a //= s.m.out.a
      s.m.in_.b //= s.m.out.b
      s.res = OutPort( Bits16 )
      s.res //= s.m.out.b

  ref = FalseCycleTop(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
  dut = FalseCycleTop(); dut.apply( CppCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 40 ):
    ref.sim_tick()
  dut.sim_tick_n( 40 )
  assert int( dut.res ) == int( ref.res )
  assert dut._sim.cpp_stats["ping_pong_safe"] is True


def test_cpp_64bit_only_ff_ping_pong_odd_cycles():
  class Only64BitCounter( Component ):
    def construct( s ):
      s.out = OutPort( Bits64 )
      @update_ff
      def up_ff():
        if s.reset:
          s.out <<= Bits64( 0x100000000 )
        else:
          s.out <<= s.out + Bits64( 0x100000001 )

  ref = Only64BitCounter(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
  dut = Only64BitCounter(); dut.apply( CppCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 7 ):
    ref.sim_tick()
  dut.sim_tick_n( 7 )
  assert int( dut.out ) == int( ref.out )
  assert dut._sim.cpp_stats["ping_pong_safe"] is True
