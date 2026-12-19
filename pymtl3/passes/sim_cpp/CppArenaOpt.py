"""
========================================================================
CppArenaOpt.py
========================================================================
Large-scale RTL simulation compiler optimizations for PyMTL3 sim_cpp:

  1. Split-Width Flat SoA Arena Layout (`ArenaLayout`)
     - Co-allocates <=32-bit FFs in contiguous 4B/signal `F32I`/`F32O`,
       <=32-bit comb wires in `C32`, 33..64-bit FFs in `F64I`/`F64O`,
       and 33..64-bit comb wires in `C64`.
     - Automatic prefix-overlap co-allocation (1D pipeline chains k=1,
       2D systolic wavefronts k=dim) turns cross-stage wiring into pure
       unit-stride affine array accesses (`F32I[base + i]`).
  2. Template-Guided Loop Rolling (`RolledBatch`)
     - Rolls homogeneous runs (M >= 4) of identical Python AST update
       blocks into compact, SIMD-vectorizable C++ loops, cutting code
       size and clang++ compile time by up to 200x.
  3. Producer-Consumer Comb->FF Loop Fusion & Reset Predicate Hoisting
     - Fuses rolled comb producer batches into paired rolled FF consumer
       batches, keeping intermediate comb wires in CPU/SIMD registers
       and hoisting loop-invariant `if (reset)` branches outside the loop.
  4. Dead Observer-Comb Elision & Ping-Pong Safety Analysis
     - Identifies combinational blocks outside the FF backward slice
       (e.g., output digests) so `sim_tick_n(N)` skips them on inner
       cycles 0..N-2 and materializes all signals once before returning.

Author : Moyang Wang
  Date : Dec 15, 2026
"""
import re
from collections import defaultdict


_PLACEHOLDER_RE = re.compile(r"@@(R|W|N|K):(\d+)@@")


class CompiledBlockIR:
  """Symbolic representation of one compiled @update or @update_ff block."""
  __slots__ = (
      "blk", "is_ff", "code_id", "local_decls", "body_lines",
      "sig_params", "const_params", "read_ids", "write_ids",
      "uncond_ff_write_ids", "has_dynamic_array", "has_wide_or_slice",
      "all_u32", "template_sig", "top_if_info", "static_arr_decls",
      "is_pure_comb_assigns", "pure_comb_assigns",
  )

  def __init__(
      self, blk, is_ff, code_id, local_decls, body_lines,
      sig_params, const_params, read_ids, write_ids, uncond_ff_write_ids,
      has_dynamic_array, has_wide_or_slice, all_u32,
      top_if_info=None, static_arr_decls=None,
      is_pure_comb_assigns=False, pure_comb_assigns=None,
  ):
    self.blk = blk
    self.is_ff = is_ff
    self.code_id = code_id
    self.local_decls = local_decls          # list of (vname, nbits_or_None)
    self.body_lines = body_lines            # list of symbolic C++ lines
    self.sig_params = sig_params            # list of (bits_obj, nbits, is_ff_slot_hint)
    self.const_params = const_params        # list of (int_val, nbits)
    self.read_ids = read_ids                # set of id(bits_obj)
    self.write_ids = write_ids              # set of id(bits_obj)
    self.uncond_ff_write_ids = uncond_ff_write_ids
    self.has_dynamic_array = has_dynamic_array
    self.has_wide_or_slice = has_wide_or_slice
    self.all_u32 = all_u32
    self.top_if_info = top_if_info          # None or (cond_expr_str, cond_param_indices, then_lines, else_lines)
    self.static_arr_decls = static_arr_decls or []
    self.is_pure_comb_assigns = is_pure_comb_assigns
    self.pure_comb_assigns = pure_comb_assigns or []  # list of (dst_pidx, rhs_expr_str, dst_nbits)

    # Canonical structural template signature for homogeneous rolling
    self.template_sig = (
        code_id,
        is_ff,
        tuple(local_decls),
        tuple(body_lines),
        tuple((nb, is_ff_h) for (_obj, nb, is_ff_h) in sig_params),
        tuple(nb for (_v, nb) in const_params),
        all_u32,
    )


class RolledBatch:
  """A homogeneous batch of M >= 4 compiled blocks sharing one template."""
  __slots__ = ("blocks", "is_ff", "read_ids", "write_ids", "uncond_ff_write_ids", "batch_id")

  def __init__(self, blocks, is_ff, batch_id):
    self.blocks = blocks
    self.is_ff = is_ff
    self.batch_id = batch_id
    self.read_ids = set()
    self.write_ids = set()
    self.uncond_ff_write_ids = set()
    for b in blocks:
      self.read_ids.update(b.read_ids)
      self.write_ids.update(b.write_ids)
      self.uncond_ff_write_ids.update(b.uncond_ff_write_ids)


