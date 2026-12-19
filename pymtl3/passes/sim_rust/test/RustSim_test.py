"""
==========================================================================
RustSim_test.py
==========================================================================
Equivalence and edge-case tests comparing `RustSimPassGroup` against
PyMTL3's native `DefaultPassGroup` across pure RTL, slices, wide Bits,
BitStructs, combinational SCCs, cyclic loop detection, InPort guards,
VCD generation, hybrid RTL+CL (`ProcRTL`), and pure CL (`ProcCL`).

Author : Yanghui Ou, Moyang Wang
  Date : Dec 11, 2026; Dec 15, 2026
"""
import os
import tempfile

import pytest

from pymtl3 import *
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.passes.sim_rust import RustCompiledPassGroup, RustSimPassGroup
from pymtl3.stdlib.basic_rtl import RegEnRst

PASS_GROUPS = [ RustSimPassGroup, RustCompiledPassGroup ]

#-------------------------------------------------------------------------
# 1. Slices, Self-Aliasing Slice Net, Constants, and Wide (> 64b) Nets/FFs
#-------------------------------------------------------------------------

class SliceAndWideRTL( Component ):
  def construct( s ):
    s.in_      = InPort ( Bits16 )
    s.wide_in  = InPort ( Bits128 )
    s.out_swap = OutPort( Bits16 )
    s.wide_out = OutPort( Bits128 )
    s.const_o  = OutPort( Bits128 )

    s.tmp      = Wire( Bits16 )
    s.wide_reg = Wire( Bits128 )

    # Sliced net copies + constant >64b driver
    s.tmp[0:8]   //= s.in_[8:16]
    s.tmp[8:16]  //= s.in_[0:8]
    s.out_swap   //= s.tmp
    s.const_o    //= Bits128( 0xdeadbeef_cafebabe_01234567_89abcdef )
    s.wide_out   //= s.wide_reg

    @update_ff
    def up_wide():
      if s.reset:
        s.wide_reg <<= Bits128( 0 )
      else:
        s.wide_reg <<= s.wide_in + s.wide_reg

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_slice_and_wide_equivalence( PassGroupCls ):
  ref = SliceAndWideRTL()
  dut = SliceAndWideRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( PassGroupCls() )
  ref.sim_reset()
  dut.sim_reset()

  for i in range( 50 ):
    v16  = ( i * 0x1235 + 0xab ) & 0xffff
    v128 = ( ( i + 1 ) << 96 ) | ( i * 0x9e3779b97f4a7c15 )
    ref.in_     @= v16
    dut.in_     @= v16
    ref.wide_in @= v128
    dut.wide_in @= v128
    ref.sim_eval_combinational()
    dut.sim_eval_combinational()
    assert dut.out_swap == ref.out_swap
    assert dut.wide_out == ref.wide_out
    assert dut.const_o  == ref.const_o
    ref.sim_tick()
    dut.sim_tick()
    assert dut.sim_cycle_count() == ref.sim_cycle_count()

#-------------------------------------------------------------------------
# 2. Nested BitStruct Nets, FFs, and Bits <-> BitStruct Conversions
#-------------------------------------------------------------------------

@bitstruct
class InnerPkt:
  tag  : Bits4
  data : Bits12

@bitstruct
class OuterPkt:
  hdr   : InnerPkt
  lanes : [ Bits8, Bits8 ]

