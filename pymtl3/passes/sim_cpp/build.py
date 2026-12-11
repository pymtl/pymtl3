"""
Build script for the _pymtl3_cpp_sim C++17 CPython extension.
"""
import os
import platform
import subprocess
import sys
import sysconfig


def build_extension(verbose=True):
    here = os.path.dirname(os.path.abspath(__file__))
    csrc_dir = os.path.join(here, "csrc")
    sources = [
        os.path.join(csrc_dir, "cpp_bits.cpp"),
        os.path.join(csrc_dir, "cpp_scheduler.cpp"),
        os.path.join(csrc_dir, "cpp_sim_engine.cpp"),
        os.path.join(csrc_dir, "module.cpp"),
    ]
    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    out_path = os.path.join(here, f"_pymtl3_cpp_sim{ext_suffix}")
    py_inc = sysconfig.get_path("include")

    cxx = os.environ.get("CXX", "clang++" if platform.system() == "Darwin" else "g++")
    cmd = [
        cxx,
        "-std=c++17",
        "-O3",
        "-fPIC",
        "-Wall",
        "-Wextra",
        "-Wno-unused-parameter",
        f"-I{py_inc}",
        f"-I{csrc_dir}",
    ]

    if platform.system() == "Darwin":
        cmd += ["-bundle", "-undefined", "dynamic_lookup"]
    else:
        cmd += ["-shared"]

    cmd += sources + ["-o", out_path]

    if verbose:
        print("Building _pymtl3_cpp_sim:", " ".join(cmd))
    subprocess.check_call(cmd)
    if verbose:
        print(f"Built successfully: {out_path}")
    return out_path


if __name__ == "__main__":
    build_extension()