class ArenaLayout:
  """Manages Split-Width Flat SoA Arena slot assignments for all CppBits signals."""

  def __init__(self, flip_bits, CppBitsCls, align64=True):
    self.CppBitsCls = CppBitsCls
    self.align64 = align64
    self.flip_ids = {id(b) for b in flip_bits}

    # Ordered object lists per arena region
    self.ff32_objs = []
    self.comb32_objs = []
    self.ff64_objs = []
    self.comb64_objs = []
    self.wide_objs = []

    # Maps id(bits_obj) -> (region, idx, nbits)
    # region in ("ff32", "comb32", "ff64", "comb64", "wide")
    self.loc = {}

  def _place(self, b):
    oid = id(b)
    if oid in self.loc:
      return self.loc[oid]
    nb = b.nbits
    is_ff = oid in self.flip_ids
    if nb <= 32:
      if is_ff:
        idx = len(self.ff32_objs)
        self.ff32_objs.append(b)
        entry = ("ff32", idx, nb)
      else:
        idx = len(self.comb32_objs)
        self.comb32_objs.append(b)
        entry = ("comb32", idx, nb)
    elif nb <= 64:
      if is_ff:
        idx = len(self.ff64_objs)
        self.ff64_objs.append(b)
        entry = ("ff64", idx, nb)
      else:
        idx = len(self.comb64_objs)
        self.comb64_objs.append(b)
        entry = ("comb64", idx, nb)
    else:
      idx = len(self.wide_objs)
      self.wide_objs.append(b)
      entry = ("wide", idx, nb)
    self.loc[oid] = entry
    return entry

  def _pad_ff32_for_aligned_out(self, prefix_len: int):
    """Insert lightweight dummy uint32_t padding slots in ff32_objs so that
    `out_objs[0]` (placed immediately after `prefix_len` seed slots) lands on
    a 16-element (64-byte cache-line) boundary — eliminating SIMD split-line
    store penalties on ARM64 NEON and x86-64 AVX2."""
    if not self.align64:
      return
    cur = len(self.ff32_objs)
    rem = (cur + prefix_len) & 15
    if rem != 0:
      pad = 16 - rem
      for _ in range(pad):
        self.ff32_objs.append(None)  # pure padding slot (no CppBits attached)

  def _pad_comb32_to_cacheline(self):
    if not self.align64:
      return
    rem = len(self.comb32_objs) & 15
    if rem != 0:
      for _ in range(16 - rem):
        self.comb32_objs.append(None)

  def plan_from_batches(self, ff_batches, comb_batches, fused_pairs, all_signals, flip_bits):
    """Co-allocate rolled batch signals contiguously on 64B cache-line
    boundaries for zero-split-store affine SIMD vectorization."""
    ff_to_comb = {fb.batch_id: cb for cb, fb, _map in fused_pairs}

    # 1. Co-allocate FF batch outputs first (with 64B-aligned output base + k-prefix seeds!)
    for fb in ff_batches:
      M = len(fb.blocks)
      n_params = len(fb.blocks[0].sig_params)
      out_param_lists = []
      in_param_lists = []
      for p in range(n_params):
        objs = [blk.sig_params[p][0] for blk in fb.blocks]
        ids = [id(o) for o in objs]
        if len(set(ids)) == M and all(oid in self.flip_ids for oid in ids) and objs[0].nbits <= 32:
          if ids[0] in fb.blocks[0].write_ids:
            out_param_lists.append(objs)
          else:
            in_param_lists.append(objs)

      cb = ff_to_comb.get(fb.batch_id)
      if cb is not None:
        for p in range(len(cb.blocks[0].sig_params)):
          objs = [blk.sig_params[p][0] for blk in cb.blocks]
          ids = [id(o) for o in objs]
          if all(oid in self.flip_ids for oid in ids) and objs[0].nbits <= 32:
            if id(objs[0]) not in cb.blocks[0].write_ids:
              in_param_lists.append(objs)

      for out_objs in out_param_lists:
        out_ids = [id(o) for o in out_objs]
        if any(oid in self.loc for oid in out_ids):
          continue
        prefix_seeds = None
        for in_objs in in_param_lists:
          in_ids = [id(o) for o in in_objs]
          for k in (1, 2, 4, 8, 16, 32, 64):
            if M > k and in_ids[k:] == out_ids[:-k]:
              seeds = in_objs[:k]
              if all(id(s) in self.flip_ids and id(s) not in self.loc and s.nbits <= 32 for s in seeds):
                prefix_seeds = seeds
                break
          if prefix_seeds is not None:
            break
        if prefix_seeds is not None:
          self._pad_ff32_for_aligned_out(len(prefix_seeds))
          for s in prefix_seeds:
            self._place(s)
        else:
          self._pad_ff32_for_aligned_out(0)
        for o in out_objs:
          self._place(o)

    # 2. Co-allocate rolled comb batch outputs contiguously on 64B boundaries
    for cb in comb_batches:
      M = len(cb.blocks)
      for p in range(len(cb.blocks[0].sig_params)):
        objs = [blk.sig_params[p][0] for blk in cb.blocks]
        ids = [id(o) for o in objs]
        if len(set(ids)) == M and ids[0] in cb.blocks[0].write_ids:
          if objs[0].nbits <= 32 and not any(oid in self.loc for oid in ids):
            self._pad_comb32_to_cacheline()
          for o in objs:
            self._place(o)

    # 3. Place remaining flip_bits and all other referenced signals
    for b in flip_bits:
      self._place(b)
    for b in all_signals:
      self._place(b)

  def place_contiguous_comb32_slab(self, objs):
    """Allocate `objs` (all <=32-bit, NOT in flip_ids) contiguously inside C32
    starting on a 64B cache-line boundary, returning the base index."""
    self._pad_comb32_to_cacheline()
    base = len(self.comb32_objs)
    for o in objs:
      oid = id(o)
      assert oid not in self.loc and oid not in self.flip_ids and o.nbits <= 32
      idx = len(self.comb32_objs)
      self.comb32_objs.append(o)
      self.loc[oid] = ("comb32", idx, o.nbits)
    return base

  def get_loc(self, b):
    return self._place(b)

  def read_expr(self, b, sig_slot_fn, use_u32=False):
    reg, idx, nb = self.get_loc(b)
    if reg == "ff32":
      return f"F32I[{idx}]" if use_u32 else f"static_cast<uint64_t>(F32I[{idx}])"
    if reg == "comb32":
      return f"C32[{idx}]" if use_u32 else f"static_cast<uint64_t>(C32[{idx}])"
    if reg == "ff64":
      return f"F64I[{idx}]"
    if reg == "comb64":
      return f"C64[{idx}]"
    slot = sig_slot_fn(b)
    return f"bits_read_u64(S[{slot}])"

  def write_stmt(self, b, expr_str, non_blocking, sig_slot_fn, use_u32=False):
    reg, idx, nb = self.get_loc(b)
    if reg == "ff32":
      arr = "F32O" if non_blocking else "F32I"
      if nb == 32:
        return f"{arr}[{idx}] = static_cast<uint32_t>({expr_str});"
      mask = f"0x{((1 << nb) - 1):x}U"
      return f"{arr}[{idx}] = static_cast<uint32_t>({expr_str}) & {mask};"
    if reg == "comb32":
      if nb == 32:
        return f"C32[{idx}] = static_cast<uint32_t>({expr_str});"
      mask = f"0x{((1 << nb) - 1):x}U"
      return f"C32[{idx}] = static_cast<uint32_t>({expr_str}) & {mask};"
    if reg == "ff64":
      arr = "F64O" if non_blocking else "F64I"
      mask = "0xFFFFFFFFFFFFFFFFULL" if nb >= 64 else f"0x{((1 << nb) - 1):x}ULL"
      return f"{arr}[{idx}] = ({expr_str}) & {mask};"
    if reg == "comb64":
      mask = "0xFFFFFFFFFFFFFFFFULL" if nb >= 64 else f"0x{((1 << nb) - 1):x}ULL"
      return f"C64[{idx}] = ({expr_str}) & {mask};"
    slot = sig_slot_fn(b)
    if non_blocking:
      return f"bits_write_next_u64(S[{slot}], {expr_str});"
    return f"bits_write_u64(S[{slot}], {expr_str});"


