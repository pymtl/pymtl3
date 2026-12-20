"""
========================================================================
Gem5SimObjectPass_test.py
========================================================================
End-to-end unit and C++17 mock-gem5 integration tests for
`Gem5SimObjectPass`:

  1. Config validation and error handling (including rejecting CL models
     on pure-RTL backends).
  2. Code generation & AST validation for all four backends:
     `sim_cpp`, `verilator`, `python_ipc`, and `python_embed`.
  3. Live lock-step execution of generated Python worker on BOTH `ProcCL`
     (CL) and `ProcRTL` (RTL) running real TinyRV0 assembly programs.
  4. Full C++17 (`-Wall -Wextra -Werror`) compilation and execution of
     generated gem5 SimObjects against lightweight mock gem5 headers:
       - `ProcRTL` via `sim_cpp` (standalone zero-Python, zero-Verilator!)
       - `ProcRTL` via `verilator` (pure C++ Verilated RTL!)
       - `ProcCL` via `python_ipc` (live PyMTL3 CL co-simulation!)

Author : Moyang Wang
  Date : Dec 18, 2026
"""

import ast
import os
import platform
import shutil
import struct
import subprocess
import sys

import pytest

from examples.ex03_proc.ProcCL import ProcCL
from examples.ex03_proc.ProcRTL import ProcRTL
from examples.ex03_proc.tinyrv0_encoding import assemble
from pymtl3 import *
from pymtl3.passes.backends.gem5 import (
    Gem5SimObjectPass,
    can_use_sim_cpp_export,
    get_verilator_include_dirs,
    has_verilator,
    pymtl_mem_image_to_file,
)


MOCK_GEM5_DIR = os.path.join(os.path.dirname(__file__), "mock_gem5")
CXX = os.environ.get("CXX", "clang++" if platform.system() == "Darwin" else "g++")

# TinyRV0 test program: receives x1 from mngr2proc, stores x1+10 to 0x2000,
# loads it back, adds 5, and sends result (x1 + 15) to proc2mngr.
TINYRV0_PROG_ASM = """
    csrr x1, mngr2proc < 27
    addi x2, x1, 10
    addi x3, x0, 0x200
    addi x4, x0, 4
    sll  x3, x3, x4
    sw   x2, 0(x3)
    lw   x5, 0(x3)
    addi x5, x5, 5
    csrw proc2mngr, x5 > 42
    nop
    nop
"""


def _write_mock_params_and_debug(
    gen_dir: str,
    simobj_name: str,
    backend: str,
    debug_flag: str = "",
):
  """Generate mock params/<SimObj>.hh and debug/<Flag>.hh matching gem5."""
  debug_flag = debug_flag or simobj_name
  params_dir = os.path.join(gen_dir, "mock_gen", "params")
  debug_dir = os.path.join(gen_dir, "mock_gen", "debug")
  os.makedirs(params_dir, exist_ok=True)
  os.makedirs(debug_dir, exist_ok=True)

  with open(os.path.join(debug_dir, f"{debug_flag}.hh"), "w") as f:
    f.write("#pragma once\n")

  py_fields = ""
  if backend in ("python_ipc", "python_embed"):
    py_fields = """
    std::string python_executable;
    std::string worker_script;
    std::string pymtl_root;
    std::string model_factory;
    std::string model_kwargs_json;
"""

  with open(os.path.join(params_dir, f"{simobj_name}.hh"), "w") as f:
    f.write(f"""#pragma once
#include <cstdint>
#include <string>
#include <vector>
#include "base/types.hh"
#include "sim/clocked_object.hh"
#include "sim/system.hh"

namespace gem5 {{
struct {simobj_name}Params : public ClockedObjectParams {{
    System *system = nullptr;
    uint64_t core_id = 0;
    Addr addr_offset = 0;
    uint64_t reset_cycles = 2;
    uint64_t max_cycles = 5000;
    size_t max_outstanding = 16;
    bool exit_on_done = true;
    bool line_trace = false;
    bool enable_vcd = false;
    std::string vcd_file;
    std::string init_mem_file;
    std::string dump_mem_file;
    Addr dump_mem_addr = 0;
    size_t dump_mem_size = 0;
    size_t exit_on_stream_out_count = 0;
    std::vector<uint64_t> mngr2proc_values;
    std::vector<uint64_t> proc2mngr_expected;
{py_fields}
}};
}} // namespace gem5
""")
  return os.path.join(gen_dir, "mock_gen")


