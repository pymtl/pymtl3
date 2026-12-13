#include "cpp_scheduler.h"
#include <algorithm>
#include <cstdint>
#include <queue>
#include <string>
#include <utility>
#include <vector>

// =========================================================================
// Native C++17 Kosaraju SCC + Condensation DAG Topo Sort + Intra-SCC BFS
// =========================================================================
// Replaces Python DynamicSchedulePass's Kosaraju + topological sort + BFS
// with flat C++ vectors (no Python dict/set/recursion overhead).

PyObject* cpp_schedule_sccs(PyObject*, PyObject* args) {
    Py_ssize_t num_nodes_ss = 0;
    PyObject* edges_obj = nullptr;
    PyObject* names_obj = nullptr;

    if (!PyArg_ParseTuple(args, "nO|O:schedule_sccs", &num_nodes_ss, &edges_obj, &names_obj)) {
        return nullptr;
    }
    if (num_nodes_ss < 0) {
        PyErr_SetString(PyExc_ValueError, "num_nodes must be non-negative");
        return nullptr;
    }
    const int N = static_cast<int>(num_nodes_ss);

    std::vector<std::vector<int>> G(N), G_T(N);

    PyObject* edges_seq = PySequence_Fast(edges_obj, "edges must be a sequence");
    if (!edges_seq) return nullptr;
    const Py_ssize_t num_edges = PySequence_Fast_GET_SIZE(edges_seq);
    PyObject** edge_items = PySequence_Fast_ITEMS(edges_seq);

    for (Py_ssize_t i = 0; i < num_edges; ++i) {
        PyObject* pair = edge_items[i];
        if (!PyTuple_Check(pair) || PyTuple_GET_SIZE(pair) != 2) {
            Py_DECREF(edges_seq);
            PyErr_SetString(PyExc_TypeError, "Each edge must be a 2-tuple (u, v)");
            return nullptr;
        }
        long u = PyLong_AsLong(PyTuple_GET_ITEM(pair, 0));
        long v = PyLong_AsLong(PyTuple_GET_ITEM(pair, 1));
        if (u < 0 || u >= N || v < 0 || v >= N) {
            Py_DECREF(edges_seq);
            PyErr_SetString(PyExc_ValueError, "Edge vertex index out of range");
            return nullptr;
        }
        G[u].push_back(static_cast<int>(v));
        G_T[v].push_back(static_cast<int>(u));
    }
    Py_DECREF(edges_seq);

    // Optional node names for deterministic intra-SCC entry ordering
    std::vector<std::string> names(N);
    if (names_obj && names_obj != Py_None) {
        PyObject* names_seq = PySequence_Fast(names_obj, "names must be a sequence");
        if (!names_seq) return nullptr;
        if (PySequence_Fast_GET_SIZE(names_seq) == N) {
            PyObject** items = PySequence_Fast_ITEMS(names_seq);
            for (int i = 0; i < N; ++i) {
                const char* s = PyUnicode_AsUTF8(items[i]);
                if (s) names[i] = s;
            }
        }
        Py_DECREF(names_seq);
    }

    // 1. Kosaraju Pass 1: iterative post-order DFS on G
    std::vector<int> PO;
    PO.reserve(N);
    std::vector<uint8_t> visited(N, 0);
    std::vector<std::pair<int, uint8_t>> stack;
    stack.reserve(N * 2);

    for (int start = 0; start < N; ++start) {
        if (visited[start]) continue;
        stack.emplace_back(start, 0);
        while (!stack.empty()) {
            auto [u, second] = stack.back();
            stack.pop_back();
            if (second) {
                PO.push_back(u);
            } else if (!visited[u]) {
                visited[u] = 1;
                stack.emplace_back(u, 1);
                const auto& adj = G[u];
                for (int i = static_cast<int>(adj.size()) - 1; i >= 0; --i) {
                    if (!visited[adj[i]]) {
                        stack.emplace_back(adj[i], 0);
                    }
                }
            }
        }
    }

    // 2. Kosaraju Pass 2: BFS on G_T in reverse post-order to extract SCCs
    std::vector<std::vector<int>> SCCs;
    std::vector<int> v_scc(N, -1);
    std::fill(visited.begin(), visited.end(), 0);
    std::deque<int> Q;

    for (int i = static_cast<int>(PO.size()) - 1; i >= 0; --i) {
        int u0 = PO[i];
        if (visited[u0]) continue;
        int scc_idx = static_cast<int>(SCCs.size());
        SCCs.emplace_back();
        auto& comp = SCCs.back();
        visited[u0] = 1;
        Q.push_back(u0);
        comp.push_back(u0);
        while (!Q.empty()) {
            int u = Q.front();
            Q.pop_front();
            v_scc[u] = scc_idx;
            for (int v : G_T[u]) {
                if (!visited[v]) {
                    visited[v] = 1;
                    Q.push_back(v);
                    comp.push_back(v);
                }
            }
        }
    }

    const int num_sccs = static_cast<int>(SCCs.size());

    // 3. Build condensation DAG (deduplicated adjacency)
    std::vector<std::vector<int>> G_new(num_sccs);
    std::vector<int> in_deg(num_sccs, 0);
    std::vector<int> seen_mark(num_sccs, -1);

    for (int s = 0; s < num_sccs; ++s) {
        for (int u : SCCs[s]) {
            for (int v : G[u]) {
                int sv = v_scc[v];
                if (sv != s && seen_mark[sv] != s) {
                    seen_mark[sv] = s;
                    G_new[s].push_back(sv);
                    in_deg[sv]++;
                }
            }
        }
    }

    // 4. Topological sort on SCCs (matching DynamicSchedulePass DFS-like stack pop)
    std::vector<int> scc_pred(num_sccs, -1);
    std::vector<int> scc_schedule;
    scc_schedule.reserve(num_sccs);

    std::vector<int> topo_q;
    topo_q.reserve(num_sccs);
    for (int i = 0; i < num_sccs; ++i) {
        if (in_deg[i] == 0) {
            topo_q.push_back(i);
            scc_pred[i] = -1;
        }
    }

    while (!topo_q.empty()) {
        int u = topo_q.back();
        topo_q.pop_back();
        scc_schedule.push_back(u);
        for (int v : G_new[u]) {
            if (--in_deg[v] == 0) {
                topo_q.push_back(v);
                scc_pred[v] = u;
            }
        }
    }

    // 5. Intra-SCC linear schedule (BFS heuristic matching DynamicSchedulePass)
    PyObject* result = PyList_New(num_sccs);
    if (!result) return nullptr;

    std::vector<int> in_scc_mark(N, -1);
    std::vector<int> bfs_vis(N, -1);
    std::vector<int> scc_in_deg(N, 0);

    for (int idx = 0; idx < num_sccs; ++idx) {
        int s = scc_schedule[idx];
        const auto& comp = SCCs[s];

        if (comp.size() == 1) {
            PyObject* nodes = PyList_New(1);
            PyList_SET_ITEM(nodes, 0, PyLong_FromLong(comp[0]));
            PyObject* entry = PyTuple_Pack(2, Py_False, nodes);
            Py_DECREF(nodes);
            PyList_SET_ITEM(result, idx, entry);
            continue;
        }

        // Non-trivial SCC
        for (int u : comp) {
            in_scc_mark[u] = idx;
            scc_in_deg[u] = 0;
        }

        std::deque<int> bfs_q;
        int pred_scc = scc_pred[s];

        if (pred_scc < 0) {
            for (int u : comp) {
                for (int v : G[u]) {
                    if (in_scc_mark[v] == idx) {
                        scc_in_deg[v]++;
                    }
                }
            }
            int best = comp[0];
            for (int u : comp) {
                if (scc_in_deg[u] > scc_in_deg[best]) best = u;
            }
            bfs_q.push_back(best);
            bfs_vis[best] = idx;
        } else {
            std::vector<int> sorted_comp = comp;
            std::sort(sorted_comp.begin(), sorted_comp.end(), [&](int a, int b) {
                return names[a] < names[b];
            });
            for (int u : sorted_comp) {
                for (int prev : G_T[u]) {
                    if (v_scc[prev] == pred_scc) {
                        if (bfs_vis[u] != idx) {
                            bfs_vis[u] = idx;
                            bfs_q.push_back(u);
                        }
                        break;
                    }
                }
            }
            if (bfs_q.empty()) {
                bfs_vis[sorted_comp[0]] = idx;
                bfs_q.push_back(sorted_comp[0]);
            }
        }

        std::vector<int> linear_order;
        linear_order.reserve(comp.size());
        while (!bfs_q.empty()) {
            int u = bfs_q.front();
            bfs_q.pop_front();
            linear_order.push_back(u);
            for (int v : G[u]) {
                if (in_scc_mark[v] == idx && bfs_vis[v] != idx) {
                    bfs_vis[v] = idx;
                    bfs_q.push_back(v);
                }
            }
        }
        // Ensure any unreached vertices in SCC are included (defensive)
        for (int u : comp) {
            if (bfs_vis[u] != idx) {
                linear_order.push_back(u);
            }
        }

        PyObject* nodes = PyList_New(static_cast<Py_ssize_t>(linear_order.size()));
        for (size_t k = 0; k < linear_order.size(); ++k) {
            PyList_SET_ITEM(nodes, static_cast<Py_ssize_t>(k), PyLong_FromLong(linear_order[k]));
        }
        PyObject* entry = PyTuple_Pack(2, Py_True, nodes);
        Py_DECREF(nodes);
        PyList_SET_ITEM(result, idx, entry);
    }

    return result;
}
