"""
========================================================================
Gem5SimObjectPass.py
========================================================================
PyMTL3 pass that converts an elaborated PyMTL3 CL or RTL Component into
a gem5 SimObject package (SConscript, <SimObject>.py, <name>.hh,
<name>.cc, and backend RTL/worker files) ready to compile into gem5 via
`scons EXTRAS=<output_dir> ...` for cycle-level co-simulation.

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import os
import sys

from pymtl3 import MetadataKey
from pymtl3.passes.BasePass import BasePass
from pymtl3.passes.backends.verilog import VerilogTranslationPass

from .Gem5Codegen import (
    camel_to_snake,
    emit_header_hh,
    emit_python_worker,
    emit_sconscript,
    emit_simobject_py,
    emit_source_cc,
)
from .Gem5SimObjectConfigs import Gem5SimObjectConfigs
from .Gem5Toolchain import (
    get_verilator_include_dirs,
    has_verilator,
    run_verilator,
)
from .InterfaceIntrospector import inspect_component_interfaces
from .SimCppExporter import can_use_sim_cpp_export, export_sim_cpp_standalone


class Gem5SimObjectPass(BasePass):
  """Convert a PyMTL3 CL or RTL component into a gem5 ClockedObject SimObject."""

  # Input metadata keys (mirrors Gem5SimObjectConfigs.Options)
  enable               = MetadataKey(bool)
  simobject_name       = MetadataKey(str)
  output_dir           = MetadataKey(str)
  backend              = MetadataKey(str)
  cxx_namespace        = MetadataKey(str)
  debug_flag           = MetadataKey(str)
  inst_ports           = MetadataKey(list)
  commit_signal        = MetadataKey(str)
  halt_signal          = MetadataKey(str)
  reset_active_high    = MetadataKey(bool)
  default_reset_cycles = MetadataKey(int)
  model_factory        = MetadataKey(str)
  model_kwargs         = MetadataKey(dict)
  python_executable    = MetadataKey(str)
  pymtl_pass_group     = MetadataKey(str)
  enable_vcd           = MetadataKey(bool)
  extra_include_dirs   = MetadataKey(list)
  verilator_flags      = MetadataKey(list)
  run_verilator        = MetadataKey(bool)

  # Output metadata keys populated on the converted component
  pass_config     = MetadataKey()
  generated       = MetadataKey(bool)
  generated_dir   = MetadataKey(str)
  generated_name  = MetadataKey(str)
  backend_used    = MetadataKey(str)
  interface_spec  = MetadataKey()
  generated_files = MetadataKey(dict)

  def __call__(self, top):
    self._traverse(top)

  def _traverse(self, m):
    c = self.__class__
    if m.has_metadata(c.enable) and m.get_metadata(c.enable):
      self._convert_component(m)
    else:
      for child in m.get_child_components(repr):
        self._traverse(child)

  def _convert_component(self, m):
    c = self.__class__
    cfg = Gem5SimObjectConfigs(m)
    # Validate all configured options via BasePassConfigs checkers.
    for opt in Gem5SimObjectConfigs.Options:
      chk = cfg._Checkers[opt]
      val = getattr(cfg, opt)
      if not chk.condition(val):
        raise ValueError(
            f"Invalid Gem5SimObjectPass option '{opt}'={val!r}: {chk.error_msg}"
        )

    m.set_metadata(c.pass_config, cfg)

    # 1. Introspect CL / RTL top-level interfaces
    spec = inspect_component_interfaces(
        m,
        inst_ports=cfg.inst_ports,
        commit_signal=cfg.commit_signal,
        halt_signal=cfg.halt_signal,
    )

    # 2. Resolve backend:
    #    "auto" -> prefer "sim_cpp" (pure C++17, zero Verilator/Python) when
    #    pure RTL and PYMTL_CPP_BITS=1, else "verilator" if available, else
    #    "python_ipc".
    backend = cfg.backend
    if backend == "auto":
      if spec.is_pure_rtl and can_use_sim_cpp_export(m)[0]:
        backend = "sim_cpp"
      elif spec.is_pure_rtl and (not cfg.run_verilator or has_verilator()):
        backend = "verilator"
      else:
        backend = "python_ipc"
    elif backend in ("verilator", "sim_cpp") and not spec.is_pure_rtl:
      raise ValueError(
          f"Component '{spec.component_class_name}' contains CL constructs "
          f"(method ports or @update_once blocks) and cannot use backend={backend!r}. "
          f"Use backend='python_ipc', backend='python_embed', or backend='auto'."
      )

    # 3. Resolve names and output directory
    simobj_name = cfg.simobject_name or f"PyMTL{spec.component_class_name}"
    snake_name = camel_to_snake(simobj_name)
    debug_flag = cfg.debug_flag or simobj_name
    out_dir = os.path.abspath(cfg.output_dir or f"gem5_{snake_name}")
    os.makedirs(out_dir, exist_ok=True)

    # Header path relative to EXTRAS parent dir so `#include "<dir>/<snake>.hh"`
    # resolves cleanly in gem5's SCons EXTRAS layout.
    dir_basename = os.path.basename(out_dir)
    header_relpath = f"{dir_basename}/{snake_name}.hh"

    generated_files = {}

    # 4. Backend-specific artifact generation
    verilator_prefix = ""
    verilator_cpp_relpaths = []
    verilator_inc_dirs = []
    sim_cpp_result = None
    worker_script_path = ""
    model_factory = cfg.model_factory or f"{spec.module_path}:{spec.qualname}"
    python_exe = cfg.python_executable or sys.executable
    pymtl_root = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
    )

    if backend == "sim_cpp":
      try:
        sim_cpp_result = export_sim_cpp_standalone(
            top=m,
            spec=spec,
            out_dir=out_dir,
            simobj_name=simobj_name,
            snake_name=snake_name,
        )
        generated_files["simcpp_hh"] = sim_cpp_result.header_path
        generated_files["simcpp_cc"] = sim_cpp_result.source_path
      except RuntimeError:
        if cfg.backend == "auto":
          # Fallback cleanly in auto mode if a block uses unsupported sim_cpp RTL
          backend = "verilator" if (not cfg.run_verilator or has_verilator()) else "python_ipc"
        else:
          raise

    if backend == "verilator":
      verilator_prefix = f"V{simobj_name}"
      verilog_stem = os.path.join(out_dir, f"{snake_name}_rtl")
      m.set_metadata(VerilogTranslationPass.enable, True)
      m.set_metadata(VerilogTranslationPass.explicit_file_name, verilog_stem)
      m.apply(VerilogTranslationPass())

      verilog_file = m.get_metadata(VerilogTranslationPass.translated_filename)
      top_mod_name = m.get_metadata(VerilogTranslationPass.translated_top_module)
      generated_files["verilog"] = verilog_file

      vl_mdir = os.path.join(out_dir, "verilated")
      if cfg.run_verilator:
        cpp_files = run_verilator(
            verilog_file=verilog_file,
            top_module=top_mod_name,
            prefix=verilator_prefix,
            mdir=vl_mdir,
            enable_vcd=cfg.enable_vcd,
            extra_flags=cfg.verilator_flags,
        )
        verilator_cpp_relpaths = [
            os.path.relpath(p, out_dir) for p in cpp_files
        ]
        verilator_inc_dirs = get_verilator_include_dirs()
        generated_files["verilated_dir"] = vl_mdir
      else:
        verilator_cpp_relpaths = [f"verilated/{verilator_prefix}__ALL.cpp"]
    elif backend in ("python_ipc", "python_embed"):
      worker_script_path = os.path.join(out_dir, f"{snake_name}_worker.py")
      worker_src = emit_python_worker(
          spec=spec,
          simobj_name=simobj_name,
          pymtl_pass_group=cfg.pymtl_pass_group,
          reset_active_high=cfg.reset_active_high,
      )
      with open(worker_script_path, "w", encoding="utf-8") as f:
        f.write(worker_src)
      os.chmod(worker_script_path, 0o755)
      generated_files["worker"] = worker_script_path

    # 5. Emit gem5 SimObject package files
    sconscript_path = os.path.join(out_dir, "SConscript")
    simobj_py_path = os.path.join(out_dir, f"{simobj_name}.py")
    header_hh_path = os.path.join(out_dir, f"{snake_name}.hh")
    source_cc_path = os.path.join(out_dir, f"{snake_name}.cc")

    sconscript_src = emit_sconscript(
        simobj_name=simobj_name,
        snake_name=snake_name,
        debug_flag=debug_flag,
        backend=backend,
        verilator_cpp_relpaths=verilator_cpp_relpaths,
        verilator_include_dirs=verilator_inc_dirs,
        enable_vcd=cfg.enable_vcd,
        extra_include_dirs=cfg.extra_include_dirs,
    )
    simobj_py_src = emit_simobject_py(
        spec=spec,
        simobj_name=simobj_name,
        snake_name=snake_name,
        header_relpath=header_relpath,
        cxx_namespace=cfg.cxx_namespace,
        backend=backend,
        default_reset_cycles=cfg.default_reset_cycles,
        python_executable=python_exe,
        worker_script_path=worker_script_path,
        pymtl_root=pymtl_root,
        model_factory=model_factory,
        model_kwargs=cfg.model_kwargs,
    )
    header_hh_src = emit_header_hh(
        spec=spec,
        simobj_name=simobj_name,
        cxx_namespace=cfg.cxx_namespace,
        backend=backend,
    )
    source_cc_src = emit_source_cc(
        spec=spec,
        simobj_name=simobj_name,
        snake_name=snake_name,
        header_relpath=header_relpath,
        cxx_namespace=cfg.cxx_namespace,
        debug_flag=debug_flag,
        backend=backend,
        verilator_prefix=verilator_prefix,
        reset_active_high=cfg.reset_active_high,
        enable_vcd=cfg.enable_vcd,
        sim_cpp_result=sim_cpp_result,
    )

    for path, content in (
        (sconscript_path, sconscript_src),
        (simobj_py_path, simobj_py_src),
        (header_hh_path, header_hh_src),
        (source_cc_path, source_cc_src),
    ):
      with open(path, "w", encoding="utf-8") as f:
        f.write(content)

    generated_files.update({
        "sconscript": sconscript_path,
        "simobject_py": simobj_py_path,
        "header_hh": header_hh_path,
        "source_cc": source_cc_path,
    })

    # 6. Populate output metadata
    m.set_metadata(c.generated, True)
    m.set_metadata(c.generated_dir, out_dir)
    m.set_metadata(c.generated_name, simobj_name)
    m.set_metadata(c.backend_used, backend)
    m.set_metadata(c.interface_spec, spec)
    m.set_metadata(c.generated_files, generated_files)


Gem5SimObjectConfigs.Pass = Gem5SimObjectPass
