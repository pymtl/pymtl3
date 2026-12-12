//========================================================================
// scheduler.rs
//========================================================================
// Native Rust Kosaraju SCC decomposition, condensation-DAG topological
// sort, and intra-SCC BFS heuristic scheduler for PyMTL3's update-block
// dependency graph (`RustSchedulePass`).
//
// Matches `DynamicSchedulePass.py` semantics while running in O(V + E)
// native Rust using flat `Vec` adjacency lists and iterative DFS (so
// arbitrarily deep netlists never hit Python or OS recursion limits).
//
// Author : Yanghui Ou
//   Date : Dec 11, 2026

use std::collections::VecDeque;

use pyo3::prelude::*;

//------------------------------------------------------------------------
// schedule_sccs
//------------------------------------------------------------------------
// Input:
// - `num_nodes`: number of intra-cycle update blocks (0..num_nodes)
// - `edges`: directed constraint edges `(u, v)` meaning `u` runs
//   before `v`
// - `node_names`: block names used to break ties deterministically when
//   seeding intra-SCC BFS (matching `DynamicSchedulePass.py`)
//
// Output:
// - `Vec<Vec<usize>>` in topological condensation-DAG order. Each inner
//   `Vec` has length 1 for a normal acyclic block, or length >= 2 for a
//   combinational SCC ordered by intra-SCC BFS.

