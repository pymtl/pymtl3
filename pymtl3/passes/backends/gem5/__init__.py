"""PyMTL3 -> gem5 SimObject co-simulation backend."""

from .Gem5SimObjectConfigs import Gem5SimObjectConfigs
from .Gem5SimObjectPass import Gem5SimObjectPass
from .Gem5Toolchain import (
    build_gem5_with_extras,
    elf_to_sparse_mem_image,
    find_gem5_root,
    get_verilator_include_dirs,
    has_verilator,
    pymtl_mem_image_to_file,
    run_verilator,
    write_sparse_mem_image,
)
from .InterfaceIntrospector import (
    BitFieldLayout,
    ComponentInterfaceSpec,
    MemMsgLayout,
    MemPortSpec,
    ScalarPortSpec,
    StreamPortSpec,
    XcelPortSpec,
    inspect_component_interfaces,
)
from .SimCppExporter import (
    SimCppExportResult,
    SimCppSlotRef,
    can_use_sim_cpp_export,
    export_sim_cpp_standalone,
)

__all__ = [
    "BitFieldLayout",
    "ComponentInterfaceSpec",
    "Gem5SimObjectConfigs",
    "Gem5SimObjectPass",
    "MemMsgLayout",
    "MemPortSpec",
    "ScalarPortSpec",
    "SimCppExportResult",
    "SimCppSlotRef",
    "StreamPortSpec",
    "XcelPortSpec",
    "build_gem5_with_extras",
    "can_use_sim_cpp_export",
    "elf_to_sparse_mem_image",
    "export_sim_cpp_standalone",
    "find_gem5_root",
    "get_verilator_include_dirs",
    "has_verilator",
    "inspect_component_interfaces",
    "pymtl_mem_image_to_file",
    "run_verilator",
    "write_sparse_mem_image",
]
