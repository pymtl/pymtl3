//========================================================================
// cpp_bits.h
//========================================================================
// Author : Moyang Wang
//   Date : Dec 15, 2026

#pragma once

#include "cpp_bits_abi.h"

extern PyTypeObject CppBitsType;

// Monotonic counter incremented whenever Python mutates any CppBitsObject via @=
// or slice @=; used by CppSimEngine for sound dirty-inport gating.
extern uint64_t g_py_write_epoch;

// Fast constructors for internal C++ use
CppBitsObject* CppBits_NewU64(uint32_t nbits, uint64_t val);
CppBitsObject* CppBits_NewBig(uint32_t nbits);
CppBitsObject* CppBits_Clone(const CppBitsObject* src);

// Helper functions exported to Python
PyObject* cpp_concat(PyObject* self, PyObject* const* args, Py_ssize_t nargs);
PyObject* cpp_trunc(PyObject* self, PyObject* const* args, Py_ssize_t nargs);
PyObject* cpp_zext(PyObject* self, PyObject* const* args, Py_ssize_t nargs);
PyObject* cpp_sext(PyObject* self, PyObject* const* args, Py_ssize_t nargs);
PyObject* cpp_reduce_and(PyObject* self, PyObject* arg);
PyObject* cpp_reduce_or(PyObject* self, PyObject* arg);
PyObject* cpp_reduce_xor(PyObject* self, PyObject* arg);

// Conversion helpers for CppSimEngine
bool cpp_bits_from_pylong_checked(PyObject* py_int, uint32_t nbits, bool allow_signed,
                                  bool trunc_int, uint64_t* out_words, uint32_t nwords);
PyObject* cpp_bits_to_pylong_uint(const CppBitsObject* b);