def _write_mock_proc_driver_cc(
    driver_path: str,
    header_relpath: str,
    simobj_name: str,
    backend: str,
    mem_img_path: str,
    worker_script: str = "",
    pymtl_root: str = "",
    model_factory: str = "",
):
  """Write a standalone C++17 driver connecting SimObject imem/dmem to a mock timing memory."""
  py_setup = ""
  if backend == "python_ipc":
    py_setup = f"""
    params.python_executable = "{sys.executable}";
    params.worker_script = "{worker_script}";
    params.pymtl_root = "{pymtl_root}";
    params.model_factory = "{model_factory}";
    params.model_kwargs_json = "{{}}";
"""

  src = f"""
#include <cassert>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <unordered_map>
#include <vector>
#include "{header_relpath}"

using namespace gem5;

// Simple 2-cycle latency timing memory backing imem & dmem in mock gem5.
class MockTimingMemory {{
  public:
    class MemPort : public ResponsePort {{
      public:
        MemPort(std::string n, MockTimingMemory &m) : ResponsePort(std::move(n)), mem_(m) {{}}
        AddrRangeList getAddrRanges() const override {{ return {{AddrRange(0, 1 << 20)}}; }}
        Tick recvAtomic(PacketPtr pkt) override {{ recvFunctional(pkt); return 1000; }}
        void recvFunctional(PacketPtr pkt) override {{
            if (pkt->isWrite()) {{
                std::vector<uint8_t> buf(pkt->getSize());
                pkt->writeData(buf.data());
                for (size_t i = 0; i < buf.size(); ++i) {{
                    mem_.bytes_[pkt->getAddr() + i] = buf[i];
                }}
            }} else if (pkt->isRead()) {{
                std::vector<uint8_t> buf(pkt->getSize(), 0);
                for (size_t i = 0; i < buf.size(); ++i) {{
                    auto it = mem_.bytes_.find(pkt->getAddr() + i);
                    if (it != mem_.bytes_.end()) buf[i] = it->second;
                }}
                pkt->setData(buf.data());
            }}
            pkt->makeResponse();
        }}
        bool recvTimingReq(PacketPtr pkt) override {{
            recvFunctional(pkt);
            auto *ev = new EventFunctionWrapper(
                [this, pkt]() {{ sendTimingResp(pkt); }},
                "mem_resp");
            mem_.events_.push_back(ev);
            MockEventQueue::instance().schedule(*ev, curTick() + 2000);
            return true;
        }}
        void recvRespRetry() override {{}}
      private:
        MockTimingMemory &mem_;
    }};

    MemPort imemPort{{"mem.imem", *this}};
    MemPort dmemPort{{"mem.dmem", *this}};
    std::unordered_map<Addr, uint8_t> bytes_;
    std::vector<EventFunctionWrapper *> events_;

    ~MockTimingMemory() {{
        for (auto *ev : events_) delete ev;
    }}
}};

int main() {{
    MockEventQueue::instance().reset();
    System sys;
    MockTimingMemory mem;

    {simobj_name}Params params;
    params.name = "test_proc";
    params.system = &sys;
    params.reset_cycles = 2;
    params.max_cycles = 500;
    params.exit_on_done = true;
    params.init_mem_file = "{mem_img_path}";
    params.mngr2proc_values = {{27}};
    params.proc2mngr_expected = {{42}};
{py_setup}

    {simobj_name} proc(params);

    auto &imem = dynamic_cast<RequestPort &>(proc.getPort("imem"));
    auto &dmem = dynamic_cast<RequestPort &>(proc.getPort("dmem"));
    imem.bind(&mem.imemPort);
    mem.imemPort.bind(&imem);
    dmem.bind(&mem.dmemPort);
    mem.dmemPort.bind(&dmem);

    proc.init();
    proc.startup();
    MockEventQueue::instance().run(5000000ULL);

    assert(proc.isDone());
    auto outs = proc.getStreamOutputs("proc2mngr");
    assert(outs.size() == 1);
    assert(outs[0] == 42);
    assert(proc.getCommittedInsts() >= 9);
    // Verify store to 0x2000 == 37 via functional readback!
    assert(proc.readMemWord(0x2000) == 37);
    std::cout << "PASS cycles=" << proc.getCycleCount()
              << " insts=" << proc.getCommittedInsts()
              << " out=" << outs[0] << "\\n";
    return 0;
}}
"""
  with open(driver_path, "w") as f:
    f.write(src)


# ========================================================================
# 1. Config & validation tests
# ========================================================================

def test_reject_cl_model_on_rtl_backends(tmp_path):
  for bad_backend in ("verilator", "sim_cpp"):
    dut = ProcCL()
    dut.elaborate()
    dut.set_metadata(Gem5SimObjectPass.enable, True)
    dut.set_metadata(Gem5SimObjectPass.backend, bad_backend)
    dut.set_metadata(Gem5SimObjectPass.output_dir, str(tmp_path / f"cl_{bad_backend}"))
    with pytest.raises(ValueError, match="CL constructs"):
      dut.apply(Gem5SimObjectPass())


