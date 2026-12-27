# Grouped Half-Open Interval Join `[start, end)` Optimization (`db-interval-join-opt-22658`)

## Problem Statement

You are optimizing the **Grouped Half-Open Interval Join** operator inside an analytical database kernel (`engine.py`).

Given two relations `left` (size $N$) and `right` (size $M$) containing rows with a partition/grouping key `group_key` and a half-open integer interval `[start, end)`, the operator joins rows belonging to the same non-NULL group whose half-open intervals strictly overlap by at least `min_overlap` units, supporting `INNER`, `LEFT`, `SEMI`, and `ANTI` join semantics with deterministic canonical output ordering and optional `limit` truncation.

The baseline implementation in `starter/engine.py` is **100% functionally correct**, and passes all 8 baseline tests in `starter/test_base.py`, **but executes a quadratic $O(N \times M)$ nested-loop join**. On realistic multi-group, skewed hot-group, long umbrella-interval, `min_overlap`-selective, and dense `SEMI`/`ANTI` workloads (3,500–6,000+ rows per side), the baseline probes tens of millions of pairs and misses the latency and scaling targets by 1–2 orders of magnitude.

Your goal is to replace the quadratic execution engine in `engine.py` with an **asymptotically optimal, bit-exact, pure Python 3.9+ stdlib** implementation that preserves **100% of the functional, ordering, validation, generator, and CLI contracts** while achieving dramatic, skew-resilient speedups across all join modes.

---

## Exact Input Contract

`engine.py` must expose:
1. `run(workload: dict) -> dict` (must **never** mutate `workload` or any nested dicts/lists inside it).
2. `generate_tables(spec: dict) -> tuple[list[dict], list[dict]]` (deterministic synthetic generator matching the specification below).
3. CLI entrypoint: `python3 engine.py <workload.json>` printing JSON to stdout identical to `run(json.loads(...))` without modifying `<workload.json>`.

### Workload Dictionary Schema

```json
{
  "join_type": "INNER",
  "min_overlap": 1,
  "limit": null,
  "left": [
    {"id": "L1", "group_key": "acct-1", "start": 10, "end": 25, "payload": {"plan": "pro"}}
  ],
  "right": [
    {"id": "R1", "group_key": "acct-1", "start": 5, "end": 15, "payload": "win-a"}
  ]
}
```

- `join_type` (`str`, optional, default `"INNER"`): Must be one of `"INNER"`, `"LEFT"`, `"SEMI"`, `"ANTI"`. Raise `ValueError` otherwise.
- `min_overlap` (`int`, optional, default `1`): Strict integer (`isinstance(v, int) and not isinstance(v, bool)`) with `min_overlap >= 1`. Raise `ValueError` otherwise.
- `limit` (`int | None`, optional, default `None`): If not `None`, strict integer `>= 0`. Raise `ValueError` otherwise.
- Table sources (mutually exclusive):
  - Explicit `"left"` and `"right"` lists of row dicts, **or**
  - `"generator"` dict invoking `generate_tables(workload["generator"])`.
  - Missing both or providing only one of `"left"`/`"right"` raises `ValueError`.

### Row Schema
Each row in `left` and `right` is a dict:
- `"id"` (`str`, required): Unique primary key within its table (`left` and `right` may reuse the same string IDs across sides).
- `"group_key"` (`str | None`, required): Partition/grouping key. `None` represents SQL `NULL`; empty string `""` is a valid **non-NULL** string group key distinct from `None`.
- `"start"` (`int`, required): Strict integer (not `bool`), may be negative or 64-bit nanosecond epoch (`~10^18`); use exact integer arithmetic (no float conversion).
- `"end"` (`int`, required): Strict integer (not `bool`). Note: `start >= end` is **not** a schema error — it represents a valid empty/degenerate interval that can never overlap any interval.
- `"payload"` (optional, default `None`): Arbitrary JSON-serializable value (primitive, `None`, list, or dict). Must be preserved without aliasing mutable structures back to input rows.

### Deterministic Synthetic Generator (`generate_tables`)
When `"generator"` is provided instead of `"left"`/`"right"`, `starter/engine.py` defines the exact SplitMix64 generator (`seed`, `left_count`, `right_count`, `groups`, `hot_group_ratio`, `domain_size`, `base_offset`, `min_len`, `max_len`, `umbrella_ratio`, `umbrella_min_len`, `umbrella_max_len`, `null_group_ratio`, `empty_interval_ratio`). **Preserve `generate_tables(spec)` byte-for-byte identical in behavior** so generator-mode workloads remain bit-exact.

---

## Exact Join Semantics & Boundary Rules

### Match Predicate
A left row `l` and right row `r` **match** if and only if ALL of the following hold:
1. **Non-NULL equal group**: `l["group_key"] is not None` and `r["group_key"] is not None` and `l["group_key"] == r["group_key"]`. (SQL `NULL == NULL` is NEVER true.)
2. **Non-empty half-open intervals**: `l["start"] < l["end"]` and `r["start"] < r["end"]`. Zero-length `[a, a)` and inverted `[b, a)` (`b > a`) intervals NEVER match.
3. **Strict half-open overlap**: `l["start"] < r["end"]` and `r["start"] < l["end"]`. Touching intervals such as `[0, 5)` and `[5, 10)` have intersection length `0` and NEVER match.
4. **Minimum overlap threshold**:
   - `overlap_start = max(l["start"], r["start"])`
   - `overlap_end = min(l["end"], r["end"])`
   - `overlap_len = overlap_end - overlap_start`
   - `overlap_len >= min_overlap` (where `min_overlap >= 1`).

### Join Modes

