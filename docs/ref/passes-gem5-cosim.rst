.. _gem5 SimObject pass:

gem5 SimObject Co-Simulation Pass
=================================

``Gem5SimObjectPass`` converts any elaborated PyMTL3 **Cycle-Level (CL)** or
**Register-Transfer-Level (RTL)** ``Component`` into a native gem5
``ClockedObject`` SimObject package (``SConscript``, ``<SimObject>.py``,
``<name>.hh``, ``<name>.cc``, and backend RTL/worker files) so that gem5's
event-driven timing simulator can drive cycle-level hardware/SoC co-simulation.

Overview & Backends
-------------------

``Gem5SimObjectPass`` introspects a component's top-level PyMTL3 interfaces and
emits a self-contained gem5 ``EXTRAS`` directory supporting four execution
backends:

* ``sim_cpp`` *(RTL)*: Exports PyMTL3's own ``pymtl3.passes.sim_cpp`` C++17
  compiled kernels into a standalone, zero-Python, zero-Verilator C++17 model
  class instantiated inside the gem5 SimObject (multi-instance safe for
  multicore systems). Automatically detects and targets either the v1
  ``CppBitsObject`` ABI or the v2 split-width flat-arena ABI (loop rolling,
  comb-to-FF fusion, 32-bit native lowering, and bulk ``memcpy`` flips).
* ``verilator`` *(RTL)*: Runs ``VerilogTranslationPass`` + Verilator to produce
  a pure-C++ RTL static library isolated from gem5's ``-Werror`` flags, with
  optional Verilator VCD tracing.
* ``python_ipc`` *(CL, RTL, hybrid)*: Drives a live PyMTL3 simulation worker
  subprocess over low-latency POSIX pipes, supporting arbitrary CL models
  (``@update_once``, method ports, Python data structures) even when gem5 and
  PyMTL3 use different Python versions.
* ``python_embed`` *(CL, RTL, hybrid)*: Calls the generated PyMTL3 worker
  in-process via gem5's embedded ``pybind11`` interpreter.
* ``auto`` *(default)*: Automatically selects ``sim_cpp`` (when pure RTL and
  ``PYMTL_CPP_BITS=1``), else ``verilator`` (if available), else ``python_ipc``.

Interface Mapping
-----------------

* ``MemMasterIfcRTL`` / ``MemMasterIfcCL`` (``en``/``rdy``, ``val``/``rdy``, or
  CL; scalar or vector) -> gem5 ``RequestPort`` / ``VectorRequestPort``.
  Supports ``READ`` (with ``Request::INST_FETCH`` on instruction ports),
  ``WRITE``, ``WRITE_INIT``, all RISC-V ``AMO_*`` operations via gem5
  ``TypedAtomicOpFunctor<T>`` (32-bit and 64-bit), and ``LR``/``SC`` with
  Ruby LL/SC monitor coherence.
* ``MemMinionIfcRTL`` / ``MemMinionIfcCL`` -> gem5 ``ResponsePort`` /
  ``VectorResponsePort`` with configurable ``addr_ranges``.
* ``RecvIfcRTL`` / ``CalleeIfcCL`` (e.g., ``mngr2proc``) ->
  ``<name>_values = VectorParam.UInt64([])`` stimulus FIFO.
* ``SendIfcRTL`` / ``CallerIfcCL`` (e.g., ``proc2mngr``) -> captured output
  vector, optional ``<name>_expected`` verification, and PyBind getter
  ``getStreamOutputs("<name>")``.
* Scalar ``InPort`` / ``OutPort`` -> ``Param.UInt64`` / gem5 statistics
  (``committedInsts``, ``ipc``) / clean halt detection (``halted``).

Usage Example
-------------

To use the standalone ``sim_cpp`` backend, build PyMTL3's C++ extension once
(``python pymtl3/passes/sim_cpp/build.py``) and run with ``PYMTL_CPP_BITS=1``:

.. code-block:: python

    from pymtl3.passes.backends.gem5 import Gem5SimObjectPass
    from examples.ex05_gem5_cosim.rv64gc import RV64GCCoreRTL

    dut = RV64GCCoreRTL()
    dut.elaborate()
    dut.set_metadata(Gem5SimObjectPass.enable, True)
    dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLRV64GCCore")
    dut.set_metadata(Gem5SimObjectPass.output_dir, "build_gem5_cosim/pymtl_rv64gc_core")
    dut.set_metadata(Gem5SimObjectPass.backend, "sim_cpp")
    dut.apply(Gem5SimObjectPass())

Compile into gem5 using ``EXTRAS=`` (for example, with gem5's fast ``NULL``
Instruction Set Architecture (ISA) + Ruby Coherent Hub Interface (CHI)
configuration):

.. code-block:: bash

    cd /path/to/gem5
    scons defconfig build/NULL_PYMTL3_CHI build_opts/NULL EXTRAS=/abs/path/to/build_gem5_cosim/pymtl_rv64gc_core
    scons setconfig build/NULL_PYMTL3_CHI RUBY_PROTOCOL_MI_example=n RUBY_PROTOCOL_CHI=y PROTOCOL=\"CHI\"
    scons build/NULL_PYMTL3_CHI/gem5.opt -j$(nproc) EXTRAS=/abs/path/to/build_gem5_cosim/pymtl_rv64gc_core

See ``pymtl3/passes/backends/gem5/README.md`` and
``examples/ex05_gem5_cosim/README.md`` for the complete metadata reference and
multicore RV64GC + gem5 Ruby CHI walkthrough.