def test_invalid_backend_option(tmp_path):
  dut = ProcRTL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.backend, "bogus")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(tmp_path / "bogus"))
  with pytest.raises(ValueError, match="Invalid Gem5SimObjectPass option"):
    dut.apply(Gem5SimObjectPass())


# ========================================================================
# 2. Codegen & syntax validation across all backends
# ========================================================================

@pytest.mark.parametrize("backend", ["python_ipc", "python_embed"])
def test_generate_proc_cl_python_backends(tmp_path, backend):
  out_dir = tmp_path / f"gem5_proc_cl_{backend}"
  dut = ProcCL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcCL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, backend)
  dut.apply(Gem5SimObjectPass())

  assert dut.get_metadata(Gem5SimObjectPass.generated) is True
  assert dut.get_metadata(Gem5SimObjectPass.backend_used) == backend
  files = dut.get_metadata(Gem5SimObjectPass.generated_files)

  for key in ("sconscript", "simobject_py", "header_hh", "source_cc", "worker"):
    assert os.path.isfile(files[key])

  # Ensure all generated Python files parse cleanly.
  for key in ("sconscript", "simobject_py", "worker"):
    with open(files[key]) as f:
      ast.parse(f.read(), filename=files[key])

  simobj_src = open(files["simobject_py"]).read()
  assert "class PyMTLProcCL(ClockedObject):" in simobj_src
  assert "imem = RequestPort(" in simobj_src
  assert "dmem = RequestPort(" in simobj_src
  assert "mngr2proc_values = VectorParam.UInt64(" in simobj_src
  assert "proc2mngr_expected = VectorParam.UInt64(" in simobj_src


def test_generate_proc_rtl_verilator_no_invoke(tmp_path):
  out_dir = tmp_path / "gem5_proc_rtl_vl"
  dut = ProcRTL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcRTL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "verilator")
  dut.set_metadata(Gem5SimObjectPass.run_verilator, False)
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)
  assert os.path.isfile(files["verilog"])
  assert os.path.isfile(files["sconscript"])
  assert os.path.isfile(files["simobject_py"])
  assert os.path.isfile(files["header_hh"])
  assert os.path.isfile(files["source_cc"])
  assert "worker" not in files


# ========================================================================
# 3. Live execution of generated Python worker on ProcCL & ProcRTL
# ========================================================================

@pytest.mark.parametrize("proc_cls,factory", [
    (ProcCL, "examples.ex03_proc.ProcCL:ProcCL"),
    (ProcRTL, "examples.ex03_proc.ProcRTL:ProcRTL"),
])
def test_python_worker_live_execution(tmp_path, proc_cls, factory):
  out_dir = tmp_path / f"worker_{proc_cls.__name__}"
  dut = proc_cls()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "python_ipc")
  dut.apply(Gem5SimObjectPass())

  worker_path = dut.get_metadata(Gem5SimObjectPass.generated_files)["worker"]

  # Assemble TinyRV0 program into a byte dict memory
  mem_image = assemble(TINYRV0_PROG_ASM)
  mem_bytes = {}
  mngr_in = []
  mngr_expected = []
  for sec in mem_image.get_sections():
    if sec.name == ".mngr2proc":
      mngr_in.extend(v[0] for v in struct.iter_unpack("<I", sec.data))
    elif sec.name == ".proc2mngr":
      mngr_expected.extend(v[0] for v in struct.iter_unpack("<I", sec.data))
    else:
      for i, b in enumerate(sec.data):
        mem_bytes[sec.addr + i] = b

  # Spawn worker subprocess using the exact lock-step wire protocol
  repo_root = os.path.abspath(
      os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "..")
  )
  env = os.environ.copy()
  env["PYTHONPATH"] = repo_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
  proc = subprocess.Popen(
      [sys.executable, "-u", worker_path, "--model-factory", factory],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      text=True,
      env=env,
  )

  # Master port ordering in introspector is sorted: 0 = dmem, 1 = imem
  pending_resps = {0: [], 1: []}
  stream_idx = 0
  captured_out = []
  commits = 0

  try:
    for cyc in range(250):
      in_rst = 1 if cyc < 2 else 0
      parts = [f"STEP|RST={in_rst}|MRDY:0={0 if in_rst else 1}|MRDY:1={0 if in_rst else 1}"]
      if not in_rst:
        for pidx in (0, 1):
          if pending_resps[pidx]:
            mtype, opq, rlen, data_hex = pending_resps[pidx][0]
            parts.append(f"MRESP:{pidx}:{mtype}:{opq}:0:{rlen}:{data_hex}")
        if stream_idx < len(mngr_in):
          parts.append(f"STIN:mngr2proc={mngr_in[stream_idx]}")

      proc.stdin.write("|".join(parts) + "\n")
      proc.stdin.flush()
      reply = proc.stdout.readline().strip()
      assert reply.startswith("OK"), f"Worker error: {reply}"

      for tok in reply.split("|")[1:]:
        if tok.startswith("MRACC:"):
          pidx = int(tok.split(":")[1])
          pending_resps[pidx].pop(0)
        elif tok.startswith("MREQ:"):
          _, pidx_s, mt_s, opq_s, addr_s, len_s, dhex = tok.split(":")
          pidx, mt, opq, addr, rlen = int(pidx_s), int(mt_s), int(opq_s), int(addr_s), int(len_s)
          nbytes = 4 if rlen == 0 else rlen
          if mt == 0:  # READ
            rd = bytes(mem_bytes.get(addr + i, 0) for i in range(nbytes))
            pending_resps[pidx].append((mt, opq, rlen, rd.hex()))
          elif mt == 1:  # WRITE
            wd = bytes.fromhex(dhex)[:nbytes]
            for i, b in enumerate(wd):
              mem_bytes[addr + i] = b
            pending_resps[pidx].append((mt, opq, 0, "00000000"))
        elif tok == "STACC:mngr2proc":
          stream_idx += 1
        elif tok.startswith("STOUT:proc2mngr:"):
          captured_out.append(int(tok.split(":")[2]))
        elif tok == "SC:commit_inst:1" and not in_rst:
          commits += 1

      if len(captured_out) >= len(mngr_expected):
        break

    proc.stdin.write("QUIT\n")
    proc.stdin.flush()
  finally:
    proc.wait(timeout=5)

  assert captured_out == mngr_expected == [42]
  assert commits >= 9
  stored_word = int.from_bytes(bytes(mem_bytes.get(0x2000 + i, 0) for i in range(4)), "little")
  assert stored_word == 37