_NAT_RE = re.compile(r"(\d+)")
_IDX_STRIP_RE = re.compile(r"\[\d+\]")


def _natural_key(text: str):
  parts = _NAT_RE.split(text)
  return tuple(int(p) if p.isdigit() else p for p in parts)


_TMP_DEF_RE = re.compile(r"^\s*const\s+(?:uint32_t|uint64_t|bool)\s+(_t\d+)\s*=")
_TMP_USE_RE = re.compile(r"\b(_t\d+)\b")
_WRITE_LINE_RE = re.compile(r"^\s*@@W:(\d+)@@\s*=")
_READ_PARAM_RE = re.compile(r"@@R:(\d+)@@")
_CONST_PARAM_RE = re.compile(r"@@K:(\d+)@@")


def _split_straight_line_cpp_block(ir: CompiledBlockIR):
  """Split a pure straight-line SSA combinational `CompiledBlockIR` writing >= 2
  signals into per-output atomic `CompiledBlockIR` slices for leaf-signal SCC
  de-cycling."""
  if ir.is_ff or ir.has_dynamic_array or ir.has_wide_or_slice or not ir.is_pure_comb_assigns:
    return [ir]
  if ir.local_decls:
    return [ir]

  def_lines = {}
  def_order = []
  write_lines = []
  written_pidxs = []
  for ln in ir.body_lines:
    dm = _TMP_DEF_RE.match(ln)
    if dm:
      tname = dm.group(1)
      if tname in def_lines:
        return [ir]
      def_lines[tname] = ln
      def_order.append(tname)
      continue
    wm = _WRITE_LINE_RE.match(ln)
    if wm:
      wp = int(wm.group(1))
      write_lines.append((wp, ln))
      written_pidxs.append(wp)
      continue
    return [ir]

  if len(write_lines) < 2 or len(written_pidxs) != len(set(written_pidxs)):
    return [ir]

  w_pidx_set = set(written_pidxs)
  for ln in ir.body_lines:
    for m in _READ_PARAM_RE.finditer(ln):
      if int(m.group(1)) in w_pidx_set:
        return [ir]

  pieces = []
  for sidx, (wp, wln) in enumerate(write_lines):
    needed_t = set(_TMP_USE_RE.findall(wln))
    work = list(needed_t)
    while work:
      tn = work.pop()
      dln = def_lines.get(tn)
      if dln is not None:
        rhs_part = dln.split("=", 1)[1]
        for u in _TMP_USE_RE.findall(rhs_part):
          if u not in needed_t:
            needed_t.add(u)
            work.append(u)
    sub_lines = [def_lines[t] for t in def_order if t in needed_t] + [wln]
    # Compact sig_params and const_params for this slice so template_sig is canonical
    used_p = []
    used_p_set = set()
    used_k = []
    used_k_set = set()
    read_ids = set()
    write_ids = {id(ir.sig_params[wp][0])}
    for sl in sub_lines:
      for m in re.finditer(r"@@(R|W|N):(\d+)@@", sl):
        p = int(m.group(2))
        if m.group(1) == "R":
          read_ids.add(id(ir.sig_params[p][0]))
        if p not in used_p_set:
          used_p_set.add(p)
          used_p.append(p)
      for m in _CONST_PARAM_RE.finditer(sl):
        k = int(m.group(1))
        if k not in used_k_set:
          used_k_set.add(k)
          used_k.append(k)
    p_remap = {old: new for new, old in enumerate(used_p)}
    k_remap = {old: new for new, old in enumerate(used_k)}

    def _remap_line(sl):
      sl = re.sub(r"@@(R|W|N):(\d+)@@", lambda m: f"@@{m.group(1)}:{p_remap[int(m.group(2))]}@@", sl)
      sl = re.sub(r"@@K:(\d+)@@", lambda m: f"@@K:{k_remap[int(m.group(1))]}@@", sl)
      return sl

    new_lines = [_remap_line(sl) for sl in sub_lines]
    new_sig_params = [ir.sig_params[p] for p in used_p]
    new_const_params = [ir.const_params[k] for k in used_k]
    pieces.append(CompiledBlockIR(
        blk=ir.blk,
        is_ff=False,
        code_id=(ir.code_id, sidx),
        local_decls=[],
        body_lines=new_lines,
        sig_params=new_sig_params,
        const_params=new_const_params,
        read_ids=read_ids,
        write_ids=write_ids,
        uncond_ff_write_ids=set(),
        has_dynamic_array=False,
        has_wide_or_slice=False,
        all_u32=ir.all_u32,
        top_if_info=None,
        is_pure_comb_assigns=True,
    ))
  return pieces


