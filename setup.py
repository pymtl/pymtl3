"""
========================================================================
setup.py
========================================================================
setup.py inspired by the PyPA sample project:
https://github.com/pypa/sampleproject/blob/master/setup.py
"""


import os
from os import path
import platform
import shutil
import subprocess
import sys

from setuptools import Extension, find_packages, setup
from setuptools.command.build_ext import build_ext

#-------------------------------------------------------------------------
# Optional Rust extension (pymtl3._rust)
#-------------------------------------------------------------------------
# Environment variables controlling the optional native Rust backend:
# - PYMTL_NO_RUST=1      : Skip Cargo build; install pure-Python PyMTL3.
# - PYMTL_NO_JIT=1       : Build lightweight zero-JIT Rust extension
#                          (Bits + RustSimEngine without Cranelift).
# - PYMTL_REQUIRE_RUST=1 : Fail the install instead of falling back to
#                          pure Python if Cargo fails.

def should_build_rust():
  if os.getenv("PYMTL_NO_RUST") == "1":
    return False
  if platform.python_implementation() != "CPython":
    return False
  if sys.version_info < (3, 9):
    return False
  if not path.isfile( path.join( path.dirname(__file__), "Cargo.toml" ) ):
    return False
  return shutil.which("cargo") is not None

class RustBuildExt( build_ext ):

  def get_ext_filename( s, ext_name ):
    parts = ext_name.split(".")
    if parts[-1] == "_rust":
      suffix = ".pyd" if sys.platform == "win32" else ".abi3.so"
      fname  = "_rust" + suffix
      return path.join( *parts[:-1], fname ) if len( parts ) > 1 else fname
    return super().get_ext_filename( ext_name )

  def build_extension( s, ext ):
    if ext.name != "pymtl3._rust":
      return super().build_extension( ext )

    repo_root          = path.dirname( path.abspath(__file__) )
    env                = os.environ.copy()
    env["PYO3_PYTHON"] = sys.executable

    cmd = [ "cargo", "build", "--release" ]
    if os.getenv("PYMTL_NO_JIT") == "1":
      cmd.extend( [ "--no-default-features", "--features", "abi3" ] )
    try:
      subprocess.check_call( cmd, cwd=repo_root, env=env )
    except Exception as exc:
      if os.getenv("PYMTL_REQUIRE_RUST") == "1":
        raise
      print( f"[pymtl3] Warning: Rust build failed ({exc}); "
             "falling back to pure-Python Bits." )
      s._rust_build_failed = True
      return

    if sys.platform == "darwin":
      lib_name = "lib_rust.dylib"
    elif sys.platform == "win32":
      lib_name = "_rust.dll"
    else:
      lib_name = "lib_rust.so"

    built_lib = path.join( repo_root, "target", "release", lib_name )
    dest_path = s.get_ext_fullpath( ext.name )
    os.makedirs( path.dirname( dest_path ), exist_ok=True )
    shutil.copy2( built_lib, dest_path )

  def copy_extensions_to_source( s ):
    if getattr( s, "_rust_build_failed", False ):
      s.extensions = [ e for e in s.extensions if e.name != "pymtl3._rust" ]
    super().copy_extensions_to_source()

_ext_modules = []
_cmdclass    = {}
if should_build_rust():
  _ext_modules = [ Extension( "pymtl3._rust", sources=[] ) ]
  _cmdclass["build_ext"] = RustBuildExt

  try:
    from wheel.bdist_wheel import bdist_wheel as _bdist_wheel

    class Abi3BdistWheel( _bdist_wheel ):
      def finalize_options( s ):
        super().finalize_options()
        s.py_limited_api = "cp39"

    _cmdclass["bdist_wheel"] = Abi3BdistWheel
  except ImportError:
    pass

#-------------------------------------------------------------------------
# get_version
#-------------------------------------------------------------------------

def get_version():
  # Check Python version compatibility
  import sys
  assert sys.version_info[0] > 2, "Python 2 is no longer supported!"

  _d = {}
  with open(path.join(path.dirname(__file__), "pymtl3/version.py")) as f:
    exec(f.read(), _d)
  return _d['__version__']

#-------------------------------------------------------------------------
# get_long_descrption
#-------------------------------------------------------------------------

def get_long_description():
  here = path.abspath(path.dirname(__file__))
  with open(path.join(here, 'README.md'), encoding='utf-8') as f:
    return f.read()

#-------------------------------------------------------------------------
# setup
#-------------------------------------------------------------------------

setup(

  name                          = 'pymtl3',
  version                       = get_version(),
  description                   = \
      'PyMTL 3 (Mamba): A Python-based hardware generation, simulation, and verification framework',
  long_description              = get_long_description(),
  long_description_content_type = "text/markdown",
  url                           = 'https://github.com/pymtl/pymtl3',
  author                        = 'Batten Research Group',
  author_email                  = 'brg-pymtl@csl.cornell.edu',

  # BSD 3-Clause License:
  # - http://choosealicense.com/licenses/bsd-3-clause
  # - http://opensource.org/licenses/BSD-3-Clause

  license='BSD',

  # Pip will block installation on unsupported versions of Python
  python_requires=">=3.6",

  # See https://pypi.python.org/pypi?%3Aaction=list_classifiers
  classifiers=[
    'Development Status :: 4 - Beta',
    'License :: OSI Approved :: BSD License',
    'Programming Language :: Python :: 3 :: Only',
    'Operating System :: MacOS :: MacOS X',
    'Operating System :: POSIX :: Linux',
    'Topic :: Scientific/Engineering :: Electronic Design Automation (EDA)',
  ],

  packages = find_packages(
    exclude=['scripts', 'examples', 'examples.*', 'examples.*.*']
  ),

  package_data={
    'pymtl3': [
      # 'passes/backends/verilog/import_/verilator_wrapper.c.template',
      # 'passes/backends/verilog/import_/verilator_wrapper.py.template',
      # 'passes/backends/verilog/tbgen/verilog_tbgen.v.template',
    ],
  },

  ext_modules = _ext_modules,
  cmdclass    = _cmdclass,

  install_requires = [
    'pytest',
    'hypothesis >= 4.18.1',
    'cffi',
    'greenlet',
    'py',
  ],

  entry_points = {
    'pytest11' : [
      'pytest-pymtl3 = pytest_plugin.pytest_pymtl3',
    ]
  }

)