class BitStructNetRTL( Component ):
  def construct( s ):
    s.in_pkt  = InPort ( OuterPkt )
    s.out_pkt = OutPort( OuterPkt )
    s.out_hdr = OutPort( InnerPkt )
    s.out_l0  = OutPort( Bits8 )
    s.reg_pkt = Wire   ( OuterPkt )

    s.out_pkt //= s.reg_pkt
    s.out_hdr //= s.reg_pkt.hdr
    s.out_l0  //= s.reg_pkt.lanes[0]

    @update_ff
    def up_ff():
      if s.reset:
        s.reg_pkt <<= OuterPkt()
      else:
        s.reg_pkt <<= s.in_pkt

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_bitstruct_nets_and_ffs( PassGroupCls ):
  ref = BitStructNetRTL()
  dut = BitStructNetRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( PassGroupCls() )
  ref.sim_reset()
  dut.sim_reset()

  for i in range( 30 ):
    pkt = OuterPkt( InnerPkt( i & 0xf, ( i * 17 ) & 0xfff ),
                    [ Bits8( i & 0xff ), Bits8( ( i * 3 ) & 0xff ) ] )
    ref.in_pkt @= pkt
    dut.in_pkt @= pkt
    ref.sim_eval_combinational()
    dut.sim_eval_combinational()
    assert dut.out_pkt == ref.out_pkt
    assert dut.out_hdr == ref.out_hdr
    assert dut.out_l0  == ref.out_l0
    ref.sim_tick()
    dut.sim_tick()

#-------------------------------------------------------------------------
# 3. Combinational SCC Convergence & True Cyclic Loop Detection
#-------------------------------------------------------------------------

class ConvergingSccRTL( Component ):
  def construct( s ):
    s.in_ = InPort ( Bits8 )
    s.out = OutPort( Bits8 )
    s.a   = Wire   ( Bits8 )
    s.b   = Wire   ( Bits8 )

    @update
    def up_a():
      if s.b < s.in_:
        s.a @= s.b + 1
      else:
        s.a @= s.b

    @update
    def up_b():
      s.b   @= s.a
      s.out @= s.b

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_scc_convergence( PassGroupCls ):
  ref = ConvergingSccRTL()
  dut = ConvergingSccRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( PassGroupCls() )
  ref.sim_reset()
  dut.sim_reset()

  for val in [ 0, 5, 12, 20, 20 ]:
    ref.in_ @= val
    dut.in_ @= val
    ref.sim_eval_combinational()
    dut.sim_eval_combinational()
    assert dut.out == ref.out == val
    ref.sim_tick()
    dut.sim_tick()

class OscillatingLoopRTL( Component ):
  def construct( s ):
    s.a = Wire( Bits1 )
    s.b = Wire( Bits1 )

    @update
    def up_1():
      s.a @= ~s.b

    @update
    def up_2():
      s.b @= s.a

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_scc_cyclic_error( PassGroupCls ):
  dut = OscillatingLoopRTL()
  dut.apply( PassGroupCls() )
  with pytest.raises( UpblkCyclicError ):
    dut.sim_tick()

#-------------------------------------------------------------------------
# 4. InPort Mutation Guard, sim_tick_n, and VCD Equivalence
#-------------------------------------------------------------------------