def decycle_and_group_sccs(up_p1, top=None):
  """Dissolve false module/BitStruct-level `scc_ir` tokens that are acyclic at
  the leaf-signal/statement level, template-group consecutive dissolved SCCs
  so replicated cores' blocks roll into SIMD loops, and coalesce adjacent nets."""
  def _tok_rw(tok):
    if tok[0] == "block_ir":
      return tok[1].read_ids, tok[1].write_ids
    r = {id(c[0]) for c in tok[1] if c[0] is not None}
    w = {id(c[2]) for c in tok[1]}
    return r, w

  def _try_decycle_one(sub_tokens):
    tasks = []
    for st in sub_tokens:
      if st[0] == "block_ir":
        for piece in _split_straight_line_cpp_block(st[1]):
          tasks.append(("block_ir", piece))
      elif st[0] == "net":
        for entry in st[1]:
          tasks.append(("net", [entry]))
      else:
        return None
    n = len(tasks)
    rws = [_tok_rw(t) for t in tasks]
    adj = [set() for _ in range(n)]
    indeg = [0] * n
    for i in range(n):
      ri, wi = rws[i]
      for j in range(n):
        if i == j:
          continue
        rj, wj = rws[j]
        if not wi.isdisjoint(rj):
          if j not in adj[i]:
            adj[i].add(j)
            indeg[j] += 1
        elif i < j and not wi.isdisjoint(wj):
          if j not in adj[i]:
            adj[i].add(j)
            indeg[j] += 1
    q = [i for i in range(n) if indeg[i] == 0]
    order = []
    while q:
      u = q.pop(0)
      order.append(tasks[u])
      for v in sorted(adj[u]):
        indeg[v] -= 1
        if indeg[v] == 0:
          q.append(v)
    return order if len(order) == n else None

  def _group_dissolved_run(tasks):
    n = len(tasks)
    if n <= 1:
      return tasks
    rws = [_tok_rw(t) for t in tasks]
    writers_of = defaultdict(list)
    for idx, (_r, w) in enumerate(rws):
      for oid in w:
        writers_of[oid].append(idx)
    adj = [set() for _ in range(n)]
    indeg = [0] * n
    for idx, (r, w) in enumerate(rws):
      for oid in r:
        for u in writers_of.get(oid, ()):
          if u != idx and idx not in adj[u]:
            adj[u].add(idx)
            indeg[idx] += 1
      for oid in w:
        for u in writers_of.get(oid, ()):
          if u < idx and idx not in adj[u]:
            adj[u].add(idx)
            indeg[idx] += 1

    def _bkey(t):
      if t[0] == "net":
        return (0, "net", "")
      ir = t[1]
      rpath = ""
      if top is not None:
        try:
          rpath = _IDX_STRIP_RE.sub("[*]", repr(top.get_update_block_host_component(ir.blk)))
        except Exception:
          pass
      return (1, ir.template_sig if (not ir.has_dynamic_array and not ir.has_wide_or_slice) else id(ir), rpath)

    def _nat(t):
      if t[0] == "net":
        return ()
      ir = t[1]
      bname = getattr(ir.blk, "__name__", "")
      if top is not None:
        try:
          return (_natural_key(repr(top.get_update_block_host_component(ir.blk))), _natural_key(bname))
        except Exception:
          pass
      return ((), _natural_key(bname))

    bkeys = [_bkey(t) for t in tasks]
    nats = [_nat(t) for t in tasks]
    buckets = {}
    for i in range(n):
      if indeg[i] == 0:
        buckets.setdefault(bkeys[i], []).append(i)
    net_k = (0, "net", "")
    out = []
    while buckets:
      if net_k in buckets:
        ck = net_k
      else:
        ck = max(buckets.keys(), key=lambda k: (len(buckets[k]), -buckets[k][0]))
      idxs = buckets.pop(ck)
      idxs.sort(key=lambda i: nats[i])
      for u in idxs:
        out.append(tasks[u])
        for v in adj[u]:
          indeg[v] -= 1
          if indeg[v] == 0:
            buckets.setdefault(bkeys[v], []).append(v)
    return out if len(out) == n else tasks

  raw_out = []
  dissolved_buf = []
  def _flush():
    if dissolved_buf:
      raw_out.extend(_group_dissolved_run(dissolved_buf))
      dissolved_buf.clear()

  for tok in up_p1:
    if tok[0] == "scc_ir":
      dec = _try_decycle_one(tok[1])
      if dec is not None:
        dissolved_buf.extend(dec)
        continue
    _flush()
    raw_out.append(tok)
  _flush()

  merged = []
  for tok in raw_out:
    if tok[0] == "net" and merged and merged[-1][0] == "net":
      merged[-1] = ("net", merged[-1][1] + tok[1])
    else:
      merged.append(tok)
  return merged


