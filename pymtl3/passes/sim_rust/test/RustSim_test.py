"""
==========================================================================
RustSim_test.py
==========================================================================
Equivalence and edge-case tests comparing `RustSimPassGroup` against
PyMTL3's native `DefaultPassGroup` across pure RTL, slices, wide Bits,
BitStructs, combinational SCCs, cyclic loop detection, InPort guards,
VCD generation, hybrid RTL+CL (`ProcRTL`), and pure CL (`ProcCL`).

Author : Yanghui Ou
  Date : Dec 11, 2026
"""
import os
import tempfile

import pytest

from pymtl3 import *
from pymtl3.dsl.errors import UpblkCyclicError
from pymtl3.passes.sim_rust import RustSimPassGroup
from pymtl3.stdlib.basic_rtl import RegEnRst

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

def test_slice_and_wide_equivalence():
  ref = SliceAndWideRTL()
  dut = SliceAndWideRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( RustSimPassGroup() )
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

def test_bitstruct_nets_and_ffs():
  ref = BitStructNetRTL()
  dut = BitStructNetRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( RustSimPassGroup() )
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

def test_scc_convergence():
  ref = ConvergingSccRTL()
  dut = ConvergingSccRTL()
  ref.apply( DefaultPassGroup() )
  dut.apply( RustSimPassGroup() )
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

def test_scc_cyclic_error():
  dut = OscillatingLoopRTL()
  dut.apply( RustSimPassGroup() )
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

def test_inport_mutation_guard_and_vcd():
  with tempfile.TemporaryDirectory() as tmpdir:
    vcd_ref = os.path.join( tmpdir, "ref" )
    vcd_dut = os.path.join( tmpdir, "dut" )

    ref = VcdAccumRTL()
    dut = VcdAccumRTL()
    ref.apply( DefaultPassGroup( vcdwave=vcd_ref ) )
    dut.apply( RustSimPassGroup( vcdwave=vcd_dut ) )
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

def test_proc_rtl_and_cl_equivalence():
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
    dut.apply( RustSimPassGroup() )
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