class VcdAccumRTL( Component ):
  def construct( s ):
    s.en  = InPort ( Bits1  )
    s.msg = InPort ( Bits32 )
    s.out = OutPort( Bits32 )

    s.reg = RegEnRst( Bits32, reset_value=0 )
    s.reg.en //= s.en

    @update
    def up_add():
      s.reg.in_ @= s.reg.out + s.msg

    s.out //= s.reg.out

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_inport_mutation_guard_and_vcd( PassGroupCls ):
  with tempfile.TemporaryDirectory() as tmpdir:
    vcd_ref = os.path.join( tmpdir, "ref" )
    vcd_dut = os.path.join( tmpdir, "dut" )

    ref = VcdAccumRTL()
    dut = VcdAccumRTL()
    ref.apply( DefaultPassGroup( vcdwave=vcd_ref ) )
    dut.apply( PassGroupCls( vcdwave=vcd_dut ) )
    ref.sim_reset()
    dut.sim_reset()

    for i in range( 25 ):
      ref.en  @= i & 1
      dut.en  @= i & 1
      ref.msg @= i * 13 + 7
      dut.msg @= i * 13 + 7
      ref.sim_tick()
      dut.sim_tick()
      assert dut.out == ref.out

    # Parse both VCD files into full per-timestamp signal snapshots so
    # differences in symbol IDs or redundant same-value dumps (from
    # VcdGenerationPass's set-order clock-index shift) do not cause false
    # negatives, while any actual signal/timing divergence fails.
    def _parse_vcd( path ):
      sym_to_names = {}
      scopes       = []
      state        = {}
      snapshots    = {}
      cur_time     = None
      in_defs      = True
      with open( path ) as f:
        for raw in f:
          line = raw.strip()
          if not line:
            continue
          if line.startswith( "$scope" ):
            scopes.append( line.split()[2] )
          elif line.startswith( "$upscope" ):
            scopes.pop()
          elif line.startswith( "$var" ):
            toks = line.split()
            sym  = toks[3]
            name = ".".join( scopes + [ toks[4] ] )
            sym_to_names.setdefault( sym, [] ).append( name )
          elif line.startswith( "$enddefinitions" ):
            in_defs = False
          elif line.startswith( "#" ):
            if cur_time is not None:
              snapshots[cur_time] = dict( state )
            cur_time = int( line[1:] )
          elif not in_defs and not line.startswith( "$" ):
            if line[0] == "b":
              val, sym = line.split()
            else:
              val, sym = line[0], line[1:]
            for name in sym_to_names.get( sym, [] ):
              state[name] = val
      if cur_time is not None:
        snapshots[cur_time] = dict( state )
      return snapshots

    assert _parse_vcd( vcd_dut + ".vcd" ) == _parse_vcd( vcd_ref + ".vcd" )

    # Check sim_tick_n advances accurately
    c0 = dut.sim_cycle_count()
    dut.sim_tick_n( 10 )
    assert dut.sim_cycle_count() == c0 + 10

    # Check top-level InPort mutation raises AssertionError
    dut.en = Bits1( 0 )
    with pytest.raises( AssertionError ):
      dut.sim_tick()

#-------------------------------------------------------------------------
# 5. Hybrid RTL+CL (ProcRTL + MagicMemoryCL) & Pure CL (ProcCL)
#-------------------------------------------------------------------------

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_proc_rtl_and_cl_equivalence( PassGroupCls ):
  from examples.ex03_proc.NullXcel import NullXcelRTL
  from examples.ex03_proc.ProcCL import ProcCL
  from examples.ex03_proc.ProcRTL import ProcRTL
  from examples.ex03_proc.test.harness import TestHarness
  from examples.ex03_proc.ubmark import proc_ubmark_vvadd_unopt
  ubmark_vvadd_unopt = proc_ubmark_vvadd_unopt.ubmark_vvadd_unopt

  for ProcCls in [ ProcRTL, ProcCL ]:
    ref = TestHarness( ProcCls, NullXcelRTL )
    dut = TestHarness( ProcCls, NullXcelRTL )
    ref.apply( DefaultPassGroup() )
    dut.apply( PassGroupCls() )
    ref.load( ubmark_vvadd_unopt.gen_mem_image() )
    dut.load( ubmark_vvadd_unopt.gen_mem_image() )
    ref.sim_reset()
    dut.sim_reset()

    while not ref.done():
      ref.sim_tick()
      dut.sim_tick()
      assert dut.commit_inst == ref.commit_inst
    assert dut.done()
    assert dut.sim_cycle_count() == ref.sim_cycle_count()

#-------------------------------------------------------------------------
# 6. Dynamic Arrays (Bits + BitStruct), Bit Helpers, and sim_tick_n
#-------------------------------------------------------------------------

@bitstruct
class RegEntry:
  tag : Bits4
  val : Bits16