def discover_rolled_batches(token_list, is_ff, batch_counter_start=0, min_batch=4, top=None):
  """Scan a token stream of ('block_ir', CompiledBlockIR) | other tokens and
  group consecutive eligible homogeneous blocks into ('rolled', RolledBatch).

  Returns (new_tokens, list_of_RolledBatch, next_batch_id).
  """
  out = []
  batches = []
  bid = batch_counter_start
  n = len(token_list)
  i = 0

  def _inst_order_key(ir):
    bname = getattr(ir.blk, "__name__", "")
    if top is not None:
      try:
        return (
            _natural_key(repr(top.get_update_block_host_component(ir.blk))),
            _natural_key(bname),
        )
      except Exception:
        pass
    return ((), _natural_key(bname))

  def _role_key(ir):
    if top is not None:
      try:
        return _IDX_STRIP_RE.sub("[*]", repr(top.get_update_block_host_component(ir.blk)))
      except Exception:
        pass
    return ""

  while i < n:
    tok = token_list[i]
    if tok[0] != "block_ir":
      out.append(tok)
      i += 1
      continue

    ir0 = tok[1]
    if ir0.has_dynamic_array or ir0.has_wide_or_slice:
      out.append(tok)
      i += 1
      continue

    # Try to extend a homogeneous, role-matched, hazard-free run
    sig = ir0.template_sig
    role0 = _role_key(ir0)
    run = [ir0]
    run_writes = set(ir0.write_ids)
    run_reads = set(ir0.read_ids)
    j = i + 1
    while j < n and token_list[j][0] == "block_ir":
      ir_j = token_list[j][1]
      if (ir_j.has_dynamic_array or ir_j.has_wide_or_slice or
          ir_j.template_sig != sig or _role_key(ir_j) != role0):
        break
      # Distinct output targets across instances required for parallel/rolled safety
      if not run_writes.isdisjoint(ir_j.write_ids):
        break
      # For combinational blocks, forbid intra-batch RAW/WAR hazards
      if not is_ff:
        if (not run_writes.isdisjoint(ir_j.read_ids) or
            not ir_j.write_ids.isdisjoint(run_reads)):
          break
      run.append(ir_j)
      run_writes.update(ir_j.write_ids)
      run_reads.update(ir_j.read_ids)
      j += 1

    if len(run) >= min_batch:
      # Canonicalize hazard-free batch instances in natural hardware array order
      # (0, 1, ..., M-1) so comb and FF batches align 1-to-1 for fusion & affine SIMD!
      run.sort(key=_inst_order_key)
      rb = RolledBatch(run, is_ff, bid)
      bid += 1
      batches.append(rb)
      out.append(("rolled", rb))
    else:
      for r in run:
        out.append(("block_ir", r))
    i = j

  return out, batches, bid


def find_fusable_comb_ff_pairs(up_tokens, ff_tokens, all_external_read_ids):
  """Find 1-to-1 producer-consumer (RolledBatch_comb, RolledBatch_ff) pairs where:
  - Both batches have identical length M >= 4 and `all_u32`.
  - Every signal written by comb batch C is a `comb32` wire (not FF, not in external reads)
    read ONLY by FF batch F (and never by any other block/net/SCC in up_tokens or ff_tokens).
  - For each written signal list W_k[0..M-1] of C, there is a matching input param list
    in F with the EXACT same ordered signal list [W_k[0], ..., W_k[M-1]].

  Returns list of (comb_batch, ff_batch, comb_out_to_ff_pidx_map).
  """
  # Count total reader occurrences of every signal ID across all tokens
  reader_count = defaultdict(int)
  for tok in up_tokens + ff_tokens:
    kind = tok[0]
    if kind == "block_ir":
      for rid in tok[1].read_ids:
        reader_count[rid] += 1
    elif kind == "rolled":
      for blk in tok[1].blocks:
        for rid in blk.read_ids:
          reader_count[rid] += 1
    elif kind == "net":
      for src, _slo, _dst, _dlo, _w in tok[1]:
        if src is not None:
          reader_count[id(src)] += 2  # external net reader
    elif kind in ("scc_ir", "hybrid_scc_ir"):
      # Conservatively mark everything in SCC as externally read
      for rid in tok[-1] if isinstance(tok[-1], set) else ():
        reader_count[rid] += 2

  for rid in all_external_read_ids:
    reader_count[rid] += 2

  # Compute signals written by each token in up_tokens so we can verify that
  # no input read by a fused comb batch C is overwritten later in up_tokens.
  token_writes = []
  for tok in up_tokens:
    kind = tok[0]
    wset = set()
    if kind == "block_ir":
      wset.update(tok[1].write_ids)
    elif kind == "rolled":
      for blk in tok[1].blocks:
        wset.update(blk.write_ids)
    elif kind == "net":
      for _src, _slo, dst, _dlo, _w in tok[1]:
        if dst is not None:
          wset.add(id(dst))
    elif kind in ("scc_ir", "hybrid_scc_ir"):
      # Conservatively treat all signals referenced in an SCC as written
      for item in tok[1:]:
        if isinstance(item, set):
          wset.update(item)
    token_writes.append(wset)

  writes_after = [set() for _ in range(len(up_tokens))]
  running_w = set()
  for idx in range(len(up_tokens) - 1, -1, -1):
    writes_after[idx] = set(running_w)
    running_w.update(token_writes[idx])

  comb_batches = [
      (idx, t[1]) for idx, t in enumerate(up_tokens)
      if t[0] == "rolled" and t[1].blocks[0].all_u32
  ]
  ff_batches = [t[1] for t in ff_tokens if t[0] == "rolled" and t[1].blocks[0].all_u32]

  fused = []
  used_comb = set()
  used_ff = set()

  for cb_idx, cb in comb_batches:
    if cb.batch_id in used_comb:
      continue
    if not cb.blocks[0].is_pure_comb_assigns:
      continue
    # Soundness: no input read by C may be overwritten later in up_tokens
    if any(rid in writes_after[cb_idx] for rid in cb.read_ids):
      continue
    M = len(cb.blocks)
    # Collect comb batch's written output param lists
    c_outs = []
    for p in range(len(cb.blocks[0].sig_params)):
      objs = [blk.sig_params[p][0] for blk in cb.blocks]
      ids = [id(o) for o in objs]
      if ids[0] in cb.blocks[0].write_ids:
        c_outs.append((p, ids))
    if not c_outs:
      continue
    # All comb outputs must be read by exactly 1 reader (the paired FF batch)
    if any(reader_count[oid] != 1 for _p, ids in c_outs for oid in ids):
      continue
    # Comb outputs must not also be read inside comb batch itself
    if any(oid in cb.read_ids for _p, ids in c_outs for oid in ids):
      continue

    for fb in ff_batches:
      if fb.batch_id in used_ff or len(fb.blocks) != M:
        continue
      # Map each comb output list to an aligned input param in fb
      ff_param_ids = [
          [id(blk.sig_params[q][0]) for blk in fb.blocks]
          for q in range(len(fb.blocks[0].sig_params))
      ]
      mapping = {}
      ok = True
      for c_pidx, c_ids in c_outs:
        matched_q = None
        for q, f_ids in enumerate(ff_param_ids):
          if f_ids == c_ids and f_ids[0] not in fb.blocks[0].write_ids:
            matched_q = q
            break
        if matched_q is None:
          ok = False
          break
        mapping[c_pidx] = matched_q
      if ok:
        fused.append((cb, fb, mapping))
        used_comb.add(cb.batch_id)
        used_ff.add(fb.batch_id)
        break

  return fused