# ========================================================================
# 4. C++17 (-Wall -Wextra -Werror) Mock-gem5 Integration Tests
# ========================================================================

@pytest.mark.skipif(shutil.which(CXX) is None, reason="C++17 compiler not found")
def test_cpp_compile_and_run_proc_cl_python_ipc(tmp_path):
  out_dir = tmp_path / "pymtl_proc_cl"
  dut = ProcCL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcCL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "python_ipc")
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)
  mem_img = str(tmp_path / "prog.hex")
  pymtl_mem_image_to_file(assemble(TINYRV0_PROG_ASM), mem_img)

  mock_gen = _write_mock_params_and_debug(str(tmp_path), "PyMTLProcCL", "python_ipc")
  driver_cc = str(tmp_path / "driver_cl.cc")
  repo_root = os.path.abspath(
      os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "..")
  )
  _write_mock_proc_driver_cc(
      driver_cc,
      header_relpath=f"pymtl_proc_cl/{os.path.basename(files['header_hh'])}",
      simobj_name="PyMTLProcCL",
      backend="python_ipc",
      mem_img_path=mem_img,
      worker_script=files["worker"],
      pymtl_root=repo_root,
      model_factory="examples.ex03_proc.ProcCL:ProcCL",
  )

  exe = str(tmp_path / "sim_cl_test")
  cmd = [
      CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
      f"-I{MOCK_GEM5_DIR}",
      f"-I{mock_gen}",
      f"-I{tmp_path}",
      files["source_cc"],
      driver_cc,
      "-o", exe,
  ]
  res = subprocess.run(cmd, capture_output=True, text=True)
  assert res.returncode == 0, f"C++ compile failed:\n{res.stderr}"

  run = subprocess.run([exe], capture_output=True, text=True)
  assert run.returncode == 0, f"SimObject run failed:\n{run.stdout}\n{run.stderr}"
  assert "PASS " in run.stdout