#[pyfunction]
pub fn schedule_sccs(
  num_nodes: usize,
  edges: Vec<(usize, usize)>,
  node_names: Vec<String>,
) -> PyResult<Vec<Vec<usize>>> {
  if num_nodes == 0 {
    return Ok(Vec::new());
  }

  // Build forward (`adj`) and transpose (`radj`) adjacency lists.
  let mut adj: Vec<Vec<usize>> = vec![Vec::new(); num_nodes];
  let mut radj: Vec<Vec<usize>> = vec![Vec::new(); num_nodes];
  for &(u, v) in &edges {
    if u < num_nodes && v < num_nodes {
      adj[u].push(v);
      radj[v].push(u);
    }
  }

  //----------------------------------------------------------------------
  // Pass 1: Iterative DFS on `adj` to compute post-order finish list
  //----------------------------------------------------------------------
  // Explicit `(node, next_edge_idx)` stack avoids stack overflow on deep
  // combinational chains (e.g. 10,000-stage netlists).

  let mut visited = vec![false; num_nodes];
  let mut finish_order = Vec::with_capacity(num_nodes);
  let mut stack: Vec<(usize, usize)> = Vec::new();

  for start in 0..num_nodes {
    if visited[start] {
      continue;
    }
    visited[start] = true;
    stack.push((start, 0));
    while let Some((u, idx)) = stack.last_mut() {
      let node = *u;
      if *idx < adj[node].len() {
        let nxt = adj[node][*idx];
        *idx += 1;
        if !visited[nxt] {
          visited[nxt] = true;
          stack.push((nxt, 0));
        }
      } else {
        finish_order.push(node);
        stack.pop();
      }
    }
  }

  //----------------------------------------------------------------------
  // Pass 2: Iterative BFS on `radj` in reverse finish order -> SCCs
  //----------------------------------------------------------------------

  let mut comp_id = vec![usize::MAX; num_nodes];
  let mut sccs: Vec<Vec<usize>> = Vec::new();
  let mut bfs_queue: VecDeque<usize> = VecDeque::new();

  for &start in finish_order.iter().rev() {
    if comp_id[start] != usize::MAX {
      continue;
    }
    let cid = sccs.len();
    let mut members = Vec::new();
    comp_id[start] = cid;
    bfs_queue.push_back(start);
    while let Some(u) = bfs_queue.pop_front() {
      members.push(u);
      for &v in &radj[u] {
        if comp_id[v] == usize::MAX {
          comp_id[v] = cid;
          bfs_queue.push_back(v);
        }
      }
    }
    sccs.push(members);
  }

  let num_sccs = sccs.len();

  //----------------------------------------------------------------------
  // Pass 3: Build deduplicated condensation DAG & Kahn topological sort
  //----------------------------------------------------------------------

  let mut dag_adj: Vec<Vec<usize>> = vec![Vec::new(); num_sccs];
  let mut indeg = vec![0usize; num_sccs];
  for &(u, v) in &edges {
    if u < num_nodes && v < num_nodes {
      let cu = comp_id[u];
      let cv = comp_id[v];
      if cu != cv {
        dag_adj[cu].push(cv);
      }
    }
  }
  for vs in &mut dag_adj {
    vs.sort_unstable();
    vs.dedup();
    for &cv in vs.iter() {
      indeg[cv] += 1;
    }
  }

  let mut scc_pred: Vec<Option<usize>> = vec![None; num_sccs];
  let mut ready: Vec<usize> =
    (0..num_sccs).filter(|&c| indeg[c] == 0).collect();
  let mut scc_order = Vec::with_capacity(num_sccs);

  // Stack pop matches `DynamicSchedulePass.py`'s `Q.pop()` traversal.
  while let Some(u) = ready.pop() {
    scc_order.push(u);
    for &v in &dag_adj[u] {
      indeg[v] -= 1;
      if indeg[v] == 0 {
        scc_pred[v] = Some(u);
        ready.push(v);
      }
    }
  }

  //----------------------------------------------------------------------
  // Pass 4: Intra-SCC BFS heuristic ordering
  //----------------------------------------------------------------------
  // Minimizes fixed-point convergence iterations by seeding BFS from
  // SCC entry blocks (successors of `scc_pred`, or the highest internal
  // in-degree node if this SCC has no predecessor).

  let mut result: Vec<Vec<usize>> = Vec::with_capacity(num_sccs);
  let mut in_bfs = vec![false; num_nodes];

  for &cid in &scc_order {
    let scc = &sccs[cid];
    if scc.len() == 1 {
      result.push(vec![scc[0]]);
      continue;
    }

    let mut q: VecDeque<usize> = VecDeque::new();
    match scc_pred[cid] {
      None => {
        // Seed with node having highest internal in-degree.
        let mut best_node = scc[0];
        let mut best_in = 0usize;
        for &u in scc {
          let cnt =
            radj[u].iter().filter(|&&p| comp_id[p] == cid).count();
          if cnt >= best_in {
            best_in = cnt;
            best_node = u;
          }
        }
        q.push_back(best_node);
        in_bfs[best_node] = true;
      }
      Some(pred_cid) => {
        // Seed with SCC nodes receiving edges from `pred_cid`, sorted by
        // host-qualified name for deterministic scheduling. When a
        // predecessor broadcasts to >2 nodes of a cycle (e.g. a ring),
        // seed only the first entry node so BFS walks forward along
        // `adj` instead of firing all ring nodes before any net copy.
        let mut sorted_scc = scc.clone();
        sorted_scc.sort_by(|&a, &b| {
          let na = node_names.get(a).map(String::as_str).unwrap_or("");
          let nb = node_names.get(b).map(String::as_str).unwrap_or("");
          na.cmp(nb).then_with(|| a.cmp(&b))
        });
        let entries: Vec<usize> = sorted_scc
          .iter()
          .copied()
          .filter(|&u| radj[u].iter().any(|&p| comp_id[p] == pred_cid))
          .collect();
        if entries.is_empty() {
          q.push_back(sorted_scc[0]);
          in_bfs[sorted_scc[0]] = true;
        } else if entries.len() <= 2 {
          for u in entries {
            q.push_back(u);
            in_bfs[u] = true;
          }
        } else {
          q.push_back(entries[0]);
          in_bfs[entries[0]] = true;
        }
      }
    }

    let mut linear = Vec::with_capacity(scc.len());
    while let Some(u) = q.pop_front() {
      linear.push(u);
      for &v in &adj[u] {
        if comp_id[v] == cid && !in_bfs[v] {
          in_bfs[v] = true;
          q.push_back(v);
        }
      }
    }

    // Defensive check: ensure every member appears and clear flags.
    for &u in scc {
      if !in_bfs[u] {
        linear.push(u);
      }
      in_bfs[u] = false;
    }
    result.push(linear);
  }

  Ok(result)
}
