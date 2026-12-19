//========================================================================
// cpp_sim_engine.cpp
//========================================================================
// C++17 native PyMTL3 simulation engine with 64B-aligned split-width SoA
// arenas, epoch-tracked dirty-inport gating, zero-copy ping-pong batching,
// and automatic detach-on-dealloc memory safety.
//
// Author : Moyang Wang
//   Date : Dec 15, 2026

#include "cpp_sim_engine.h"
#include "cpp_bits.h"
#include "cpp_bits_abi.h"

#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <memory>
#include <string>
#include <vector>

using namespace pymtl3_cpp;

namespace {

using NativeKernelFn = int (*)(CppBitsObject**);
using NativeArenaBatchFn = int (*)(
    uint64_t n_cycles,
    uint32_t* __restrict__ ff32_v,
    uint32_t* __restrict__ ff32_nx,
    uint32_t* __restrict__ comb32,
    uint64_t* __restrict__ ff64_v,
    uint64_t* __restrict__ ff64_nx,
    uint64_t* __restrict__ comb64,
    CppBitsObject** S
);

static void* alloc_aligned64(size_t nbytes) {
    if (nbytes == 0) nbytes = 64;
    size_t padded = ((nbytes + 63) / 64) * 64;
    void* ptr = nullptr;
    if (posix_memalign(&ptr, 64, padded) != 0) return nullptr;
    std::memset(ptr, 0, padded);
    return ptr;
}

enum class StepKind : uint8_t {
    PY_CALLABLE,
    FLIP_ALL,
    NET_COPY,
    SCC_LOOP,
    INPORT_CHECK,
    ADVANCE_CYCLE,
    NATIVE_FN,
    NATIVE_ARENA_FN,
};

struct NetCopyItem {
    CppBitsObject* src = nullptr;   // nullptr means constant
    CppBitsObject* dst = nullptr;
    uint32_t src_lo = 0;
    uint32_t dst_lo = 0;
    uint32_t width  = 0;
    uint64_t const_u64 = 0;
    std::vector<uint64_t> const_big; // used if src == nullptr && width > 64
};

struct PyWatchItem {
    PyObject* host = nullptr;
    PyObject* attr = nullptr; // str for getattr
    Py_ssize_t list_idx = 0;
    bool is_list = false;
    bool has_clone = false;
};

struct InportCheckItem {
    PyObject* host = nullptr;
    PyObject* attr = nullptr;
    PyObject* expected = nullptr;
    std::string err_msg;
};

struct SimStep {
    StepKind kind;

    // PY_CALLABLE
    PyObject* py_callable = nullptr;

    // FLIP_ALL
    std::vector<CppBitsObject*> flip_bits;
    std::vector<PyObject*> flip_py_objs;

    // NET_COPY
    std::vector<NetCopyItem> net_copies;

    // SCC_LOOP
    std::vector<SimStep*> scc_steps;
    std::vector<CppBitsObject*> scc_watch_bits;
    std::vector<uint64_t> scc_snap_buf; // flat word snapshot buffer
    std::vector<PyWatchItem> scc_watch_py;
    std::string scc_err_msg;

    // INPORT_CHECK
    std::vector<InportCheckItem> inport_checks;

    // NATIVE_FN / NATIVE_ARENA_FN
    NativeKernelFn native_fn = nullptr;
    NativeArenaKernelFn arena_fn = nullptr;
    std::string native_err_msg;

    ~SimStep() {
        Py_XDECREF(py_callable);
        for (auto* b : flip_bits) Py_XDECREF(b);
        for (auto* o : flip_py_objs) Py_XDECREF(o);
        for (auto& nc : net_copies) {
            Py_XDECREF(nc.src);
            Py_XDECREF(nc.dst);
        }
        for (auto* b : scc_watch_bits) Py_XDECREF(b);
        for (auto& pw : scc_watch_py) {
            Py_XDECREF(pw.host);
            Py_XDECREF(pw.attr);
        }
        for (auto& ic : inport_checks) {
            Py_XDECREF(ic.host);
            Py_XDECREF(ic.attr);
            Py_XDECREF(ic.expected);
        }
    }
};

struct FastArenaPlan {
    bool enabled = false;
    NativeArenaKernelFn init_up = nullptr;
    NativeArenaKernelFn tick_ff_up = nullptr;
    NativeArenaBatchFn  batch_loop = nullptr;
    SimStep* inport_step = nullptr;
    std::string err_msg;
};

struct CppSimEngineObject {
    PyObject_HEAD
    uint64_t simulated_cycles;
    PyObject* cyclic_error_cls;
    PyObject* deepcopy_fn;

    // Owned storage
    std::vector<std::unique_ptr<SimStep>> all_steps;
    std::vector<CppBitsObject*> signal_table;
    std::vector<CppBitsObject*> arena_bound_bits;
    std::vector<void*> dl_handles;

    // Split-width 64B-aligned flat SoA Arena
    uint32_t* arena_ff32_v;
    uint32_t* arena_ff32_nx;
    uint32_t* arena_comb32;
    uint32_t* arena_comb32_nx;
    uint64_t* arena_ff64_v;
    uint64_t* arena_ff64_nx;
    uint64_t* arena_comb64;
    uint64_t* arena_comb64_nx;
    size_t n_ff32;
    size_t n_comb32;
    size_t n_ff64;
    size_t n_comb64;

    // Dirty-inport gating state & fast pure-RTL arena plan
    bool comb_valid;
    uint64_t last_py_write_epoch;
    FastArenaPlan fast_plan;