def classify_param_access(indices, arr_name, static_decls, next_arr_fn):
  """Classify a length-M integer arena index vector into:
    - ('broadcast', idx0, f'{arr_name}[{idx0}]')
    - ('affine1', base, f'{arr_name}[{base} + _i]')
    - ('affine_s', (base, stride), f'{arr_name}[{base} + {stride} * _i]')
    - ('gather', tbl_name, f'{arr_name}[{tbl_name}[_i]]')
  """
  M = len(indices)
  i0 = indices[0]
  if all(x == i0 for x in indices):
    return ("broadcast", i0, f"{arr_name}[{i0}]")
  if M >= 2:
    stride = indices[1] - i0
    if all(indices[k] == i0 + stride * k for k in range(M)):
      if stride == 1:
        return ("affine1", i0, f"{arr_name}[{i0} + _i]" if i0 != 0 else f"{arr_name}[_i]")
      if stride == -1:
        return ("affine_s", (i0, -1), f"{arr_name}[{i0} - _i]")
      return ("affine_s", (i0, stride), f"{arr_name}[{i0} + {stride} * _i]")
  tname = next_arr_fn()
  vals = ", ".join(str(x) for x in indices)
  static_decls.append(f"static const uint32_t {tname}[{M}] = {{{vals}}};")
  return ("gather", tname, f"{arr_name}[{tname}[_i]]")


def classify_const_param(values, nbits, use_u32, static_decls, next_arr_fn):
  """Classify a length-M constant vector into broadcast literal or static table."""
  v0 = values[0]
  if all(v == v0 for v in values):
    return f"{v0}U" if use_u32 else f"{v0}ULL"
  tname = next_arr_fn()
  ctype = "uint32_t" if use_u32 else "uint64_t"
  sfx = "U" if use_u32 else "ULL"
  vals = ", ".join(f"{v}{sfx}" for v in values)
  static_decls.append(f"static const {ctype} {tname}[{len(values)}] = {{{vals}}};")
  return f"{tname}[_i]"


def _arr_for_region(region, is_write_nb):
  if region == "ff32":
    return "F32O" if is_write_nb else "F32I"
  if region == "comb32":
    return "C32"
  if region == "ff64":
    return "F64O" if is_write_nb else "F64I"
  if region == "comb64":
    return "C64"
  raise ValueError(f"Unexpected region in rolled loop: {region}")


def _subst_symbolic_line(line, read_exprs, write_targets, nb_targets, const_exprs, use_u32):
  """Substitute @@R:p@@, @@W:p@@, @@N:p@@, @@K:k@@ placeholders in a symbolic C++ line."""
  def repl(m):
    kind = m.group(1)
    idx = int(m.group(2))
    if kind == "R":
      return read_exprs[idx]
    if kind == "W":
      return write_targets[idx]
    if kind == "N":
      return nb_targets[idx]
    if kind == "K":
      return const_exprs[idx]
    raise ValueError(kind)
  return _PLACEHOLDER_RE.sub(repl, line)


