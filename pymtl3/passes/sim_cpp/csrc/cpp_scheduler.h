#pragma once
#include <Python.h>

// schedule_sccs(num_nodes, edges, node_names) -> list of (is_scc_bool, node_indices_list)
PyObject* cpp_schedule_sccs(PyObject* self, PyObject* args);