@pytest.mark.skipif(
    shutil.which(CXX) is None or not has_verilator(),
    reason="C++17 compiler or Verilator not found",
)
def test_cpp_compile_and_run_proc_rtl_verilator(tmp_path):
  out_dir = tmp_path / "pymtl_proc_rtl_vl"
  dut = ProcRTL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcRTL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "verilator")
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)
  mem_img = str(tmp_path / "prog.hex")
  pymtl_mem_image_to_file(assemble(TINYRV0_PROG_ASM), mem_img)

  mock_gen = _write_mock_params_and_debug(str(tmp_path), "PyMTLProcRTL", "verilator")
  driver_cc = str(tmp_path / "driver_vl.cc")
  _write_mock_proc_driver_cc(
      driver_cc,
      header_relpath=f"pymtl_proc_rtl_vl/{os.path.basename(files['header_hh'])}",
      simobj_name="PyMTLProcRTL",
      backend="verilator",
      mem_img_path=mem_img,
  )

  vl_incs = get_verilator_include_dirs()
  vl_mdir = files["verilated_dir"]
  vl_model_cpps = sorted(
      os.path.join(vl_mdir, f) for f in os.listdir(vl_mdir) if f.endswith(".cpp")
  )
  vl_rt = [
      os.path.join(vl_incs[0], name)
      for name in ("verilated.cpp", "verilated_threads.cpp")
      if os.path.isfile(os.path.join(vl_incs[0], name))
  ]

  # Compile Verilated RTL objects with relaxed warnings, SimObject with -Werror
  vl_objs = []
  for idx, src in enumerate(vl_model_cpps + vl_rt):
    obj = str(tmp_path / f"vl_{idx}.o")
    c = [CXX, "-std=c++17", "-O2", "-DVL_TIME_CONTEXT", "-c", f"-I{vl_mdir}"] + [f"-I{d}" for d in vl_incs] + [src, "-o", obj]
    r = subprocess.run(c, capture_output=True, text=True)
    assert r.returncode == 0, f"Verilated compile failed:\n{r.stderr}"
    vl_objs.append(obj)

  exe = str(tmp_path / "sim_vl_test")
  cmd = (
      [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
       f"-I{MOCK_GEM5_DIR}", f"-I{mock_gen}", f"-I{tmp_path}", f"-I{vl_mdir}"]
      + [f"-I{d}" for d in vl_incs]
      + [files["source_cc"], driver_cc]
      + vl_objs
      + ["-o", exe]
  )
  res = subprocess.run(cmd, capture_output=True, text=True)
  assert res.returncode == 0, f"SimObject C++ compile failed:\n{res.stderr}"

  run = subprocess.run([exe], capture_output=True, text=True)
  assert run.returncode == 0, f"Verilator SimObject run failed:\n{run.stdout}\n{run.stderr}"
  assert "PASS " in run.stdout


@pytest.mark.skipif(shutil.which(CXX) is None, reason="C++17 compiler not found")
def test_cpp_compile_and_run_proc_rtl_sim_cpp(tmp_path):
  """Test standalone zero-Python, zero-Verilator PyMTL3 sim_cpp backend!"""
  out_dir = tmp_path / "pymtl_proc_rtl_sc"
  mem_img = str(tmp_path / "prog.hex")
  pymtl_mem_image_to_file(assemble(TINYRV0_PROG_ASM), mem_img)

  # Invoke generation in a subprocess with PYMTL_CPP_BITS=1 so it runs cleanly
  # regardless of whether pytest itself was started with PYMTL_CPP_BITS=1.
  repo_root = os.path.abspath(
      os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "..")
  )
  env = os.environ.copy()
  env["PYMTL_CPP_BITS"] = "1"
  env["PYTHONPATH"] = repo_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

  gen_code = f"""
from examples.ex03_proc.ProcRTL import ProcRTL
from pymtl3.passes.backends.gem5 import Gem5SimObjectPass, can_use_sim_cpp_export

dut = ProcRTL()
dut.elaborate()
ok, reason = can_use_sim_cpp_export(dut)
if not ok:
  print("SKIP:" + reason)
  raise SystemExit(0)
dut.set_metadata(Gem5SimObjectPass.enable, True)
dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcRTL")
dut.set_metadata(Gem5SimObjectPass.output_dir, {str(out_dir)!r})
dut.set_metadata(Gem5SimObjectPass.backend, "sim_cpp")
dut.apply(Gem5SimObjectPass())
print("GENERATED:" + dut.get_metadata(Gem5SimObjectPass.backend_used))
"""
  gen_res = subprocess.run(
      [sys.executable, "-c", gen_code],
      capture_output=True,
      text=True,
      env=env,
  )
  assert gen_res.returncode == 0, f"sim_cpp generation failed:\n{gen_res.stdout}\n{gen_res.stderr}"
  if gen_res.stdout.startswith("SKIP:"):
    pytest.skip(gen_res.stdout.strip())

  assert "GENERATED:sim_cpp" in gen_res.stdout

  # Locate emitted header/source files
  hh_files = [f for f in os.listdir(out_dir) if f.endswith(".hh") and not f.endswith("_simcpp.hh")]
  assert len(hh_files) == 1
  hh_name = hh_files[0]
  stem = hh_name[:-3]

  mock_gen = _write_mock_params_and_debug(str(tmp_path), "PyMTLProcRTL", "sim_cpp")
  driver_cc = str(tmp_path / "driver_sc.cc")
  _write_mock_proc_driver_cc(
      driver_cc,
      header_relpath=f"pymtl_proc_rtl_sc/{hh_name}",
      simobj_name="PyMTLProcRTL",
      backend="sim_cpp",
      mem_img_path=mem_img,
  )

  # Compile generated sim_cpp model cleanly
  sc_obj = str(tmp_path / "simcpp.o")
  r1 = subprocess.run(
      [CXX, "-std=c++17", "-O2", "-c", f"-I{out_dir}",
       str(out_dir / f"{stem}_simcpp.cc"), "-o", sc_obj],
      capture_output=True, text=True,
  )
  assert r1.returncode == 0, f"sim_cpp model compile failed:\n{r1.stderr}"

  # Compile SimObject wrapper with strict -Wall -Wextra -Werror!
  exe = str(tmp_path / "sim_sc_test")
  r2 = subprocess.run(
      [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
       f"-I{MOCK_GEM5_DIR}", f"-I{mock_gen}", f"-I{tmp_path}", f"-I{out_dir}",
       str(out_dir / f"{stem}.cc"), driver_cc, sc_obj, "-o", exe],
      capture_output=True, text=True,
  )
  assert r2.returncode == 0, f"sim_cpp SimObject compile failed:\n{r2.stderr}"

  run = subprocess.run([exe], capture_output=True, text=True)
  assert run.returncode == 0, f"sim_cpp SimObject run failed:\n{run.stdout}\n{run.stderr}"
  assert "PASS " in run.stdout