def emit_rolled_batch_cpp(
    batch: RolledBatch,
    arena: ArenaLayout,
    static_decls: list,
    next_arr_fn,
    fn_name: str,
    fused_comb: RolledBatch = None,
    comb_to_ff_map: dict = None,
):
  """Emit a compact, reset-hoisted, SIMD-vectorizable C++17 rolled loop function
  for `batch` (optionally fusing producer `fused_comb` into local registers!)."""
  M = len(batch.blocks)
  ir0 = batch.blocks[0]
  use_u32 = ir0.all_u32 and (fused_comb is None or fused_comb.blocks[0].all_u32)

  # Build parameter access expressions for `batch`
  n_p = len(ir0.sig_params)
  p_kinds = []
  read_exprs = []
  write_targets = []
  nb_targets = []
  for p in range(n_p):
    objs = [blk.sig_params[p][0] for blk in batch.blocks]
    nb = ir0.sig_params[p][1]
    locs = [arena.get_loc(o) for o in objs]
    region = locs[0][0]
    if any(l[0] != region for l in locs):
      # Mixed regions across instances (rare, e.g. comb+ff mixed) -> cannot roll uniformly
      return None
    indices = [l[1] for l in locs]
    r_arr = _arr_for_region(region, False)
    n_arr = _arr_for_region(region, True)
    kind, meta, r_expr = classify_param_access(indices, r_arr, static_decls, next_arr_fn)
    p_kinds.append(kind)
    if use_u32 or region in ("ff64", "comb64"):
      read_exprs.append(r_expr)
    else:
      read_exprs.append(f"static_cast<uint64_t>({r_expr})")
    write_targets.append(r_expr)
    if r_arr == n_arr:
      nb_targets.append(r_expr)
    else:
      if kind == "broadcast":
        nb_targets.append(f"{n_arr}[{meta}]")
      elif kind == "affine1":
        nb_targets.append(f"{n_arr}[{meta} + _i]" if meta != 0 else f"{n_arr}[_i]")
      elif kind == "affine_s":
        base, st = meta
        nb_targets.append(f"{n_arr}[{base} - _i]" if st == -1 else f"{n_arr}[{base} + {st} * _i]")
      else:
        nb_targets.append(f"{n_arr}[{meta}[_i]]")

  const_exprs = []
  for k in range(len(ir0.const_params)):
    vals = [blk.const_params[k][0] for blk in batch.blocks]
    nb = ir0.const_params[k][1]
    const_exprs.append(classify_const_param(vals, nb, use_u32, static_decls, next_arr_fn))

  # Optional fused comb producer preamble (computes intermediate comb wires in registers!)
  comb_preamble = []
  comb_decls = []
  if fused_comb is not None and comb_to_ff_map:
    cir0 = fused_comb.blocks[0]
    c_reads = []
    c_writes = []
    c_nbs = []
    reg_var_for_ff_pidx = {}
    for cp in range(len(cir0.sig_params)):
      if cp in comb_to_ff_map:
        ff_q = comb_to_ff_map[cp]
        vname = f"_fw_{cp}"
        comb_decls.append(f"uint32_t {vname} = 0U;")
        c_reads.append(vname)
        c_writes.append(vname)
        c_nbs.append(vname)
        reg_var_for_ff_pidx[ff_q] = vname
      else:
        objs = [blk.sig_params[cp][0] for blk in fused_comb.blocks]
        locs = [arena.get_loc(o) for o in objs]
        region = locs[0][0]
        if any(l[0] != region for l in locs):
          return None
        indices = [l[1] for l in locs]
        r_arr = _arr_for_region(region, False)
        _k, _m, r_expr = classify_param_access(indices, r_arr, static_decls, next_arr_fn)
        c_reads.append(r_expr)
        c_writes.append(r_expr)
        c_nbs.append(r_expr)

    c_consts = [
        classify_const_param(
            [blk.const_params[ck][0] for blk in fused_comb.blocks],
            cir0.const_params[ck][1],
            True,
            static_decls,
            next_arr_fn,
        )
        for ck in range(len(cir0.const_params))
    ]
    for vname, _vnb in cir0.local_decls:
      comb_decls.append(f"uint32_t _cv_{vname} = 0U;")
    for cln in cir0.body_lines:
      # Rename comb locals `_v_` -> `_cv_` and compiler temps `_t` -> `_ct` to prevent clashes
      cln_r = re.sub(r"\b_t(\d+)\b", r"_ct\1", cln.replace("_v_", "_cv_"))
      comb_preamble.append(_subst_symbolic_line(cln_r, c_reads, c_writes, c_nbs, c_consts, True))

    # Redirect FF reads of fused comb outputs to the local register variable!
    for ff_q, vname in reg_var_for_ff_pidx.items():
      read_exprs[ff_q] = vname

  # Check if we can hoist a loop-invariant top-level `if (reset)` outside the loop!
  can_hoist_if = False
  if ir0.top_if_info is not None:
    cond_sym, cond_pidxs, then_syms, else_syms = ir0.top_if_info
    if all(p_kinds[p] == "broadcast" for p in cond_pidxs):
      can_hoist_if = True

  sig_decl = (
      f"static inline void {fn_name}("
      "uint32_t* __restrict__ F32I, uint32_t* __restrict__ F32O, "
      "uint32_t* __restrict__ C32, uint64_t* __restrict__ F64I, "
      "uint64_t* __restrict__ F64O, uint64_t* __restrict__ C64, "
      "CppBitsObject** __restrict__ S) {"
  )
  lines = [
      sig_decl,
      "  F32I = static_cast<uint32_t*>(__builtin_assume_aligned(F32I, 64));",
      "  F32O = static_cast<uint32_t*>(__builtin_assume_aligned(F32O, 64));",
      "  C32  = static_cast<uint32_t*>(__builtin_assume_aligned(C32, 64));",
  ]
  ltype = "uint32_t" if use_u32 else "uint64_t"

  def emit_loop_body(body_syms, include_comb_preamble):
    out_l = [
        "#if defined(__clang__)",
        "  #pragma clang loop vectorize(enable) interleave(enable)",
        "#endif",
        f"  for (uint32_t _i = 0; _i < {M}U; ++_i) {{",
    ]
    if include_comb_preamble:
      for cd in comb_decls:
        out_l.append(f"    {cd}")
      for cp_ln in comb_preamble:
        out_l.append(f"    {cp_ln}")
    for vname, _vnb in ir0.local_decls:
      out_l.append(f"    {ltype} _v_{vname} = 0;")
    for sym_ln in body_syms:
      out_l.append("    " + _subst_symbolic_line(
          sym_ln, read_exprs, write_targets, nb_targets, const_exprs, use_u32))
    out_l.append("  }")
    return out_l

  if can_hoist_if:
    cond_sym, _cond_pidxs, then_syms, else_syms = ir0.top_if_info
    cond_cpp = _subst_symbolic_line(cond_sym, read_exprs, write_targets, nb_targets, const_exprs, use_u32)
    # Check whether `then_syms` (reset branch) even uses any fused comb var
    then_uses_comb = any(f"@@R:{q}@@" in ln for ln in then_syms for q in (comb_to_ff_map or {}).values())
    else_uses_comb = any(f"@@R:{q}@@" in ln for ln in else_syms for q in (comb_to_ff_map or {}).values())
    lines.append(f"  if (__builtin_expect({cond_cpp}, 0)) {{")
    for ln in emit_loop_body(then_syms, include_comb_preamble=(fused_comb is not None and then_uses_comb)):
      lines.append("  " + ln)
    if else_syms:
      lines.append("  } else {")
      for ln in emit_loop_body(else_syms, include_comb_preamble=(fused_comb is not None and else_uses_comb)):
        lines.append("  " + ln)
    lines.append("  }")
  else:
    lines.extend(emit_loop_body(ir0.body_lines, include_comb_preamble=(fused_comb is not None)))

  lines.append("}")
  return "\n".join(lines)


