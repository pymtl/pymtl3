"""
========================================================================
Gem5SimObjectConfigs.py
========================================================================
Configuration options and validators for the PyMTL3-to-gem5 SimObject
generation pass (`Gem5SimObjectPass`).

Author : Moyang Wang
  Date : Dec 18, 2026
"""

from pymtl3.passes.PassConfigs import BasePassConfigs, Checker


VALID_BACKENDS = ("auto", "sim_cpp", "verilator", "python_ipc", "python_embed")
VALID_PASS_GROUPS = ("default", "sim_cpp", "sim_rust")


class Gem5SimObjectConfigs(BasePassConfigs):
  """Pass configuration options for :class:`Gem5SimObjectPass`."""

  Options = {
      # Enable gem5 SimObject generation on this component.
      "enable": False,
      # Override the generated gem5 SimObject Python/C++ class name.
      # When empty, defaults to "PyMTL<ComponentClassName>".
      "simobject_name": "",
      # Output directory for the generated gem5 EXTRAS SimObject package.
      # When empty, defaults to "./gem5_<snake_name>".
      "output_dir": "",
      # Execution backend used inside the generated gem5 C++ SimObject:
      #   - "auto": "sim_cpp" for pure RTL when PYMTL_CPP_BITS=1 & _pymtl3_cpp_sim
      #             is available, else "verilator" if Verilator is available,
      #             otherwise "python_ipc".
      #   - "sim_cpp": Standalone pure-C++17 via PyMTL3's own sim_cpp pass
      #                (zero Python runtime AND zero Verilator required!).
      #   - "verilator": Pure C++ Verilated RTL (zero Python overhead, supports VCD).
      #   - "python_ipc": Universal CL/RTL/hybrid via POSIX pipe IPC to a
      #                   PyMTL3 worker process (immune to Python version mismatch).
      #   - "python_embed": In-process CL/RTL/hybrid via gem5's embedded pybind11.
      "backend": "auto",
      # C++ namespace for the generated SimObject (gem5 >= 21 uses "gem5").
      "cxx_namespace": "gem5",
      # gem5 DebugFlag name registered in SConscript (defaults to simobject_name).
      "debug_flag": "",
      # Explicit list of memory master port names treated as instruction fetch
      # ports (tagged with gem5 Request::INST_FETCH for Ruby IFETCH routing).
      # When empty, ports containing "imem", "icache", or "inst" are auto-detected.
      "inst_ports": [],
      # Optional scalar OutPort name counted as retired instructions per cycle.
      # When empty, auto-detects "commit_inst" if present.
      "commit_signal": "",
      # Optional scalar OutPort name indicating the model has halted.
      # When empty, auto-detects "halted" if present.
      "halt_signal": "",
      # Reset polarity of the PyMTL3 component (True = active-high reset).
      "reset_active_high": True,
      # Default number of reset cycles applied at gem5 startup().
      "default_reset_cycles": 2,
      # Python factory "module.path:ClassName" for python_ipc / python_embed.
      # When empty, inferred automatically from type(component).
      "model_factory": "",
      # Keyword arguments passed to model_factory (must be JSON-serializable).
      "model_kwargs": {},
      # Python interpreter executable used by python_ipc worker subprocess.
      # When empty, defaults to sys.executable at generation time.
      "python_executable": "",
      # PyMTL3 simulation pass group used inside python_ipc / python_embed:
      #   "default" (DefaultPassGroup), "sim_cpp" (CppSimPassGroup),
      #   or "sim_rust" (RustSimPassGroup).
      "pymtl_pass_group": "default",
      # Enable Verilator VCD tracing support in the generated SimObject.
      "enable_vcd": False,
      # Extra C++ include directories appended in SConscript.
      "extra_include_dirs": [],
      # Extra CLI flags forwarded to Verilator when backend == "verilator".
      "verilator_flags": [],
      # Whether to invoke Verilator during Gem5SimObjectPass (backend="verilator").
      # Set False to emit Verilog + SConscript without invoking Verilator immediately.
      "run_verilator": True,
  }

  Checkers = {
      ("enable", "reset_active_high", "enable_vcd", "run_verilator"):
          Checker(lambda v: isinstance(v, bool), "expects a bool"),
      ("simobject_name", "output_dir", "cxx_namespace", "debug_flag",
       "commit_signal", "halt_signal", "model_factory", "python_executable"):
          Checker(lambda v: isinstance(v, str), "expects a str"),
      "backend":
          Checker(
              lambda v: isinstance(v, str) and v in VALID_BACKENDS,
              f"expects one of {VALID_BACKENDS}",
          ),
      "pymtl_pass_group":
          Checker(
              lambda v: isinstance(v, str) and v in VALID_PASS_GROUPS,
              f"expects one of {VALID_PASS_GROUPS}",
          ),
      "default_reset_cycles":
          Checker(
              lambda v: isinstance(v, int) and v >= 0,
              "expects a non-negative int",
          ),
      ("inst_ports", "extra_include_dirs", "verilator_flags"):
          Checker(
              lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
              "expects a list of str",
          ),
      "model_kwargs":
          Checker(lambda v: isinstance(v, dict), "expects a dict"),
  }