1. **`INNER`**:
   - Emit one row for every matching `(l, r)` pair:
     ```json
     {
       "group_key": "acct-1",
       "left_id": "L1",
       "right_id": "R1",
       "overlap_start": 10,
       "overlap_end": 15,
       "overlap_len": 5,
       "left_payload": {"plan": "pro"},
       "right_payload": "win-a"
     }
     ```
2. **`LEFT`**:
   - Emit every matching `(l, r)` pair identically to `INNER`.
   - For every left row `l` that has **zero** matching right rows — **including** rows where `l["group_key"] is None`, `l["start"] >= l["end"]`, `l["group_key"]` does not exist on the right side, or all overlapping right rows have `overlap_len < min_overlap` — emit **exactly one** unmatched row:
     ```json
     {
       "group_key": "acct-2",
       "left_id": "L3",
       "right_id": null,
       "overlap_start": null,
       "overlap_end": null,
       "overlap_len": 0,
       "left_payload": {"plan": "team"},
       "right_payload": null
     }
     ```
3. **`SEMI`**:
   - Emit each left row `l` that matches **at least one** right row **exactly once** (no duplicates):
     ```json
     {
       "group_key": "acct-1",
       "left_id": "L1",
       "left_payload": {"plan": "pro"}
     }
     ```
4. **`ANTI`**:
   - Emit each left row `l` that matches **zero** right rows (including `l["group_key"] is None` and `l["start"] >= l["end"]`) **exactly once**:
     ```json
     {
       "group_key": null,
       "left_id": "L4",
       "left_payload": {"plan": "orphan"}
     }
     ```

### Canonical Output Ordering (`NULLS LAST`)
Before applying `limit`, all output rows MUST be sorted deterministically:
- For `INNER` and `LEFT`: ascending by
  `(row["group_key"] is None, row["group_key"] or "", row["left_id"], row["right_id"] is None, row["right_id"] or "")`
  (so `""` sorts before `"a"`, non-NULL groups sort lexicographically ascending, `None` sorts **last** (`NULLS LAST`), then `left_id` ascending, then `right_id` ascending with `None` last).
- For `SEMI` and `ANTI`: ascending by
  `(row["group_key"] is None, row["group_key"] or "", row["left_id"])`.

### Output Dictionary Schema & `limit` / `stats` Contract

```json
{
  "join_type": "LEFT",
  "min_overlap": 2,
  "limit": null,
  "stats": {
    "left_input_rows": 5,
    "right_input_rows": 5,
    "total_output_rows": 6,
    "returned_rows": 6,
    "total_overlap": 10
  },
  "rows": [ ... ]
}
```

- `stats.left_input_rows`: `len(left)` (total input rows before filtering).
- `stats.right_input_rows`: `len(right)` (total input rows before filtering).
- `stats.total_output_rows`: exact count of output rows **before** applying `limit`.
- `stats.returned_rows`: `len(rows)` **after** applying `limit` (`min(limit, total_output_rows)` if `limit is not None` else `total_output_rows`).
- `stats.total_overlap`:
  - For `INNER` and `LEFT`: exact integer sum of `overlap_len` across **all** output rows **before** applying `limit` (unmatched `LEFT` rows contribute `0`).
  - For `SEMI` and `ANTI`: `0`.
- `rows`: the first `limit` rows of the canonically sorted output (if `limit is not None`, including `limit == 0` -> `[]`), or all output rows when `limit is None`.

---

## Performance & Algorithmic Complexity Targets

Your optimized `engine.py` must eliminate quadratic $O(N \times M)$ behavior across **all** of the following database kernel workload regimes:

1. **Multi-group partitioning**: Many disjoint groups ($O(N + M)$ hash partitioning by `group_key`, short-circuiting `NULL` groups and unmatched groups).
2. **Skewed / single hot-group interval join**: 80%–100% of rows concentrated in one group (defeats group-only hash partitioning). Requires $O((N + M) \log(N + M) + K)$ sweep-line / sorted-interval active-set join where $K$ is the true match count.
3. **Umbrella intervals + `min_overlap` selectivity**: Long-spanning intervals mixed with thousands of short intervals whose length or overlap is `< min_overlap`. Must prune/transform intervals so false-positive overlap probes do not degenerate to $O(N \times M)$.
4. **Output-independent `SEMI` and `ANTI` joins under dense umbrella overlaps**: Even when umbrella intervals cause $K = \Theta(N \cdot M)$ total overlapping pairs (millions of pairs), `SEMI` and `ANTI` must decide each left row in **$O((N + M) \log(N + M))$** time independent of $K$ (e.g., via a start-sorted right index augmented with prefix-maximum endpoints or an event-counter sweep) without missing matches covered by earlier umbrella intervals.

### Verification Performance Gates
On all hidden scale benchmarks (4,400–5,600 rows per side):
- **Bit-exact** match against the independent oracle.
- **Speedup**: **$\ge 15.0\times$** faster than `starter/engine.py` measured on the same machine (an expert $O((N+M)\log(N+M)+K)$ / $O((N+M)\log M)$ solution typically achieves **$60\times$–$180\times$** speedup).
- **Latency cap**: **$\le 250\text{ ms}$** per perf case (reference solution runs in **$< 15\text{ ms}$** per case).

---

## Constraints & Workspace Scope

- **Python version**: Python `>= 3.9` (`from __future__ import annotations`, no unguarded 3.10+ syntax, runs without `-O`).
- **Dependencies**: Python standard library **only** (`0` third-party packages).
- **Allowed modifications in candidate workspace**:
  - Edit `engine.py`.
  - Add `test.py` (recommended: unit, edge-case, and scaling benchmarks) and `notes.md` (complexity & optimization summary).
  - Do **NOT** modify `test_base.py`, `sample.json`, or `SEED.txt`.
  - Do **NOT** import benchmark test harnesses or hardcode case identifiers.