class _SimpleScratchpadRTL(Component):
  """Minimal 16-word RTL Memory Minion (MemMinionIfcRTL -> gem5 ResponsePort)."""

  def construct(s):
    from pymtl3.stdlib.mem import MemMinionIfcRTL, MemMsgType, mk_mem_msg
    req_cls, resp_cls = mk_mem_msg(8, 32, 32)
    s.mem = MemMinionIfcRTL(req_cls, resp_cls)
    s.ram = [Wire(Bits32) for _ in range(16)]
    s.resp_val    = Wire(Bits1)
    s.resp_type_r = Wire(Bits4)
    s.resp_opq_r  = Wire(Bits8)
    s.resp_len_r  = Wire(Bits2)
    s.resp_data_r = Wire(Bits32)

    @update
    def up_rdy():
      s.mem.req.rdy         @= (~s.resp_val) | s.mem.resp.rdy
      s.mem.resp.en         @= s.resp_val & s.mem.resp.rdy
      s.mem.resp.msg.type_  @= s.resp_type_r
      s.mem.resp.msg.opaque @= s.resp_opq_r
      s.mem.resp.msg.test   @= b2(0)
      s.mem.resp.msg.len    @= s.resp_len_r
      s.mem.resp.msg.data   @= s.resp_data_r

    @update_ff
    def up_mem():
      if s.reset:
        s.resp_val    <<= b1(0)
        s.resp_type_r <<= b4(0)
        s.resp_opq_r  <<= b8(0)
        s.resp_len_r  <<= b2(0)
        s.resp_data_r <<= b32(0)
        for i in range(16):
          s.ram[i] <<= b32(0)
      else:
        if s.mem.req.en:
          idx = s.mem.req.msg.addr[2:6]
          s.resp_val    <<= b1(1)
          s.resp_type_r <<= s.mem.req.msg.type_
          s.resp_opq_r  <<= s.mem.req.msg.opaque
          s.resp_len_r  <<= s.mem.req.msg.len
          if s.mem.req.msg.type_ == b4(MemMsgType.WRITE):
            s.ram[idx]    <<= s.mem.req.msg.data
            s.resp_data_r <<= b32(0)
          else:
            s.resp_data_r <<= s.ram[idx]
        elif s.mem.resp.en:
          s.resp_val <<= b1(0)


