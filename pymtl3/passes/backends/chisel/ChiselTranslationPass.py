"""
========================================================================
ChiselTranslationPass.py
========================================================================
PyMTL3 pass that translates a PyMTL3 RTL component hierarchy into
standard Chisel (Scala) source code.
"""
import os

from pymtl3 import MetadataKey
from pymtl3.passes.BasePass import BasePass

from .ChiselTranslationConfigs import ChiselTranslationConfigs
from .ChiselTranslator import ChiselTranslator


class ChiselTranslationPass(BasePass):
  """Translate a PyMTL3 RTL component hierarchy into Chisel (Scala)."""

  # Input metadata keys
  enable                = MetadataKey(bool)
  explicit_file_name    = MetadataKey(str)
  explicit_module_name  = MetadataKey(str)
  package_name          = MetadataKey(str)
  chisel_version        = MetadataKey(str)
  scala_version         = MetadataKey(str)
  emit_scala_cli_header = MetadataKey(bool)
  emit_main             = MetadataKey(bool)
  emit_packed_wrapper   = MetadataKey(bool)

  # Output metadata keys
  translate_config      = MetadataKey()
  translator            = MetadataKey()
  translated            = MetadataKey(bool)
  translated_filename   = MetadataKey(str)
  translated_top_module = MetadataKey(str)
  translated_src        = MetadataKey(str)

  def __call__(self, top):
    self.top = top
    self.translator = ChiselTranslator(top)
    self._traverse(top)

  def _traverse(self, m):
    c = self.__class__
    if m.has_metadata(c.enable) and m.get_metadata(c.enable):
      cfg = ChiselTranslationConfigs(m)
      m.set_metadata(c.translate_config, cfg)

      src = self.translator.translate(m, cfg)
      module_name = self.translator.top_module_name

      if cfg.explicit_file_name:
        fname = cfg.explicit_file_name
        output_file = fname if fname.endswith(".scala") else f"{fname}.scala"
      else:
        output_file = f"{module_name}.scala"

      out_dir = os.path.dirname(output_file)
      if out_dir:
        os.makedirs(out_dir, exist_ok=True)
      with open(output_file, "w", encoding="utf-8") as f:
        f.write(src)

      m.set_metadata(c.translator, self.translator)
      m.set_metadata(c.translated, True)
      m.set_metadata(c.translated_filename, output_file)
      m.set_metadata(c.translated_top_module, module_name)
      m.set_metadata(c.translated_src, src)
    else:
      for child in m.get_child_components(repr):
        self._traverse(child)


ChiselTranslationConfigs.Pass = ChiselTranslationPass
