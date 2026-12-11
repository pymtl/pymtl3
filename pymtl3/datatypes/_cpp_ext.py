"""Zero-dependency loader for the compiled _pymtl3_cpp_sim C++ extension."""
import importlib.util
import os
import sys
import sysconfig


def load_cpp_ext():
  if "_pymtl3_cpp_sim" in sys.modules:
    return sys.modules["_pymtl3_cpp_sim"]
  ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
  sim_cpp_dir = os.path.normpath(
      os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "passes", "sim_cpp")
  )
  so_path = os.path.join(sim_cpp_dir, f"_pymtl3_cpp_sim{ext_suffix}")
  if not os.path.exists(so_path):
    raise ImportError(
        f"_pymtl3_cpp_sim extension not found at {so_path}. "
        "Run `python pymtl3/passes/sim_cpp/build.py` to compile it."
    )
  spec = importlib.util.spec_from_file_location("_pymtl3_cpp_sim", so_path)
  mod = importlib.util.module_from_spec(spec)
  sys.modules["_pymtl3_cpp_sim"] = mod
  spec.loader.exec_module(mod)
  return mod