@pytest.mark.skipif(
    shutil.which(CXX) is None or not has_verilator(),
    reason="C++17 compiler or Verilator not found",
)
def test_cpp_compile_and_run_minion_response_port(tmp_path):
  """Verify PyMTL3 MemMinionIfcRTL -> gem5 ResponsePort timing Read/Write."""
  out_dir = tmp_path / "pymtl_scratchpad"
  dut = _SimpleScratchpadRTL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLScratchpad")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "verilator")
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)

  params_dir = tmp_path / "mock_gen" / "params"
  debug_dir = tmp_path / "mock_gen" / "debug"
  params_dir.mkdir(parents=True, exist_ok=True)
  debug_dir.mkdir(parents=True, exist_ok=True)
  (debug_dir / "PyMTLScratchpad.hh").write_text("#pragma once\n")
  (params_dir / "PyMTLScratchpad.hh").write_text("""#pragma once
#include <cstdint>
#include <string>
#include <vector>
#include "base/types.hh"
#include "sim/clocked_object.hh"
#include "sim/system.hh"
namespace gem5 {
struct PyMTLScratchpadParams : public ClockedObjectParams {
    System *system = nullptr;
    uint64_t core_id = 0;
    Addr addr_offset = 0;
    uint64_t reset_cycles = 2;
    uint64_t max_cycles = 50;
    size_t max_outstanding = 16;
    bool exit_on_done = true;
    bool line_trace = false;
    bool enable_vcd = false;
    std::string vcd_file;
    std::string init_mem_file;
    std::string dump_mem_file;
    Addr dump_mem_addr = 0;
    size_t dump_mem_size = 0;
    size_t exit_on_stream_out_count = 0;
    std::vector<AddrRange> addr_ranges = {AddrRange(0, 64)};
};
}
""")

  driver_cc = tmp_path / "driver_minion.cc"
  driver_cc.write_text(f"""
#include <cassert>
#include <cstdint>
#include <cstring>
#include <iostream>
#include "pymtl_scratchpad/{os.path.basename(files['header_hh'])}"
using namespace gem5;

class MockRequester : public RequestPort {{
  public:
    MockRequester() : RequestPort("mock.req") {{}}
    std::vector<uint32_t> readVals;
    int resps = 0;
  protected:
    bool recvTimingResp(PacketPtr pkt) override {{
        if (pkt->cmd == MemCmd::ReadResp) {{
            uint32_t v = 0;
            pkt->writeData(reinterpret_cast<uint8_t *>(&v));
            readVals.push_back(v);
        }}
        ++resps;
        delete pkt;
        return true;
    }}
    void recvReqRetry() override {{}}
}};

int main() {{
    MockEventQueue::instance().reset();
    System sys;
    PyMTLScratchpadParams p;
    p.system = &sys;
    PyMTLScratchpad sp(p);
    MockRequester reqPort;
    auto &memPort = dynamic_cast<ResponsePort &>(sp.getPort("mem"));
    reqPort.bind(&memPort);
    memPort.bind(&reqPort);

    sp.init();
    sp.startup();

    // Schedule timing Write(addr=8, data=0x12345678) at tick 4000, Read(addr=8) at tick 8000
    EventFunctionWrapper wrEv([&]() {{
        auto r = std::make_shared<Request>(8, 4, 0, 1);
        auto *pkt = Packet::createWrite(r);
        pkt->allocate();
        uint32_t val = 0x12345678U;
        pkt->setData(reinterpret_cast<uint8_t *>(&val));
        assert(reqPort.sendTimingReq(pkt));
    }}, "wr");
    EventFunctionWrapper rdEv([&]() {{
        auto r = std::make_shared<Request>(8, 4, 0, 1);
        auto *pkt = Packet::createRead(r);
        pkt->allocate();
        assert(reqPort.sendTimingReq(pkt));
    }}, "rd");
    MockEventQueue::instance().schedule(wrEv, 4000);
    MockEventQueue::instance().schedule(rdEv, 8000);
    MockEventQueue::instance().run(100000ULL);

    assert(reqPort.resps == 2);
    assert(reqPort.readVals.size() == 1);
    assert(reqPort.readVals[0] == 0x12345678U);
    std::cout << "MINION PASS val=0x" << std::hex << reqPort.readVals[0] << "\\n";
    return 0;
}}
""")

  vl_incs = get_verilator_include_dirs()
  vl_mdir = files["verilated_dir"]
  vl_model_cpps = sorted(
      os.path.join(vl_mdir, f) for f in os.listdir(vl_mdir) if f.endswith(".cpp")
  )
  vl_rt = [
      os.path.join(vl_incs[0], name)
      for name in ("verilated.cpp", "verilated_threads.cpp")
      if os.path.isfile(os.path.join(vl_incs[0], name))
  ]
  vl_objs = []
  for idx, src in enumerate(vl_model_cpps + vl_rt):
    obj = str(tmp_path / f"mvl_{idx}.o")
    r = subprocess.run(
        [CXX, "-std=c++17", "-O2", "-DVL_TIME_CONTEXT", "-c", f"-I{vl_mdir}"]
        + [f"-I{d}" for d in vl_incs] + [src, "-o", obj],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    vl_objs.append(obj)

  exe = str(tmp_path / "sim_minion_test")
  r = subprocess.run(
      [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
       f"-I{MOCK_GEM5_DIR}", f"-I{tmp_path / 'mock_gen'}", f"-I{tmp_path}",
       f"-I{vl_mdir}"]
      + [f"-I{d}" for d in vl_incs]
      + [files["source_cc"], str(driver_cc)] + vl_objs + ["-o", exe],
      capture_output=True, text=True,
  )
  assert r.returncode == 0, f"Minion compile failed:\n{r.stderr}"
  run = subprocess.run([exe], capture_output=True, text=True)
  assert run.returncode == 0, f"Minion run failed:\n{run.stdout}\n{run.stderr}"
  assert "MINION PASS" in run.stdout


# ========================================================================
# 7. Reviewer regression tests: camel_to_snake, worker stdout isolation,
#    CleanInvalidReq & minion warn_once
# ========================================================================

def test_camel_to_snake_acronyms():
  from pymtl3.passes.backends.gem5.Gem5Codegen import camel_to_snake

  assert camel_to_snake("PyMTLRV64GCCore") == "pymtl_rv64gc_core"
  assert camel_to_snake("PyMTLProcCL") == "pymtl_proc_cl"
  assert camel_to_snake("PyMTLProcRTL") == "pymtl_proc_rtl"
  assert camel_to_snake("MyHTTPServer") == "my_http_server"
  assert camel_to_snake("L2Cache") == "l2_cache"


class _NoisyPrintCL(Component):
  """CL component that prints to stdout during construct() and @update_once."""

  def construct(s):
    from pymtl3.dsl import CalleeIfcCL, CallerIfcCL

    print("NOISY_CONSTRUCT_STDOUT")
    s.tick_count = 0
    s.in_q = []

    def in_rdy():
      return len(s.in_q) < 4

    def in_recv(msg):
      print(f"NOISY_RECV_STDOUT:{int(msg)}")
      s.in_q.append(int(msg) + 1)

    s.req_in = CalleeIfcCL(method=in_recv, rdy=in_rdy)
    s.resp_out = CallerIfcCL()

    @update_once
    def up_noisy():
      s.tick_count += 1
      print(f"NOISY_UPDATE_STDOUT:{s.tick_count}")
      if s.in_q and s.resp_out.rdy():
        s.resp_out(s.in_q.pop(0))


def test_python_worker_stdout_isolation(tmp_path):
  """Verify user print() in construct()/@update_once cannot corrupt IPC pipe."""
  out_dir = tmp_path / "noisy_worker"
  dut = _NoisyPrintCL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLNoisyCL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "python_ipc")
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)
  test_dir = os.path.dirname(os.path.abspath(__file__))
  repo_root = os.path.abspath(
      os.path.join(test_dir, "..", "..", "..", "..", "..")
  )
  env = dict(os.environ)
  pp_parts = [repo_root, test_dir]
  if env.get("PYTHONPATH"):
    pp_parts.append(env["PYTHONPATH"])
  env["PYTHONPATH"] = ":".join(pp_parts)

  proc = subprocess.Popen(
      [
          sys.executable,
          "-u",
          files["worker"],
          "--model-factory",
          f"{_NoisyPrintCL.__module__}:{_NoisyPrintCL.__qualname__}",
      ],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      env=env,
  )
  try:
    def step(cmd: str) -> str:
      proc.stdin.write(cmd + "\n")
      proc.stdin.flush()
      line = proc.stdout.readline().strip()
      assert line.startswith("OK"), f"Corrupted IPC protocol reply: {line!r}"
      return line

    # Reset then push value 41 -> expect 42 back cleanly on stdout protocol pipe
    step("STEP|RST=1")
    r1 = step("STEP|RST=0|STIN:req_in=41")
    r2 = step("STEP|RST=0")
    proc.stdin.write("QUIT\n")
    proc.stdin.flush()
  finally:
    stderr_out = proc.stderr.read()
    proc.wait(timeout=10)

  assert proc.returncode == 0
  assert ("STOUT:resp_out:42" in r1) or ("STOUT:resp_out:42" in r2)
  # All user print() calls were safely redirected to stderr, never stdout
  assert "NOISY_CONSTRUCT_STDOUT" in stderr_out
  assert "NOISY_UPDATE_STDOUT" in stderr_out


def test_codegen_flush_and_minion_warn_once(tmp_path):
  """Verify INV/FLUSH emit CleanInvalidReq and minion non-timing ports warn_once."""
  out_dir = tmp_path / "proc_check"
  dut = ProcCL()
  dut.elaborate()
  dut.set_metadata(Gem5SimObjectPass.enable, True)
  dut.set_metadata(Gem5SimObjectPass.simobject_name, "PyMTLProcCL")
  dut.set_metadata(Gem5SimObjectPass.output_dir, str(out_dir))
  dut.set_metadata(Gem5SimObjectPass.backend, "python_ipc")
  dut.apply(Gem5SimObjectPass())

  files = dut.get_metadata(Gem5SimObjectPass.generated_files)
  assert os.path.basename(files["header_hh"]) == "pymtl_proc_cl.hh"
  src = open(files["source_cc"], encoding="utf-8").read()
  assert "Request::CLEAN | Request::INVALIDATE | Request::DST_POC" in src
  assert "owner_.system_->cacheLineSize()" in src
  assert "recvAtomic() on PyMTL3 minion port is a timing-only stub" in src
  assert "recvFunctional() on PyMTL3 minion port is a timing-only stub" in src