class DynArrayAndHelpersRTL( Component ):
  def construct( s ):
    s.wen     = InPort ( Bits1  )
    s.waddr   = InPort ( Bits2  )
    s.raddr   = InPort ( Bits2  )
    s.wdata   = InPort ( RegEntry )
    s.rdata   = OutPort( RegEntry )
    s.helper  = OutPort( Bits16 )
    s.dyn_bit = OutPort( Bits1  )

    s.mem = [ Wire( RegEntry ) for _ in range( 4 ) ]
    s.rf  = [ Wire( Bits16   ) for _ in range( 4 ) ]

    @update_ff
    def up_write():
      if s.reset:
        for i in range( 4 ):
          s.mem[i] <<= RegEntry( 0, 0 )
          s.rf[i]  <<= 0
      elif s.wen:
        s.mem[ s.waddr ] <<= s.wdata
        s.rf[ s.waddr ]  <<= s.wdata.val ^ zext( s.wdata.tag, 16 )

    @update
    def up_read():
      s.rdata @= s.mem[ s.raddr ]
      raw     = s.rf[ s.raddr ]
      ext_lo  = sext( raw[0:8], 16 )
      hi_cat  = concat( raw[8:12], trunc( ext_lo, 4 ) )
      r_flags = concat(
        reduce_and( raw[0:4] ),
        reduce_or ( raw[4:8] ),
        reduce_xor( raw[8:16] ),
        Bits1( 1 ) if ( raw > Bits16( 0x100 ) ) else Bits1( 0 ),
      )
      s.helper  @= zext( hi_cat, 16 ) ^ zext( r_flags, 16 )
      s.dyn_bit @= raw[ s.raddr ]

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_dyn_arrays_and_bit_helpers( PassGroupCls ):
  ref = DynArrayAndHelpersRTL()
  dut = DynArrayAndHelpersRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( PassGroupCls() )
  ref.sim_reset()
  dut.sim_reset()

  # Verify Tier 2 JIT actually compiles both blocks natively when active
  if ( PassGroupCls is RustCompiledPassGroup
       and hasattr( dut._sim, "rust_stats" ) ):
    assert dut._sim.rust_stats["compiled_blocks"] == 2
    assert dut._sim.rust_stats["python_blocks"]   == 0

  for i in range( 40 ):
    entry = RegEntry( ( i * 3 + 1 ) & 0xf, ( i * 0x1357 + 0xab ) & 0xffff )
    for m in ( ref, dut ):
      m.wen   @= 1 if ( i % 3 != 0 ) else 0
      m.waddr @= i & 3
      m.raddr @= ( i + 2 ) & 3
      m.wdata @= entry
    ref.sim_tick()
    dut.sim_tick()
    assert dut.rdata   == ref.rdata
    assert dut.helper  == ref.helper
    assert dut.dyn_bit == ref.dyn_bit

class SelfDrivenCounterRTL( Component ):
  def construct( s ):
    s.out = OutPort( Bits32 )
    s.acc = Wire   ( Bits32 )
    s.out //= s.acc

    @update_ff
    def up_cnt():
      if s.reset:
        s.acc <<= Bits32( 1 )
      else:
        s.acc <<= ( s.acc * Bits32( 1664525 ) ) + Bits32( 1013904223 )

@pytest.mark.parametrize( "PassGroupCls", PASS_GROUPS )
def test_batched_sim_tick_n_equivalence( PassGroupCls ):
  ref = SelfDrivenCounterRTL()
  dut = SelfDrivenCounterRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( PassGroupCls() )
  ref.sim_reset()
  dut.sim_reset()

  for _ in range( 250 ):
    ref.sim_tick()
  dut.sim_tick_n( 250 )
  assert dut.out == ref.out
  assert dut.sim_cycle_count() == ref.sim_cycle_count()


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
  dut.apply( RustCompiledPassGroup() )

  for n in ( 1, 3, 7, 15, 31 ):
    ref.sim_reset()
    dut.sim_reset()
    for _ in range( n ):
      ref.sim_tick()
    dut.sim_tick_n( n )
    assert int( dut.out ) == int( ref.out ), f"Mismatch at odd n={n}: {int(dut.out)} != {int(ref.out)}"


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
  dut.apply( RustCompiledPassGroup() )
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
  dut.apply( RustCompiledPassGroup() )
  ref.sim_reset()
  dut.sim_reset()
  for _ in range( 25 ):
    ref.sim_tick()
  dut.sim_tick_n( 25 )
  assert int( dut.out ) == int( ref.out )


