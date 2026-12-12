"""
========================================================================
ChiselToolchain.py
========================================================================
Utilities to compile generated Chisel Scala sources through the standard
Chisel toolchain (scala-cli / sbt + CIRCT firtool -> SystemVerilog) and
optionally import the resulting SystemVerilog into PyMTL3 via Verilator
for bit-exact verification and benchmarking.
"""
import os
import shutil
import subprocess
import tempfile

from pymtl3.passes.backends.verilog import (
    VerilogPlaceholderPass,
    VerilogVerilatorImportPass,
)
from pymtl3.passes.backends.verilog.VerilogPlaceholderConfigs import (
    VerilogPlaceholderConfigs,
)

from .ChiselTranslationPass import ChiselTranslationPass


def find_java_home():
  """Locate a Java 17+ runtime (supporting Homebrew keg-only openjdk@21/17)."""
  if os.environ.get("JAVA_HOME") and os.path.isdir(os.environ["JAVA_HOME"]):
    return os.environ["JAVA_HOME"]
  for candidate in (
      "/opt/homebrew/opt/openjdk@21",
      "/opt/homebrew/opt/openjdk@17",
      "/opt/homebrew/opt/openjdk",
      "/usr/local/opt/openjdk@21",
      "/usr/local/opt/openjdk@17",
  ):
    if os.path.isdir(candidate):
      return candidate
  return None


def has_chisel_toolchain() -> bool:
  """Return True if scala-cli and a usable Java runtime are available."""
  return shutil.which("scala-cli") is not None and (
      find_java_home() is not None or shutil.which("java") is not None
  )