    // Active flat schedules
    std::vector<SimStep*> tick_steps;
    std::vector<SimStep*> eval_comb_steps;
    std::vector<SimStep*> update_steps;
    std::vector<SimStep*> ff_steps;
};

// Forward declaration
static bool exec_step(CppSimEngineObject* eng, SimStep* step);

static bool exec_steps(CppSimEngineObject* eng, const std::vector<SimStep*>& steps) {
    const size_t n = steps.size();
    SimStep* const* data = steps.data();
    for (size_t i = 0; i < n; ++i) {
        if (!exec_step(eng, data[i])) {
            return false;
        }
    }
    return true;
}

static inline void exec_net_copy(const std::vector<NetCopyItem>& items) noexcept {
    const size_t n = items.size();
    const NetCopyItem* data = items.data();
    for (size_t i = 0; i < n; ++i) {
        const auto& nc = data[i];
        if (nc.src != nullptr) {
            bits_copy_slice(nc.dst, nc.dst_lo, nc.src, nc.src_lo, nc.width);
        } else {
            if (nc.width <= 64) {
                bits_set_slice_u64(nc.dst, nc.dst_lo, nc.dst_lo + nc.width, nc.const_u64);
            } else {
                uint32_t rem = nc.width;
                uint32_t widx = 0;
                uint32_t dlo = nc.dst_lo;
                while (rem > 0) {
                    uint32_t chunk = (rem >= 64) ? 64 : rem;
                    bits_set_slice_u64(nc.dst, dlo, dlo + chunk, nc.const_big[widx]);
                    dlo += chunk;
                    widx += 1;
                    rem -= chunk;
                }
            }
        }
    }
}

static bool exec_step(CppSimEngineObject* eng, SimStep* step) {
    switch (step->kind) {
        case StepKind::NATIVE_FN: {
            int rc = step->native_fn(eng->signal_table.data());
            if (__builtin_expect(rc != 0, 0)) {
                PyObject* exc = eng->cyclic_error_cls ? eng->cyclic_error_cls : PyExc_RuntimeError;
                PyErr_SetString(exc, step->native_err_msg.empty()
                    ? "Combinational loop detected at runtime after 100 iters!"
                    : step->native_err_msg.c_str());
                return false;
            }
            return true;
        }

        case StepKind::NATIVE_ARENA_FN: {
            int rc = step->arena_fn(
                eng->arena_ff32_v, eng->arena_ff32_nx, eng->arena_comb32,
                eng->arena_ff64_v, eng->arena_ff64_nx, eng->arena_comb64,
                eng->signal_table.data()
            );
            if (__builtin_expect(rc != 0, 0)) {
                PyObject* exc = eng->cyclic_error_cls ? eng->cyclic_error_cls : PyExc_RuntimeError;
                PyErr_SetString(exc, step->native_err_msg.empty()
                    ? "Combinational loop detected at runtime after 100 iters!"
                    : step->native_err_msg.c_str());
                return false;
            }
            return true;
        }

        case StepKind::PY_CALLABLE: {
            PyObject* res = PyObject_CallNoArgs(step->py_callable);
            if (__builtin_expect(res == nullptr, 0)) return false;
            Py_DECREF(res);
            return true;
        }

        case StepKind::FLIP_ALL: {
            const size_t nb = step->flip_bits.size();
            CppBitsObject* const* bdata = step->flip_bits.data();
            for (size_t i = 0; i < nb; ++i) {
                bits_flip(bdata[i]);
            }
            const size_t np = step->flip_py_objs.size();
            if (__builtin_expect(np > 0, 0)) {
                for (size_t i = 0; i < np; ++i) {
                    PyObject* res = PyObject_CallMethod(step->flip_py_objs[i], "_flip", nullptr);
                    if (!res) return false;
                    Py_DECREF(res);
                }
            }
            return true;
        }

        case StepKind::NET_COPY: {
            exec_net_copy(step->net_copies);
            return true;
        }

        case StepKind::ADVANCE_CYCLE: {
            eng->simulated_cycles += 1;
            return true;
        }

        case StepKind::INPORT_CHECK: {
            for (const auto& ic : step->inport_checks) {
                PyObject* cur = PyObject_GetAttr(ic.host, ic.attr);
                if (!cur) return false;
                bool ok = (cur == ic.expected);
                Py_DECREF(cur);
                if (__builtin_expect(!ok, 0)) {
                    PyErr_SetString(PyExc_AssertionError, ic.err_msg.c_str());
                    return false;
                }
            }
            return true;
        }

        case StepKind::SCC_LOOP: {
            int iter = 0;
            const size_t n_bits = step->scc_watch_bits.size();
            const size_t n_py   = step->scc_watch_py.size();
            std::vector<PyObject*> py_snaps;
            if (n_py > 0) py_snaps.resize(n_py, nullptr);

            while (true) {
                ++iter;
                if (__builtin_expect(iter > 100, 0)) {
                    PyObject* exc = eng->cyclic_error_cls ? eng->cyclic_error_cls : PyExc_RuntimeError;
                    PyErr_SetString(exc, step->scc_err_msg.c_str());
                    return false;
                }

                // 1. Snapshot watched CppBits values inline (zero allocs)
                size_t pos = 0;
                for (size_t i = 0; i < n_bits; ++i) {
                    const CppBitsObject* b = step->scc_watch_bits[i];
                    if (b->nwords == 1) {
                        step->scc_snap_buf[pos++] = bits_read_u64(b);
                    } else {
                        std::memcpy(&step->scc_snap_buf[pos], b->big_val, b->nwords * sizeof(uint64_t));
                        pos += b->nwords;
                    }
                }

                // Snapshot watched non-Bits Python objects if any
                for (size_t i = 0; i < n_py; ++i) {
                    const auto& pw = step->scc_watch_py[i];
                    PyObject* cur = pw.is_list
                        ? PyList_GetItem(pw.host, pw.list_idx)
                        : PyObject_GetAttr(pw.host, pw.attr);
                    if (!cur) {
                        for (size_t k = 0; k < i; ++k) Py_XDECREF(py_snaps[k]);
                        return false;
                    }
                    if (pw.is_list) Py_INCREF(cur);
                    PyObject* snap = pw.has_clone
                        ? PyObject_CallMethod(cur, "clone", nullptr)
                        : PyObject_CallOneArg(eng->deepcopy_fn, cur);
                    Py_DECREF(cur);
                    if (!snap) {
                        for (size_t k = 0; k < i; ++k) Py_XDECREF(py_snaps[k]);
                        return false;
                    }
                    py_snaps[i] = snap;
                }

                // 2. Execute SCC body steps
                if (!exec_steps(eng, step->scc_steps)) {
                    for (size_t k = 0; k < n_py; ++k) Py_XDECREF(py_snaps[k]);
                    return false;
                }

                // 3. Check if any watched value changed
                bool changed = false;
                pos = 0;
                for (size_t i = 0; i < n_bits; ++i) {
                    const CppBitsObject* b = step->scc_watch_bits[i];
                    if (b->nwords == 1) {
                        if (bits_read_u64(b) != step->scc_snap_buf[pos++]) changed = true;
                    } else {
                        if (std::memcmp(b->big_val, &step->scc_snap_buf[pos],
                                        b->nwords * sizeof(uint64_t)) != 0) {
                            changed = true;
                        }
                        pos += b->nwords;
                    }
                }

                if (!changed && n_py > 0) {
                    for (size_t i = 0; i < n_py; ++i) {
                        const auto& pw = step->scc_watch_py[i];
                        PyObject* cur = pw.is_list
                            ? PyList_GetItem(pw.host, pw.list_idx)
                            : PyObject_GetAttr(pw.host, pw.attr);
                        if (!cur) {
                            for (size_t k = 0; k < n_py; ++k) Py_XDECREF(py_snaps[k]);
                            return false;
                        }
                        if (pw.is_list) Py_INCREF(cur);
                        int ne = PyObject_RichCompareBool(cur, py_snaps[i], Py_NE);
                        Py_DECREF(cur);
                        if (ne < 0) {
                            for (size_t k = 0; k < n_py; ++k) Py_XDECREF(py_snaps[k]);
                            return false;
                        }
                        if (ne > 0) {
                            changed = true;
                            break;
                        }
                    }
                }

                for (size_t k = 0; k < n_py; ++k) {
                    Py_XDECREF(py_snaps[k]);
                    py_snaps[k] = nullptr;
                }

                if (!changed) break;
            }
            return true;
        }
    }
    return true;
}

// =========================================================================
// Python Type Methods for CppSimEngine
// =========================================================================

PyObject* Engine_new(PyTypeObject* type, PyObject*, PyObject*) {
    auto* self = reinterpret_cast<CppSimEngineObject*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    self->simulated_cycles = 0;
    self->cyclic_error_cls = nullptr;
    self->deepcopy_fn = nullptr;
    self->arena_ff32_v = nullptr;
    self->arena_ff32_nx = nullptr;
    self->arena_comb32 = nullptr;
    self->arena_comb32_nx = nullptr;
    self->arena_ff64_v = nullptr;
    self->arena_ff64_nx = nullptr;
    self->arena_comb64 = nullptr;
    self->arena_comb64_nx = nullptr;
    self->n_ff32 = 0;
    self->n_comb32 = 0;
    self->n_ff64 = 0;
    self->n_comb64 = 0;
    self->comb_valid = false;
    self->last_py_write_epoch = 0;
    new (&self->all_steps) std::vector<std::unique_ptr<SimStep>>();
    new (&self->signal_table) std::vector<CppBitsObject*>();
    new (&self->arena_bound_bits) std::vector<CppBitsObject*>();
    new (&self->dl_handles) std::vector<void*>();
    new (&self->fast_plan) FastArenaPlan();
    new (&self->tick_steps) std::vector<SimStep*>();
    new (&self->eval_comb_steps) std::vector<SimStep*>();
    new (&self->update_steps) std::vector<SimStep*>();
    new (&self->ff_steps) std::vector<SimStep*>();

    PyObject* copy_mod = PyImport_ImportModule("copy");
    if (copy_mod) {
        self->deepcopy_fn = PyObject_GetAttrString(copy_mod, "deepcopy");
        Py_DECREF(copy_mod);
    }
    return reinterpret_cast<PyObject*>(self);
}

static void detach_and_free_arena(CppSimEngineObject* self) {
    for (auto* b : self->arena_bound_bits) {
        bits_detach_arena(b);
        Py_XDECREF(b);
    }
    self->arena_bound_bits.clear();
    std::free(self->arena_ff32_v);    self->arena_ff32_v = nullptr;
    std::free(self->arena_ff32_nx);   self->arena_ff32_nx = nullptr;
    std::free(self->arena_comb32);    self->arena_comb32 = nullptr;
    std::free(self->arena_comb32_nx); self->arena_comb32_nx = nullptr;
    std::free(self->arena_ff64_v);    self->arena_ff64_v = nullptr;
    std::free(self->arena_ff64_nx);   self->arena_ff64_nx = nullptr;
    std::free(self->arena_comb64);    self->arena_comb64 = nullptr;
    std::free(self->arena_comb64_nx); self->arena_comb64_nx = nullptr;
    self->n_ff32 = self->n_comb32 = self->n_ff64 = self->n_comb64 = 0;
}

void Engine_dealloc(CppSimEngineObject* self) {
    self->tick_steps.clear();
    self->eval_comb_steps.clear();
    self->update_steps.clear();
    self->ff_steps.clear();
    self->all_steps.clear();
    detach_and_free_arena(self);
    for (auto* b : self->signal_table) Py_XDECREF(b);
    self->signal_table.clear();
    for (void* h : self->dl_handles) {
        if (h) dlclose(h);
    }
    self->dl_handles.clear();
    Py_XDECREF(self->cyclic_error_cls);
    Py_XDECREF(self->deepcopy_fn);

    self->all_steps.~vector();
    self->signal_table.~vector();
    self->arena_bound_bits.~vector();
    self->dl_handles.~vector();
    self->fast_plan.~FastArenaPlan();
    self->tick_steps.~vector();
    self->eval_comb_steps.~vector();
    self->update_steps.~vector();
    self->ff_steps.~vector();

    Py_TYPE(self)->tp_free(reinterpret_cast<PyObject*>(self));
}

PyObject* Engine_set_cyclic_error(CppSimEngineObject* self, PyObject* arg) {
    Py_XDECREF(self->cyclic_error_cls);
    Py_INCREF(arg);
    self->cyclic_error_cls = arg;
    Py_RETURN_NONE;
}

PyObject* Engine_set_signal_table(CppSimEngineObject* self, PyObject* arg) {
    PyObject* seq = PySequence_Fast(arg, "signal_table must be a sequence");
    if (!seq) return nullptr;
    for (auto* b : self->signal_table) Py_XDECREF(b);
    self->signal_table.clear();
    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    PyObject** items = PySequence_Fast_ITEMS(seq);
    self->signal_table.reserve(static_cast<size_t>(n));
    for (Py_ssize_t i = 0; i < n; ++i) {
        if (!PyObject_TypeCheck(items[i], &CppBitsType)) {
            Py_DECREF(seq);
            PyErr_SetString(PyExc_TypeError, "signal_table entries must be CppBits objects");
            return nullptr;
        }
        Py_INCREF(items[i]);
        self->signal_table.push_back(reinterpret_cast<CppBitsObject*>(items[i]));
    }
    Py_DECREF(seq);
    Py_RETURN_NONE;
}

PyObject* Engine_load_native_lib(CppSimEngineObject* self, PyObject* args) {
    const char* path = nullptr;
    if (!PyArg_ParseTuple(args, "s:load_native_lib", &path)) return nullptr;
    void* handle = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
        PyErr_Format(PyExc_RuntimeError, "dlopen failed for %s: %s", path, dlerror());
        return nullptr;
    }
    int lib_id = static_cast<int>(self->dl_handles.size());
    self->dl_handles.push_back(handle);
    return PyLong_FromLong(lib_id);
}