def test_small_mux_sext_and_dyn_array_observer_soundness():
  @bitstruct
  class SmallPkt:
    tag: Bits4
    val: Bits16

  class MuxSextLane( Component ):
    def construct( s ):
      s.sel2 = InPort( Bits1 )
      s.sel3 = InPort( Bits2 )
      s.sel4 = InPort( Bits2 )
      s.in2  = [ InPort( Bits32 ) for _ in range( 2 ) ]
      s.in3  = [ InPort( Bits32 ) for _ in range( 3 ) ]
      s.in4  = [ InPort( Bits32 ) for _ in range( 4 ) ]
      s.pkts = [ InPort( SmallPkt ) for _ in range( 2 ) ]
      s.raw8 = InPort( Bits8 )
      s.out  = OutPort( Bits32 )
      s.pkt_out = OutPort( SmallPkt )

      @update
      def up_mux_sext():
        a = s.in4[ s.sel4 ]
        b = s.in3[ s.sel3 ]
        c = s.in2[ s.sel2 ]
        s.out @= a ^ b ^ c ^ sext( s.raw8, 32 )
        s.pkt_out @= s.pkts[ s.sel2 ]

  class Top( Component ):
    def construct( s, N=8 ):
      s.lanes = [ MuxSextLane() for _ in range( N ) ]
      s.mem   = [ Wire( Bits32 ) for _ in range( 8 ) ]
      s.idx   = Wire( Bits3 )
      s.acc   = OutPort( Bits32 )
      for i in range( N ):
        s.lanes[i].sel2 //= s.idx[0:1]
        s.lanes[i].sel3 //= lambda: s.idx[0:2] if s.idx[0:2] < 3 else Bits2( 2 )
        s.lanes[i].sel4 //= s.idx[0:2]
        s.lanes[i].raw8 //= lambda: ( zext( s.idx, 8 ) * Bits8( 37 ) ) + Bits8( ( i * 29 ) & 0xff )
        for k in range( 2 ):
          s.lanes[i].in2[k] //= Bits32( ( i + 1 ) * 0x100 + k * 13 )
        for k in range( 3 ):
          s.lanes[i].in3[k] //= Bits32( ( i + 1 ) * 0x200 + k * 19 )
        for k in range( 4 ):
          s.lanes[i].in4[k] //= Bits32( ( i + 1 ) * 0x300 + k * 17 )
        s.lanes[i].pkts[0] //= SmallPkt( i & 0xf, 0x1000 + i )
        s.lanes[i].pkts[1] //= SmallPkt( ( i + 5 ) & 0xf, 0x2000 + i )
      @update_ff
      def up_ff():
        if s.reset:
          s.idx <<= 0
          s.acc <<= 0
          for k in range( 8 ):
            s.mem[k] <<= k + 1
        else:
          s.idx <<= s.idx + 1
          s.mem[ s.idx ] <<= s.lanes[0].out + zext( s.lanes[0].pkt_out.val, 32 )
          s.acc <<= s.acc ^ s.mem[ ( s.idx + 3 ) & 7 ] ^ s.lanes[7].out

  ref = Top( 8 ); ref.apply( DefaultPassGroup() ); ref.sim_reset()
  dut = Top( 8 ); dut.apply( RustCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 40 ):
    ref.sim_tick()
  dut.sim_tick_n( 40 )
  assert int( dut.acc ) == int( ref.acc )