def _prepare_java_env(work_dir: str):
  env = os.environ.copy()
  java_home = find_java_home()
  if java_home:
    env["JAVA_HOME"] = java_home
    env["PATH"] = os.path.join(java_home, "bin") + os.pathsep + env.get("PATH", "")

  extra_java_opts = []
  # If a custom CA bundle is active (e.g. corporate/sandbox HTTPS proxy),
  # import it into a local truststore so Coursier/JVM trusts HTTPS cleanly.
  ca_bundle = env.get("CURL_CA_BUNDLE") or env.get("SSL_CERT_FILE")
  if ca_bundle and os.path.isfile(ca_bundle) and java_home:
    cacerts = os.path.join(java_home, "libexec", "openjdk.jdk", "Contents", "Home", "lib", "security", "cacerts")
    if not os.path.isfile(cacerts):
      cacerts = os.path.join(java_home, "lib", "security", "cacerts")
    keytool = os.path.join(java_home, "bin", "keytool")
    if os.path.isfile(cacerts) and os.path.isfile(keytool):
      ks = os.path.join(work_dir, "_chisel_cacerts.jks")
      if not os.path.isfile(ks):
        shutil.copy2(cacerts, ks)
        subprocess.run(
            [keytool, "-importcert", "-noprompt", "-alias", "proxyca",
             "-file", ca_bundle, "-keystore", ks, "-storepass", "changeit"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
      extra_java_opts = [
          f"--java-opt=-Djavax.net.ssl.trustStore={ks}",
          "--java-opt=-Djavax.net.ssl.trustStorePassword=changeit",
      ]
      jopts = f"-Djavax.net.ssl.trustStore={ks} -Djavax.net.ssl.trustStorePassword=changeit"
      env["JAVA_OPTS"] = jopts
      env["COURSIER_OPTS"] = jopts
  return env, extra_java_opts


def emit_systemverilog_from_chisel(scala_file: str, out_dir: str, top_module: str) -> str:
  """Run `scala-cli` on a generated standalone Chisel file (with `emit_scala_cli_header=True`
  and `emit_main=True`) to elaborate Chisel -> CIRCT firtool -> SystemVerilog.

  Returns the path to the generated `<top_module>.sv` file.
  """
  os.makedirs(out_dir, exist_ok=True)
  env, extra_java_opts = _prepare_java_env(out_dir)

  cmd = ["scala-cli", "run"] + extra_java_opts + [
      os.path.abspath(scala_file), "--", os.path.abspath(out_dir)
  ]
  res = subprocess.run(cmd, env=env, capture_output=True, text=True)
  if res.returncode != 0:
    raise RuntimeError(
        f"Chisel compilation / firtool elaboration failed for {scala_file}:\n"
        f"CMD: {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )

  sv_path = os.path.join(out_dir, f"{top_module}.sv")
  if not os.path.isfile(sv_path):
    # Fallback: check for .v or first .sv in out_dir
    for fn in sorted(os.listdir(out_dir)):
      if fn.endswith(".sv") or fn.endswith(".v"):
        sv_path = os.path.join(out_dir, fn)
        break
  if not os.path.isfile(sv_path):
    raise FileNotFoundError(f"Expected SystemVerilog output not found in {out_dir}")
  return sv_path


def _clean_chisel_sv_for_verilator(sv_path: str) -> str:
  """Strip CIRCT verification layer include directives if present at EOF so
  single-file Verilator import works cleanly without extra layer files."""
  with open(sv_path, "r", encoding="utf-8") as f:
    text = f.read()
  # Remove any `// ----- 8< ----- FILE "verification/..."` split tail if emitted
  marker = '// ----- 8< ----- FILE "verification/'
  idx = text.find(marker)
  if idx != -1:
    text = text[:idx].rstrip() + "\n"
    with open(sv_path, "w", encoding="utf-8") as f:
      f.write(text)
  return sv_path


def translate_chisel_and_import_verilator(
    top, target_comp=None, work_dir=None, fast=True, reuse_sv=False
):
  """End-to-end helper: PyMTL3 RTL -> Chisel Scala -> CIRCT firtool SystemVerilog
  -> PyMTL3 VerilogVerilatorImportPass.

  All intermediate Scala, SystemVerilog, and Verilator build artifacts are kept
  inside `work_dir` so the caller's working directory stays clean.

  Returns `(imported_top, sv_path, scala_path)`.
  """
  target = target_comp if target_comp is not None else top
  if work_dir is None:
    work_dir = tempfile.mkdtemp(prefix="pymtl3_chisel_")
  work_dir = os.path.abspath(work_dir)
  os.makedirs(work_dir, exist_ok=True)

  scala_file = os.path.join(work_dir, f"{target.__class__.__name__}_chisel.scala")
  old_src = None
  if reuse_sv and os.path.isfile(scala_file):
    with open(scala_file, "r", encoding="utf-8") as f:
      old_src = f.read()

  target.set_metadata(ChiselTranslationPass.enable, True)
  target.set_metadata(ChiselTranslationPass.emit_scala_cli_header, True)
  target.set_metadata(ChiselTranslationPass.emit_main, True)
  target.set_metadata(ChiselTranslationPass.emit_packed_wrapper, True)
  target.set_metadata(ChiselTranslationPass.explicit_file_name, scala_file)

  top.apply(ChiselTranslationPass())
  scala_path = target.get_metadata(ChiselTranslationPass.translated_filename)
  top_mod = target.get_metadata(ChiselTranslationPass.translated_top_module)
  new_src = target.get_metadata(ChiselTranslationPass.translated_src)

  sv_dir = os.path.join(work_dir, "sv_out")
  expected_sv = os.path.join(sv_dir, f"{top_mod}.sv")
  if reuse_sv and old_src == new_src and os.path.isfile(expected_sv):
    sv_path = expected_sv
  else:
    sv_path = emit_systemverilog_from_chisel(scala_path, sv_dir, top_mod)
    _clean_chisel_sv_for_verilator(sv_path)

  # Wire into PyMTL3's standard VerilogVerilatorImportPass inside work_dir
  old_cwd = os.getcwd()
  try:
    os.chdir(work_dir)
    local_sv = f"{top_mod}__chisel.sv"
    if not (reuse_sv and os.path.isfile(local_sv) and old_src == new_src):
      shutil.copy2(sv_path, local_sv)

    from pymtl3.passes.backends.verilog.translation.VerilogTranslationPass import (
        VerilogTranslationPass,
    )
    target.set_metadata(VerilogTranslationPass.translated_filename, local_sv)
    target.set_metadata(VerilogTranslationPass.translated_top_module, top_mod)
    target.set_metadata(VerilogPlaceholderPass.enable, True)
    ph_cfg = VerilogPlaceholderConfigs(target)
    ph_cfg.pickled_source_file = local_sv
    ph_cfg.pickled_top_module = top_mod
    target.set_metadata(VerilogPlaceholderPass.placeholder_config, ph_cfg)

    target.set_metadata(VerilogVerilatorImportPass.enable, True)
    target.set_metadata(VerilogVerilatorImportPass.fast, fast)
    target.set_metadata(VerilogVerilatorImportPass.vl_W_lint, False)
    target.set_metadata(VerilogVerilatorImportPass.vl_W_style, False)
    target.set_metadata(VerilogVerilatorImportPass.vl_W_fatal, False)

    imported = VerilogVerilatorImportPass()(top)
  finally:
    os.chdir(old_cwd)
  return imported, sv_path, scala_path
