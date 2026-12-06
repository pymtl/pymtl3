"""
==========================================================================
arbiters.py
==========================================================================
Collection of round-robin arbiter implementations using double-width
subtraction.
"""

from pymtl3 import *

from .registers import RegEnRst

#-------------------------------------------------------------------------
# RoundRobinArbiter
#-------------------------------------------------------------------------

class RoundRobinArbiter( Component ):

  def construct( s, nreqs ):

    nreqsX2 = nreqs * 2
    Type    = mk_bits( nreqs )

    s.reqs   = InPort ( Type )
    s.grants = OutPort( Type )

    # Priority register (one-hot, rotates left by 1 on grant)

    s.priority_en  = Wire()
    s.priority_reg = m = RegEnRst( Type, reset_value=1 )

    m.en //= s.priority_en
    if nreqs == 1:
      m.in_          //= s.grants
    else:
      m.in_[1:nreqs] //= s.grants[0:nreqs-1]
      m.in_[0]       //= s.grants[nreqs-1]

    # Double-width subtraction isolates the lowest set bit at or above
    # priority_reg (wrapping around into the upper copy of reqs).

    s.double_reqs   = Wire( nreqsX2 )
    s.double_prio   = Wire( nreqsX2 )
    s.double_diff   = Wire( nreqsX2 )
    s.double_grants = Wire( nreqsX2 )

    @update
    def comb_grants():
      s.double_reqs   @= concat( s.reqs, s.reqs )
      s.double_prio   @= zext( s.priority_reg.out, nreqsX2 )
      s.double_diff   @= s.double_reqs - s.double_prio
      s.double_grants @= s.double_reqs & ~s.double_diff
      s.grants        @= ( s.double_grants[0:nreqs] |
                           s.double_grants[nreqs:nreqsX2] )

    @update
    def comb_priority_en():
      s.priority_en @= s.grants != 0

  def line_trace( s ):
    return f"{s.reqs} | {s.grants}"

#-------------------------------------------------------------------------
# RoundRobinArbiterEn
#-------------------------------------------------------------------------
# Round-robin arbiter with an enable bit. Only when 1) the arbiter enable
# bit is set high AND 2) there is some valid arbitration, the priority
# register is updated. This breaks the val-rdy dependency.

class RoundRobinArbiterEn( Component ):

  def construct( s, nreqs ):

    nreqsX2 = nreqs * 2
    Type    = mk_bits( nreqs )

    s.en     = InPort ()
    s.reqs   = InPort ( Type )
    s.grants = OutPort( Type )

    # Priority register (one-hot, rotates left by 1 on enabled grant)

    s.priority_en  = Wire()
    s.priority_reg = m = RegEnRst( Type, reset_value=1 )

    m.en //= s.priority_en
    if nreqs == 1:
      m.in_          //= s.grants
    else:
      m.in_[1:nreqs] //= s.grants[0:nreqs-1]
      m.in_[0]       //= s.grants[nreqs-1]

    # Double-width subtraction isolates the lowest set bit at or above
    # priority_reg (wrapping around into the upper copy of reqs).

    s.double_reqs   = Wire( nreqsX2 )
    s.double_prio   = Wire( nreqsX2 )
    s.double_diff   = Wire( nreqsX2 )
    s.double_grants = Wire( nreqsX2 )

    @update
    def comb_grants():
      s.double_reqs   @= concat( s.reqs, s.reqs )
      s.double_prio   @= zext( s.priority_reg.out, nreqsX2 )
      s.double_diff   @= s.double_reqs - s.double_prio
      s.double_grants @= s.double_reqs & ~s.double_diff
      s.grants        @= ( s.double_grants[0:nreqs] |
                           s.double_grants[nreqs:nreqsX2] )

    @update
    def comb_priority_en():
      s.priority_en @= ( s.grants != 0 ) & s.en

  def line_trace( s ):
    return f"{s.reqs} | {s.grants}"