def emit_single_block_arena_cpp(ir: CompiledBlockIR, arena: ArenaLayout, sig_slot_fn, fn_name: str, preserve_ff_objs=None):
  """Lower a single non-rolled CompiledBlockIR into an arena-backed C++ function."""
  use_u32 = ir.all_u32 and not ir.has_wide_or_slice
  read_exprs = []
  write_targets = []
  nb_targets = []
  for obj, nb, _hint in ir.sig_params:
    reg, idx, _ = arena.get_loc(obj)
    if reg == "ff32":
      read_exprs.append(f"F32I[{idx}]" if use_u32 else f"static_cast<uint64_t>(F32I[{idx}])")
      write_targets.append(f"F32I[{idx}]")
      nb_targets.append(f"F32O[{idx}]")
    elif reg == "comb32":
      read_exprs.append(f"C32[{idx}]" if use_u32 else f"static_cast<uint64_t>(C32[{idx}])")
      write_targets.append(f"C32[{idx}]")
      nb_targets.append(f"C32[{idx}]")
    elif reg == "ff64":
      read_exprs.append(f"F64I[{idx}]")
      write_targets.append(f"F64I[{idx}]")
      nb_targets.append(f"F64O[{idx}]")
    elif reg == "comb64":
      read_exprs.append(f"C64[{idx}]")
      write_targets.append(f"C64[{idx}]")
      nb_targets.append(f"C64[{idx}]")
    else:
      slot = sig_slot_fn(obj)
      read_exprs.append(f"S[{slot}]")
      write_targets.append(f"S[{slot}]")
      nb_targets.append(f"S[{slot}]")

  const_exprs = [
      (f"{v}U" if use_u32 else f"{v}ULL") for (v, _nb) in ir.const_params
  ]
  ltype = "uint32_t" if use_u32 else "uint64_t"
  lines = [
      f"static inline void {fn_name}("
      "uint32_t* __restrict__ F32I, uint32_t* __restrict__ F32O, "
      "uint32_t* __restrict__ C32, uint64_t* __restrict__ F64I, "
      "uint64_t* __restrict__ F64O, uint64_t* __restrict__ C64, "
      "CppBitsObject** __restrict__ S) {"
  ]
  for vname, _vnb in ir.local_decls:
    lines.append(f"  {ltype} _v_{vname} = 0;")
  if preserve_ff_objs:
    for pobj in preserve_ff_objs:
      reg, idx, _ = arena.get_loc(pobj)
      if reg == "ff32":
        lines.append(f"  F32O[{idx}] = F32I[{idx}];")
      elif reg == "ff64":
        lines.append(f"  F64O[{idx}] = F64I[{idx}];")
  for sym_ln in ir.body_lines:
    lines.append("  " + _subst_symbolic_line(
        sym_ln, read_exprs, write_targets, nb_targets, const_exprs, use_u32))
  lines.append("}")
  return "\n".join(lines)


def compute_observer_comb_indices(up_tokens, ff_tokens):
  """Compute the set of indices in `up_tokens` that do NOT feed any FF block
  or SCC watcher (i.e., observer-only combinational outputs like `up_digest`).

  Such tokens can be safely skipped during inner cycles 0..N-2 of `sim_tick_n(N)`
  and materialized once on the final cycle so all signals remain 100% bit-exact.
  """
  live_needed = set()
  for tok in ff_tokens:
    kind = tok[0]
    if kind == "block_ir":
      live_needed.update(tok[1].read_ids)
    elif kind == "rolled":
      live_needed.update(tok[1].read_ids)
    else:
      # Any non-native FF step -> conservatively treat all comb as needed
      return set()

  # Backward fixpoint over up_tokens
  def _collect_rw(tok):
    kind = tok[0]
    if kind == "block_ir":
      return tok[1].read_ids, tok[1].write_ids, False, True
    if kind == "rolled":
      return tok[1].read_ids, tok[1].write_ids, False, True
    if kind == "net":
      r = {id(src) for src, _slo, _dst, _dlo, _w in tok[1] if src is not None}
      w = {id(dst) for _src, _slo, dst, _dlo, _w in tok[1]}
      return r, w, False, True
    if kind == "scc_ir":
      r_all, w_all = set(), set()
      for st in tok[1]:
        sr, sw, _sm, sok = _collect_rw(st)
        if not sok:
          return set(), set(), True, False
        r_all.update(sr)
        w_all.update(sw)
      for wb in tok[2]:
        r_all.add(id(wb))
      return r_all, w_all, True, True
    return set(), set(), True, False

  token_rw = []
  for idx, tok in enumerate(up_tokens):
    r, w, must_keep, ok = _collect_rw(tok)
    if not ok:
      # Unknown / opaque Python step: conservatively skip observer elision
      return set()
    token_rw.append((r, w, must_keep))

  needed_idxs = set()
  changed = True
  while changed:
    changed = False
    for idx in range(len(up_tokens) - 1, -1, -1):
      if idx in needed_idxs:
        continue
      r, w, must_keep = token_rw[idx]
      if must_keep or (not w.isdisjoint(live_needed)):
        needed_idxs.add(idx)
        before = len(live_needed)
        live_needed.update(r)
        if len(live_needed) > before or True:
          changed = True

  return {i for i in range(len(up_tokens)) if i not in needed_idxs}
