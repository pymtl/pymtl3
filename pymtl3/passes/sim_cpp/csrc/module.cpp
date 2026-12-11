#include "cpp_bits.h"
#include "cpp_scheduler.h"
#include "cpp_sim_engine.h"

static PyMethodDef module_methods[] = {
    {"schedule_sccs", cpp_schedule_sccs,                           METH_VARARGS,  "C++ Kosaraju SCC + topo sort + intra-SCC BFS"},
    {"concat",        reinterpret_cast<PyCFunction>(reinterpret_cast<void*>(cpp_concat)), METH_FASTCALL, "Fast C++ Bits concat"},
    {"trunc",         reinterpret_cast<PyCFunction>(reinterpret_cast<void*>(cpp_trunc)),  METH_FASTCALL, "Fast C++ Bits trunc"},
    {"zext",          reinterpret_cast<PyCFunction>(reinterpret_cast<void*>(cpp_zext)),   METH_FASTCALL, "Fast C++ Bits zext"},
    {"sext",          reinterpret_cast<PyCFunction>(reinterpret_cast<void*>(cpp_sext)),   METH_FASTCALL, "Fast C++ Bits sext"},
    {"reduce_and",    (PyCFunction)cpp_reduce_and,                 METH_O,        "Fast C++ Bits reduce_and"},
    {"reduce_or",     (PyCFunction)cpp_reduce_or,                  METH_O,        "Fast C++ Bits reduce_or"},
    {"reduce_xor",    (PyCFunction)cpp_reduce_xor,                 METH_O,        "Fast C++ Bits reduce_xor"},
    {nullptr, nullptr, 0, nullptr}
};

static PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT,
    "_pymtl3_cpp_sim",
    "C++17 simulation engine and Bits runtime for PyMTL3",
    -1,
    module_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr
};

PyMODINIT_FUNC PyInit__pymtl3_cpp_sim(void) {
    if (PyType_Ready(&CppBitsType) < 0) return nullptr;
    if (PyType_Ready(&CppSimEngineType) < 0) return nullptr;

    PyObject* m = PyModule_Create(&module_def);
    if (!m) return nullptr;

    Py_INCREF(&CppBitsType);
    if (PyModule_AddObject(m, "Bits", reinterpret_cast<PyObject*>(&CppBitsType)) < 0) {
        Py_DECREF(&CppBitsType);
        Py_DECREF(m);
        return nullptr;
    }

    Py_INCREF(&CppSimEngineType);
    if (PyModule_AddObject(m, "CppSimEngine", reinterpret_cast<PyObject*>(&CppSimEngineType)) < 0) {
        Py_DECREF(&CppSimEngineType);
        Py_DECREF(m);
        return nullptr;
    }

    PyModule_AddIntConstant(m, "ABI_VERSION", PYMTL3_CPP_ABI_VERSION);
    return m;
}