static int add_step(CppSimEngineObject* self, std::unique_ptr<SimStep> step) {
    int id = static_cast<int>(self->all_steps.size());
    self->all_steps.push_back(std::move(step));
    return id;
}

PyObject* Engine_make_py_step(CppSimEngineObject* self, PyObject* arg) {
    if (!PyCallable_Check(arg)) {
        PyErr_SetString(PyExc_TypeError, "Expected callable");
        return nullptr;
    }
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::PY_CALLABLE;
    Py_INCREF(arg);
    step->py_callable = arg;
    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_make_flip_step(CppSimEngineObject* self, PyObject* args) {
    PyObject* bits_obj = nullptr;
    PyObject* py_obj = nullptr;
    if (!PyArg_ParseTuple(args, "OO:make_flip_step", &bits_obj, &py_obj)) return nullptr;

    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::FLIP_ALL;

    PyObject* bseq = PySequence_Fast(bits_obj, "bits_list must be a sequence");
    if (!bseq) return nullptr;
    Py_ssize_t nb = PySequence_Fast_GET_SIZE(bseq);
    PyObject** bitems = PySequence_Fast_ITEMS(bseq);
    step->flip_bits.reserve(static_cast<size_t>(nb));
    for (Py_ssize_t i = 0; i < nb; ++i) {
        if (!PyObject_TypeCheck(bitems[i], &CppBitsType)) {
            Py_DECREF(bseq);
            PyErr_SetString(PyExc_TypeError, "flip_bits must contain CppBits objects");
            return nullptr;
        }
        Py_INCREF(bitems[i]);
        step->flip_bits.push_back(reinterpret_cast<CppBitsObject*>(bitems[i]));
    }
    Py_DECREF(bseq);

    PyObject* pseq = PySequence_Fast(py_obj, "py_list must be a sequence");
    if (!pseq) return nullptr;
    Py_ssize_t np = PySequence_Fast_GET_SIZE(pseq);
    PyObject** pitems = PySequence_Fast_ITEMS(pseq);
    step->flip_py_objs.reserve(static_cast<size_t>(np));
    for (Py_ssize_t i = 0; i < np; ++i) {
        Py_INCREF(pitems[i]);
        step->flip_py_objs.push_back(pitems[i]);
    }
    Py_DECREF(pseq);

    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_make_net_copy_step(CppSimEngineObject* self, PyObject* arg) {
    PyObject* seq = PySequence_Fast(arg, "copies must be a sequence");
    if (!seq) return nullptr;
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::NET_COPY;

    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    PyObject** items = PySequence_Fast_ITEMS(seq);
    step->net_copies.reserve(static_cast<size_t>(n));

    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject* tup = items[i];
        if (!PyTuple_Check(tup) || PyTuple_GET_SIZE(tup) != 5) {
            Py_DECREF(seq);
            PyErr_SetString(PyExc_TypeError, "Each net copy must be (src_or_None, src_lo_or_const, dst, dst_lo, width)");
            return nullptr;
        }
        PyObject* src_obj = PyTuple_GET_ITEM(tup, 0);
        PyObject* slo_obj = PyTuple_GET_ITEM(tup, 1);
        PyObject* dst_obj = PyTuple_GET_ITEM(tup, 2);
        unsigned long dst_lo = PyLong_AsUnsignedLong(PyTuple_GET_ITEM(tup, 3));
        unsigned long width  = PyLong_AsUnsignedLong(PyTuple_GET_ITEM(tup, 4));
        if (PyErr_Occurred()) { Py_DECREF(seq); return nullptr; }

        if (!PyObject_TypeCheck(dst_obj, &CppBitsType)) {
            Py_DECREF(seq);
            PyErr_SetString(PyExc_TypeError, "Net copy dst must be CppBits");
            return nullptr;
        }

        NetCopyItem item;
        item.dst = reinterpret_cast<CppBitsObject*>(dst_obj);
        Py_INCREF(dst_obj);
        item.dst_lo = static_cast<uint32_t>(dst_lo);
        item.width  = static_cast<uint32_t>(width);

        if (src_obj == Py_None) {
            item.src = nullptr;
            uint32_t nw = (item.width <= 64) ? 1U : ((item.width + 63U) >> 6);
            if (nw == 1) {
                if (!cpp_bits_from_pylong_checked(slo_obj, item.width, true, true, &item.const_u64, 1)) {
                    Py_DECREF(seq);
                    return nullptr;
                }
            } else {
                item.const_big.resize(nw, 0);
                if (!cpp_bits_from_pylong_checked(slo_obj, item.width, true, true, item.const_big.data(), nw)) {
                    Py_DECREF(seq);
                    return nullptr;
                }
            }
        } else {
            if (!PyObject_TypeCheck(src_obj, &CppBitsType)) {
                Py_DECREF(seq);
                PyErr_SetString(PyExc_TypeError, "Net copy src must be CppBits or None");
                return nullptr;
            }
            item.src = reinterpret_cast<CppBitsObject*>(src_obj);
            Py_INCREF(src_obj);
            item.src_lo = static_cast<uint32_t>(PyLong_AsUnsignedLong(slo_obj));
            if (PyErr_Occurred()) { Py_DECREF(seq); return nullptr; }
        }
        step->net_copies.push_back(std::move(item));
    }
    Py_DECREF(seq);
    return PyLong_FromLong(add_step(self, std::move(step)));
}

static bool resolve_step_handles(CppSimEngineObject* self, PyObject* handles_obj,
                                 std::vector<SimStep*>& out)
{
    PyObject* seq = PySequence_Fast(handles_obj, "step_handles must be a sequence");
    if (!seq) return false;
    out.clear();
    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    PyObject** items = PySequence_Fast_ITEMS(seq);
    out.reserve(static_cast<size_t>(n));
    for (Py_ssize_t i = 0; i < n; ++i) {
        long h = PyLong_AsLong(items[i]);
        if (h < 0 || static_cast<size_t>(h) >= self->all_steps.size()) {
            Py_DECREF(seq);
            PyErr_SetString(PyExc_ValueError, "Invalid step handle");
            return false;
        }
        out.push_back(self->all_steps[static_cast<size_t>(h)].get());
    }
    Py_DECREF(seq);
    return true;
}

PyObject* Engine_make_scc_step(CppSimEngineObject* self, PyObject* args) {
    PyObject* sub_handles = nullptr;
    PyObject* watch_bits = nullptr;
    PyObject* watch_py = nullptr;
    const char* err_msg = nullptr;
    if (!PyArg_ParseTuple(args, "OOOs:make_scc_step",
            &sub_handles, &watch_bits, &watch_py, &err_msg)) {
        return nullptr;
    }

    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::SCC_LOOP;
    step->scc_err_msg = err_msg;

    if (!resolve_step_handles(self, sub_handles, step->scc_steps)) return nullptr;

    PyObject* bseq = PySequence_Fast(watch_bits, "watch_bits must be a sequence");
    if (!bseq) return nullptr;
    size_t total_words = 0;
    Py_ssize_t nb = PySequence_Fast_GET_SIZE(bseq);
    PyObject** bitems = PySequence_Fast_ITEMS(bseq);
    step->scc_watch_bits.reserve(static_cast<size_t>(nb));
    for (Py_ssize_t i = 0; i < nb; ++i) {
        if (!PyObject_TypeCheck(bitems[i], &CppBitsType)) {
            Py_DECREF(bseq);
            PyErr_SetString(PyExc_TypeError, "watch_bits must contain CppBits objects");
            return nullptr;
        }
        auto* b = reinterpret_cast<CppBitsObject*>(bitems[i]);
        Py_INCREF(b);
        step->scc_watch_bits.push_back(b);
        total_words += b->nwords;
    }
    Py_DECREF(bseq);
    step->scc_snap_buf.resize(total_words, 0);

    PyObject* pseq = PySequence_Fast(watch_py, "watch_py must be a sequence");
    if (!pseq) return nullptr;
    Py_ssize_t np = PySequence_Fast_GET_SIZE(pseq);
    PyObject** pitems = PySequence_Fast_ITEMS(pseq);
    step->scc_watch_py.reserve(static_cast<size_t>(np));
    for (Py_ssize_t i = 0; i < np; ++i) {
        PyObject* tup = pitems[i];
        if (!PyTuple_Check(tup) || PyTuple_GET_SIZE(tup) != 4) {
            Py_DECREF(pseq);
            PyErr_SetString(PyExc_TypeError, "watch_py item must be (host, attr_or_idx, is_list, has_clone)");
            return nullptr;
        }
        PyWatchItem pw;
        pw.host = PyTuple_GET_ITEM(tup, 0);
        Py_INCREF(pw.host);
        pw.is_list = PyObject_IsTrue(PyTuple_GET_ITEM(tup, 2)) != 0;
        pw.has_clone = PyObject_IsTrue(PyTuple_GET_ITEM(tup, 3)) != 0;
        if (pw.is_list) {
            pw.list_idx = PyLong_AsSsize_t(PyTuple_GET_ITEM(tup, 1));
        } else {
            pw.attr = PyTuple_GET_ITEM(tup, 1);
            Py_INCREF(pw.attr);
        }
        step->scc_watch_py.push_back(pw);
    }
    Py_DECREF(pseq);

    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_make_inport_check_step(CppSimEngineObject* self, PyObject* arg) {
    PyObject* seq = PySequence_Fast(arg, "checks must be a sequence");
    if (!seq) return nullptr;
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::INPORT_CHECK;

    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    PyObject** items = PySequence_Fast_ITEMS(seq);
    step->inport_checks.reserve(static_cast<size_t>(n));

    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject* tup = items[i];
        if (!PyTuple_Check(tup) || PyTuple_GET_SIZE(tup) != 4) {
            Py_DECREF(seq);
            PyErr_SetString(PyExc_TypeError, "check must be (host, attr_name, expected_obj, err_msg)");
            return nullptr;
        }
        InportCheckItem ic;
        ic.host = PyTuple_GET_ITEM(tup, 0);
        ic.attr = PyTuple_GET_ITEM(tup, 1);
        ic.expected = PyTuple_GET_ITEM(tup, 2);
        const char* msg = PyUnicode_AsUTF8(PyTuple_GET_ITEM(tup, 3));
        if (!msg) { Py_DECREF(seq); return nullptr; }
        ic.err_msg = msg;
        Py_INCREF(ic.host);
        Py_INCREF(ic.attr);
        Py_INCREF(ic.expected);
        step->inport_checks.push_back(std::move(ic));
    }
    Py_DECREF(seq);
    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_make_advance_cycle_step(CppSimEngineObject* self, PyObject*) {
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::ADVANCE_CYCLE;
    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_make_native_fn_step(CppSimEngineObject* self, PyObject* args) {
    int lib_id = 0;
    const char* sym = nullptr;
    const char* err_msg = "";
    if (!PyArg_ParseTuple(args, "is|s:make_native_fn_step", &lib_id, &sym, &err_msg)) {
        return nullptr;
    }
    if (lib_id < 0 || static_cast<size_t>(lib_id) >= self->dl_handles.size()) {
        PyErr_SetString(PyExc_ValueError, "Invalid lib_id");
        return nullptr;
    }
    void* fn_ptr = dlsym(self->dl_handles[static_cast<size_t>(lib_id)], sym);
    if (!fn_ptr) {
        PyErr_Format(PyExc_RuntimeError, "dlsym failed for '%s': %s", sym, dlerror());
        return nullptr;
    }
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::NATIVE_FN;
    step->native_fn = reinterpret_cast<NativeKernelFn>(fn_ptr);
    step->native_err_msg = err_msg;
    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_set_arena_layout(CppSimEngineObject* self, PyObject* args) {
    PyObject *ff32_obj, *comb32_obj, *ff64_obj, *comb64_obj;
    if (!PyArg_ParseTuple(args, "OOOO:set_arena_layout",
                          &ff32_obj, &comb32_obj, &ff64_obj, &comb64_obj)) {
        return nullptr;
    }
    detach_and_free_arena(self);

    PyObject* ff32_seq = PySequence_Fast(ff32_obj, "ff32 must be sequence");
    PyObject* comb32_seq = PySequence_Fast(comb32_obj, "comb32 must be sequence");
    PyObject* ff64_seq = PySequence_Fast(ff64_obj, "ff64 must be sequence");
    PyObject* comb64_seq = PySequence_Fast(comb64_obj, "comb64 must be sequence");
    if (!ff32_seq || !comb32_seq || !ff64_seq || !comb64_seq) {
        Py_XDECREF(ff32_seq); Py_XDECREF(comb32_seq);
        Py_XDECREF(ff64_seq); Py_XDECREF(comb64_seq);
        return nullptr;
    }

    size_t nf32 = static_cast<size_t>(PySequence_Fast_GET_SIZE(ff32_seq));
    size_t nc32 = static_cast<size_t>(PySequence_Fast_GET_SIZE(comb32_seq));
    size_t nf64 = static_cast<size_t>(PySequence_Fast_GET_SIZE(ff64_seq));
    size_t nc64 = static_cast<size_t>(PySequence_Fast_GET_SIZE(comb64_seq));

    // Add 8-element safety pad so 4-wide NEON/AVX2 tail loads never read OOB
    self->arena_ff32_v    = static_cast<uint32_t*>(alloc_aligned64((nf32 + 8) * sizeof(uint32_t)));
    self->arena_ff32_nx   = static_cast<uint32_t*>(alloc_aligned64((nf32 + 8) * sizeof(uint32_t)));
    self->arena_comb32    = static_cast<uint32_t*>(alloc_aligned64((nc32 + 8) * sizeof(uint32_t)));
    self->arena_comb32_nx = static_cast<uint32_t*>(alloc_aligned64((nc32 + 8) * sizeof(uint32_t)));
    self->arena_ff64_v    = static_cast<uint64_t*>(alloc_aligned64((nf64 + 8) * sizeof(uint64_t)));
    self->arena_ff64_nx   = static_cast<uint64_t*>(alloc_aligned64((nf64 + 8) * sizeof(uint64_t)));
    self->arena_comb64    = static_cast<uint64_t*>(alloc_aligned64((nc64 + 8) * sizeof(uint64_t)));
    self->arena_comb64_nx = static_cast<uint64_t*>(alloc_aligned64((nc64 + 8) * sizeof(uint64_t)));
    self->n_ff32 = nf32;
    self->n_comb32 = nc32;
    self->n_ff64 = nf64;
    self->n_comb64 = nc64;

    self->arena_bound_bits.reserve(nf32 + nc32 + nf64 + nc64);

    PyObject** items = PySequence_Fast_ITEMS(ff32_seq);
    for (size_t i = 0; i < nf32; ++i) {
        if (items[i] == Py_None) continue;
        auto* b = reinterpret_cast<CppBitsObject*>(items[i]);
        bits_attach_arena32(b, &self->arena_ff32_v[i], &self->arena_ff32_nx[i]);
        Py_INCREF(b);
        self->arena_bound_bits.push_back(b);
    }
    items = PySequence_Fast_ITEMS(comb32_seq);
    for (size_t i = 0; i < nc32; ++i) {
        if (items[i] == Py_None) continue;
        auto* b = reinterpret_cast<CppBitsObject*>(items[i]);
        bits_attach_arena32(b, &self->arena_comb32[i], &self->arena_comb32_nx[i]);
        Py_INCREF(b);
        self->arena_bound_bits.push_back(b);
    }
    items = PySequence_Fast_ITEMS(ff64_seq);
    for (size_t i = 0; i < nf64; ++i) {
        if (items[i] == Py_None) continue;
        auto* b = reinterpret_cast<CppBitsObject*>(items[i]);
        bits_attach_arena64(b, &self->arena_ff64_v[i], &self->arena_ff64_nx[i]);
        Py_INCREF(b);
        self->arena_bound_bits.push_back(b);
    }
    items = PySequence_Fast_ITEMS(comb64_seq);
    for (size_t i = 0; i < nc64; ++i) {
        if (items[i] == Py_None) continue;
        auto* b = reinterpret_cast<CppBitsObject*>(items[i]);
        bits_attach_arena64(b, &self->arena_comb64[i], &self->arena_comb64_nx[i]);
        Py_INCREF(b);
        self->arena_bound_bits.push_back(b);
    }

    Py_DECREF(ff32_seq); Py_DECREF(comb32_seq);
    Py_DECREF(ff64_seq); Py_DECREF(comb64_seq);
    Py_RETURN_NONE;
}

PyObject* Engine_make_native_arena_fn_step(CppSimEngineObject* self, PyObject* args) {
    int lib_id = 0;
    const char* sym = nullptr;
    const char* err_msg = "";
    if (!PyArg_ParseTuple(args, "is|s:make_native_arena_fn_step", &lib_id, &sym, &err_msg)) {
        return nullptr;
    }
    if (lib_id < 0 || static_cast<size_t>(lib_id) >= self->dl_handles.size()) {
        PyErr_SetString(PyExc_ValueError, "Invalid lib_id");
        return nullptr;
    }
    void* fn_ptr = dlsym(self->dl_handles[static_cast<size_t>(lib_id)], sym);
    if (!fn_ptr) {
        PyErr_Format(PyExc_RuntimeError, "dlsym failed for '%s': %s", sym, dlerror());
        return nullptr;
    }
    auto step = std::make_unique<SimStep>();
    step->kind = StepKind::NATIVE_ARENA_FN;
    step->arena_fn = reinterpret_cast<NativeArenaKernelFn>(fn_ptr);
    step->native_err_msg = err_msg;
    return PyLong_FromLong(add_step(self, std::move(step)));
}

PyObject* Engine_set_fast_arena_plan(CppSimEngineObject* self, PyObject* args) {
    int lib_id = 0;
    const char* init_sym = nullptr;
    const char* tick_sym = nullptr;
    const char* batch_sym = nullptr;
    int inport_handle = -1;
    const char* err_msg = "";
    if (!PyArg_ParseTuple(args, "isszi|s:set_fast_arena_plan",
                          &lib_id, &init_sym, &tick_sym, &batch_sym, &inport_handle, &err_msg)) {
        return nullptr;
    }
    if (lib_id < 0 || static_cast<size_t>(lib_id) >= self->dl_handles.size()) {
        PyErr_SetString(PyExc_ValueError, "Invalid lib_id");
        return nullptr;
    }
    void* h = self->dl_handles[static_cast<size_t>(lib_id)];
    void* p_init = dlsym(h, init_sym);
    void* p_tick = dlsym(h, tick_sym);
    void* p_batch = (batch_sym && batch_sym[0]) ? dlsym(h, batch_sym) : nullptr;
    if (!p_init || !p_tick) {
        PyErr_Format(PyExc_RuntimeError, "dlsym failed in set_fast_arena_plan: %s", dlerror());
        return nullptr;
    }
    self->fast_plan.enabled = true;
    self->fast_plan.init_up = reinterpret_cast<NativeArenaKernelFn>(p_init);
    self->fast_plan.tick_ff_up = reinterpret_cast<NativeArenaKernelFn>(p_tick);
    self->fast_plan.batch_loop = reinterpret_cast<NativeArenaBatchFn>(p_batch);
    self->fast_plan.inport_step =
        (inport_handle >= 0 && static_cast<size_t>(inport_handle) < self->all_steps.size())
            ? self->all_steps[static_cast<size_t>(inport_handle)].get()
            : nullptr;
    self->fast_plan.err_msg = err_msg;
    Py_RETURN_NONE;
}

PyObject* Engine_set_schedules(CppSimEngineObject* self, PyObject* args) {
    PyObject *tick_h, *eval_h, *up_h, *ff_h;
    if (!PyArg_ParseTuple(args, "OOOO:set_schedules", &tick_h, &eval_h, &up_h, &ff_h)) {
        return nullptr;
    }
    if (!resolve_step_handles(self, tick_h, self->tick_steps)) return nullptr;
    if (!resolve_step_handles(self, eval_h, self->eval_comb_steps)) return nullptr;
    if (!resolve_step_handles(self, up_h, self->update_steps)) return nullptr;
    if (!resolve_step_handles(self, ff_h, self->ff_steps)) return nullptr;
    Py_RETURN_NONE;
}

PyObject* Engine_tick(CppSimEngineObject* self, PyObject*) {
    if (__builtin_expect(self->fast_plan.enabled, 1)) {
        if (self->fast_plan.inport_step) {
            if (!exec_step(self, self->fast_plan.inport_step)) return nullptr;
        }
        uint64_t cur_epoch = g_py_write_epoch;
        if (!self->comb_valid || self->last_py_write_epoch != cur_epoch) {
            int rc = self->fast_plan.init_up(
                self->arena_ff32_v, self->arena_ff32_nx, self->arena_comb32,
                self->arena_ff64_v, self->arena_ff64_nx, self->arena_comb64,
                self->signal_table.data()
            );
            if (__builtin_expect(rc != 0, 0)) {
                PyObject* exc = self->cyclic_error_cls ? self->cyclic_error_cls : PyExc_RuntimeError;
                PyErr_SetString(exc, self->fast_plan.err_msg.empty()
                    ? "Combinational loop detected at runtime after 100 iters!"
                    : self->fast_plan.err_msg.c_str());
                return nullptr;
            }
        }
        // Invalidate comb_valid before committing FF state so a mid-tick
        // combinational loop exception cannot leave comb_valid stale.
        self->comb_valid = false;
        int rc = self->fast_plan.tick_ff_up(
            self->arena_ff32_v, self->arena_ff32_nx, self->arena_comb32,
            self->arena_ff64_v, self->arena_ff64_nx, self->arena_comb64,
            self->signal_table.data()
        );
        if (__builtin_expect(rc != 0, 0)) {
            PyObject* exc = self->cyclic_error_cls ? self->cyclic_error_cls : PyExc_RuntimeError;
            PyErr_SetString(exc, self->fast_plan.err_msg.empty()
                ? "Combinational loop detected at runtime after 100 iters!"
                : self->fast_plan.err_msg.c_str());
            return nullptr;
        }
        self->simulated_cycles += 1;
        self->comb_valid = true;
        self->last_py_write_epoch = cur_epoch;
        Py_RETURN_NONE;
    }
    if (!exec_steps(self, self->tick_steps)) return nullptr;
    Py_RETURN_NONE;
}

PyObject* Engine_tick_n(CppSimEngineObject* self, PyObject* arg) {
    long long n = PyLong_AsLongLong(arg);
    if (n == -1 && PyErr_Occurred()) return nullptr;
    if (n <= 0) Py_RETURN_NONE;

    if (self->fast_plan.enabled && self->fast_plan.batch_loop != nullptr) {
        if (self->fast_plan.inport_step) {
            if (!exec_step(self, self->fast_plan.inport_step)) return nullptr;
        }
        uint64_t cur_epoch = g_py_write_epoch;
        if (!self->comb_valid || self->last_py_write_epoch != cur_epoch) {
            int rc = self->fast_plan.init_up(
                self->arena_ff32_v, self->arena_ff32_nx, self->arena_comb32,
                self->arena_ff64_v, self->arena_ff64_nx, self->arena_comb64,
                self->signal_table.data()
            );
            if (__builtin_expect(rc != 0, 0)) {
                PyObject* exc = self->cyclic_error_cls ? self->cyclic_error_cls : PyExc_RuntimeError;
                PyErr_SetString(exc, self->fast_plan.err_msg.empty()
                    ? "Combinational loop detected at runtime after 100 iters!"
                    : self->fast_plan.err_msg.c_str());
                return nullptr;
            }
        }
        // Invalidate comb_valid before committing FF state so a mid-batch
        // combinational loop exception cannot leave comb_valid stale.
        self->comb_valid = false;
        int rc = self->fast_plan.batch_loop(
            static_cast<uint64_t>(n),
            self->arena_ff32_v, self->arena_ff32_nx, self->arena_comb32,
            self->arena_ff64_v, self->arena_ff64_nx, self->arena_comb64,
            self->signal_table.data()
        );
        if (__builtin_expect(rc != 0, 0)) {
            PyObject* exc = self->cyclic_error_cls ? self->cyclic_error_cls : PyExc_RuntimeError;
            PyErr_SetString(exc, self->fast_plan.err_msg.empty()
                ? "Combinational loop detected at runtime after 100 iters!"
                : self->fast_plan.err_msg.c_str());
            return nullptr;
        }
        self->simulated_cycles += static_cast<uint64_t>(n);
        self->comb_valid = true;
        self->last_py_write_epoch = cur_epoch;
        Py_RETURN_NONE;
    }

    for (long long i = 0; i < n; ++i) {
        if (!exec_steps(self, self->tick_steps)) return nullptr;
    }
    Py_RETURN_NONE;
}

PyObject* Engine_eval_comb(CppSimEngineObject* self, PyObject*) {
    if (!exec_steps(self, self->eval_comb_steps)) return nullptr;
    self->comb_valid = true;
    self->last_py_write_epoch = g_py_write_epoch;
    Py_RETURN_NONE;
}

PyObject* Engine_run_up(CppSimEngineObject* self, PyObject*) {
    if (!exec_steps(self, self->update_steps)) return nullptr;
    self->comb_valid = true;
    self->last_py_write_epoch = g_py_write_epoch;
    Py_RETURN_NONE;
}

PyObject* Engine_run_ff(CppSimEngineObject* self, PyObject*) {
    self->comb_valid = false;
    if (!exec_steps(self, self->ff_steps)) return nullptr;
    Py_RETURN_NONE;
}

PyObject* Engine_cycle_count(CppSimEngineObject* self, PyObject*) {
    return PyLong_FromUnsignedLongLong(self->simulated_cycles);
}

PyObject* Engine_get_cycles(CppSimEngineObject* self, void*) {
    return PyLong_FromUnsignedLongLong(self->simulated_cycles);
}

int Engine_set_cycles(CppSimEngineObject* self, PyObject* val, void*) {
    unsigned long long c = PyLong_AsUnsignedLongLong(val);
    if (c == static_cast<unsigned long long>(-1) && PyErr_Occurred()) return -1;
    self->simulated_cycles = static_cast<uint64_t>(c);
    return 0;
}

PyGetSetDef Engine_getset[] = {
    {"simulated_cycles", (getter)Engine_get_cycles, (setter)Engine_set_cycles, "Simulated cycle count", nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr}
};

PyMethodDef Engine_methods[] = {
    {"set_cyclic_error",       (PyCFunction)Engine_set_cyclic_error,       METH_O,       "Set UpblkCyclicError class"},
    {"set_signal_table",         (PyCFunction)Engine_set_signal_table,         METH_O,       "Set CppBits signal table for native kernels"},
    {"set_arena_layout",         (PyCFunction)Engine_set_arena_layout,         METH_VARARGS, "Attach CppBits objects to contiguous split-width SoA Arena"},
    {"load_native_lib",          (PyCFunction)Engine_load_native_lib,          METH_VARARGS, "Load compiled native .so"},
    {"make_py_step",             (PyCFunction)Engine_make_py_step,             METH_O,       "Create PyCallable step"},
    {"make_flip_step",           (PyCFunction)Engine_make_flip_step,           METH_VARARGS, "Create FlipAll step"},
    {"make_net_copy_step",       (PyCFunction)Engine_make_net_copy_step,       METH_O,       "Create NetCopy step"},
    {"make_scc_step",            (PyCFunction)Engine_make_scc_step,            METH_VARARGS, "Create SCCLoop step"},
    {"make_inport_check_step",   (PyCFunction)Engine_make_inport_check_step,   METH_O,       "Create InportCheck step"},
    {"make_advance_cycle_step",  (PyCFunction)Engine_make_advance_cycle_step,  METH_NOARGS,  "Create AdvanceCycle step"},
    {"make_native_fn_step",      (PyCFunction)Engine_make_native_fn_step,      METH_VARARGS, "Create NativeFn step"},
    {"make_native_arena_fn_step",(PyCFunction)Engine_make_native_arena_fn_step,METH_VARARGS, "Create NativeArenaFn step"},
    {"set_fast_arena_plan",      (PyCFunction)Engine_set_fast_arena_plan,      METH_VARARGS, "Configure fast pure-RTL arena tick & batch plan"},
    {"set_schedules",          (PyCFunction)Engine_set_schedules,          METH_VARARGS, "Set tick/eval_comb/update/ff schedules"},
    {"tick",                   (PyCFunction)Engine_tick,                   METH_NOARGS,  "Execute one simulation cycle"},
    {"tick_n",                 (PyCFunction)Engine_tick_n,                 METH_O,       "Execute N simulation cycles"},
    {"eval_comb",              (PyCFunction)Engine_eval_comb,              METH_NOARGS,  "Evaluate combinational logic"},
    {"run_up",                 (PyCFunction)Engine_run_up,                 METH_NOARGS,  "Run update schedule"},
    {"run_ff",                 (PyCFunction)Engine_run_ff,                 METH_NOARGS,  "Run ff+flip schedule"},
    {"cycle_count",            (PyCFunction)Engine_cycle_count,            METH_NOARGS,  "Get simulated cycles"},
    {nullptr, nullptr, 0, nullptr}
};

} // anonymous namespace

PyTypeObject CppSimEngineType = {
    PyVarObject_HEAD_INIT(nullptr, 0)
    /*tp_name=*/            "_pymtl3_cpp_sim.CppSimEngine",
    /*tp_basicsize=*/       sizeof(CppSimEngineObject),
    /*tp_itemsize=*/        0,
    /*tp_dealloc=*/         (destructor)Engine_dealloc,
    /*tp_vectorcall_offset=*/0,
    /*tp_getattr=*/         nullptr,
    /*tp_setattr=*/         nullptr,
    /*tp_as_async=*/        nullptr,
    /*tp_repr=*/            nullptr,
    /*tp_as_number=*/       nullptr,
    /*tp_as_sequence=*/     nullptr,
    /*tp_as_mapping=*/      nullptr,
    /*tp_hash=*/            nullptr,
    /*tp_call=*/            nullptr,
    /*tp_str=*/             nullptr,
    /*tp_getattro=*/        nullptr,
    /*tp_setattro=*/        nullptr,
    /*tp_as_buffer=*/       nullptr,
    /*tp_flags=*/           Py_TPFLAGS_DEFAULT,
    /*tp_doc=*/             "C++ simulation engine for PyMTL3",
    /*tp_traverse=*/        nullptr,
    /*tp_clear=*/           nullptr,
    /*tp_richcompare=*/     nullptr,
    /*tp_weaklistoffset=*/  0,
    /*tp_iter=*/            nullptr,
    /*tp_iternext=*/        nullptr,
    /*tp_methods=*/         Engine_methods,
    /*tp_members=*/         nullptr,
    /*tp_getset=*/          Engine_getset,
    /*tp_base=*/            nullptr,
    /*tp_dict=*/            nullptr,
    /*tp_descr_get=*/       nullptr,
    /*tp_descr_set=*/       nullptr,
    /*tp_dictoffset=*/      0,
    /*tp_init=*/            nullptr,
    /*tp_alloc=*/           nullptr,
    /*tp_new=*/             Engine_new,
    /*tp_free=*/            nullptr,
    /*tp_is_gc=*/           nullptr,
    /*tp_bases=*/           nullptr,
    /*tp_mro=*/             nullptr,
    /*tp_cache=*/           nullptr,
    /*tp_subclasses=*/      nullptr,
    /*tp_weaklist=*/        nullptr,
    /*tp_del=*/             nullptr,
    /*tp_version_tag=*/     0,
    /*tp_finalize=*/        nullptr,
    /*tp_vectorcall=*/      nullptr,
};