def test_multicore_riscv_4core_parity():
  from benchmarks.multicore_riscv import MultiCoreRiscvTop
  for nc in ( 1, 2, 4 ):
    ref = MultiCoreRiscvTop( nc ); ref.elaborate(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
    dut = MultiCoreRiscvTop( nc ); dut.elaborate(); dut.apply( RustCompiledPassGroup() ); dut.sim_reset()
    for _ in range( 300 ):
      ref.sim_tick()
    dut.sim_tick_n( 300 )
    assert int( dut.sig_out ) == int( ref.sig_out )
    assert int( dut.total_commits ) == int( ref.total_commits )
    assert dut._sim.rust_stats["ping_pong_safe"] is True
    if nc == 4:
      assert dut._sim.rust_stats["rolled_batches"] >= 80
    # Verify mid-run sim_reset() works cleanly with hoisted FF guard & C32 slabs
    ref.sim_reset()
    dut.sim_reset()
    for _ in range( 100 ):
      ref.sim_tick()
    dut.sim_tick_n( 100 )
    assert int( dut.sig_out ) == int( ref.sig_out )
    assert int( dut.total_commits ) == int( ref.total_commits )


def test_inplace_c32_slab_soundness_positive_and_negative():
  # Positive: sparse dynamic FF array in subcomponent with comb-only reads +
  # RAW-free single-FF read-before-write -> promotes to in-place C32 slab & ping_pong_safe=True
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
          # Read BEFORE write in same FF block -> RAW-free!
          old_v = s.ram[ s.idx ]
          s.out <<= s.out ^ old_v ^ s.rf_rd
          s.ram[ s.idx ] <<= old_v + s.rf_rd + 7

  class SafeMemTop( Component ):
    def construct( s ):
      s.core = SafeMemCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref = SafeMemTop(); ref.apply( DefaultPassGroup() ); ref.sim_reset()
  dut = SafeMemTop(); dut.apply( RustCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 80 ):
    ref.sim_tick()
  dut.sim_tick_n( 80 )
  assert int( dut.out ) == int( ref.out )
  assert dut._sim.rust_stats["ping_pong_safe"] is True

  # Negative 1: Cross-FF read of dynamic FF array (must NOT promote in-place!)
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
          # Reads same index in a DIFFERENT @update_ff: MUST see previous cycle value!
          s.out <<= s.out ^ s.mem[ s.idx ]

  class CrossFfTop( Component ):
    def construct( s ):
      s.core = CrossFfCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref2 = CrossFfTop(); ref2.apply( DefaultPassGroup() ); ref2.sim_reset()
  dut2 = CrossFfTop(); dut2.apply( RustCompiledPassGroup() ); dut2.sim_reset()
  for _ in range( 60 ):
    ref2.sim_tick()
  dut2.sim_tick_n( 60 )
  assert int( dut2.out ) == int( ref2.out )
  assert dut2._sim.rust_stats["ping_pong_safe"] is False

  # Negative 2: Write-before-read (RAW) inside same @update_ff (must NOT promote!)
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
          # Non-blocking write above must NOT be visible to s.mem[s.idx] read below!
          s.out <<= s.out ^ s.mem[ s.idx ]

  class RawSameFfTop( Component ):
    def construct( s ):
      s.core = RawSameFfCore()
      s.out  = OutPort( Bits32 )
      s.out //= s.core.out

  ref3 = RawSameFfTop(); ref3.apply( DefaultPassGroup() ); ref3.sim_reset()
  dut3 = RawSameFfTop(); dut3.apply( RustCompiledPassGroup() ); dut3.sim_reset()
  for _ in range( 60 ):
    ref3.sim_tick()
  dut3.sim_tick_n( 60 )
  assert int( dut3.out ) == int( ref3.out )
  assert dut3._sim.rust_stats["ping_pong_safe"] is False


def test_false_bitstruct_scc_decycling_and_true_cycle_soundness():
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
  dut = FalseCycleTop(); dut.apply( RustCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 40 ):
    ref.sim_tick()
  dut.sim_tick_n( 40 )
  assert int( dut.res ) == int( ref.res )
  assert dut._sim.rust_stats["ping_pong_safe"] is True


def test_rust_64bit_only_ff_ping_pong_odd_cycles():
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
  dut = Only64BitCounter(); dut.apply( RustCompiledPassGroup() ); dut.sim_reset()
  for _ in range( 7 ):
    ref.sim_tick()
  dut.sim_tick_n( 7 )
  assert int( dut.out ) == int( ref.out )
  assert dut._sim.rust_stats["ping_pong_safe"] is True
