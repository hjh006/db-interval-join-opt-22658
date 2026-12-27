# Optimization Notes — Grouped Half-Open Interval Join (`db-interval-join-opt-22658`)

## Summary of Changes

Replaced the quadratic $O(N \times M)$ nested-loop join in `starter/engine.py` with a pure Python 3.9+ standard-library implementation (`bisect`, `copy`, `heapq`, `json`, `operator`, `pathlib`, `sys`, `typing`) that preserves 100% of the functional, validation, ordering (`NULLS LAST`), immutability, non-aliasing, `generate_tables` SplitMix64, and CLI contracts.

No changes were made to `starter/test_base.py`, `starter/sample.json`, `starter/SEED.txt`, or `starter/README.md`.

## Key Algorithmic Optimizations

1. **Exact Integer `min_overlap` Interval Shrinking**
   For $d = \text{min\_overlap} \ge 1$ and integer intervals $L = [l_s, l_e)$, $R = [r_s, r_e)$:
   - Discard any interval with $e - s < d$ immediately during validation/partitioning (retaining degenerate/short left rows in the unmatched bucket for `LEFT` and `ANTI`).
   - Shrink surviving intervals to $[s, e')$ where $e' = e - (d - 1)$.
   - Strict half-open overlap of shrunk intervals ($l_s < r_e' \land r_s < l_e'$) is mathematically equivalent to $\min(l_e, r_e) - \max(l_s, r_s) \ge d$, using exact arbitrary-precision integer arithmetic (safe for negative values and 64-bit+ nanosecond epochs).
   - Eliminates 100% of false-positive overlap probes on umbrella intervals under selective `min_overlap` thresholds.

2. **Fused Single-Pass Validation and Hash Partitioning — $O(N + M)$**
   - Validates every row on both sides (strict `int` rejecting `bool`, required `str` `id`, required `str | None` `group_key` distinguishing `""` from `None`, dict rows) while partitioning into non-`NULL` `group_key` buckets.
   - Short-circuits `NULL` groups, short/empty intervals, and non-matching groups immediately (`SEMI`/`ANTI` do not even retain right-side `id`/`payload`).
   - Processes groups in ascending `group_key` order with `None` last, avoiding global multi-group sorting.

3. **Output-Independent `SEMI` and `ANTI` Joins — $O((N_g + M_g) \log M_g)$**
   - Sorts and union-merges overlapping/touching shrunk right intervals `[r_s, r_e')` into strictly increasing disjoint spans (`m_starts`, `m_ends`).
   - Queries each left interval with `bisect.bisect_right(m_ends, l_s)` (with an $O(1)$ fast path when merged spans collapse to 1 span, typical for dense umbrella workloads), independent of raw overlap pair count $K = \Theta(N \cdot M)$.

4. **Skew-Resilient, Umbrella-Safe `INNER` and `LEFT` Joins — $O((N_g + M_g) \log(N_g + M_g) + K_g)$**
   - Two-way start-sorted plane sweep with tie-breaking $l_s \le r_s$, min-heap eviction on `end_adj`, and dense swap-remove active arrays (`act_lv`/`act_li`/`pos_l`, `act_rv`/`act_ri`/`pos_r`) instead of dicts (preventing CPython compact-dict tombstone scan overhead after bulk expirations).
   - Every inner-loop iteration emits one true match with `overlap_start = s` (current sweep coordinate), eliminating `max()` and false-positive checks.
   - Sorts per-group match tuples via C-level `operator.itemgetter(0, 1)` (never comparing mutable `payload` dicts), merges unmatched rows in `LEFT` mode with `NULLS LAST`, and avoids output dict allocation / payload `deepcopy` for rows truncated by `limit`.

5. **Output-Independent Stats and Bounded Top-$k$ for `INNER` / `LEFT` with `limit`**
   - When `remaining == 0` (e.g., `limit == 0` or subsequent groups after `limit` is filled), computes exact `total_output_rows` and `total_overlap` in $O((N_g + M_g) \log(N_g + M_g))$ via coordinate-compressed Fenwick trees tracking active count and endpoint sum (plus interval-union lookup for unmatched `LEFT` counts).
   - When `remaining > 0` and a dense group exceeds `max(50_000, remaining * 16)` matches, switches to Fenwick stats plus canonical top-$k$ emission so multi-million-pair umbrella groups stay fast even with a small `limit`.

## Verification & Observed Performance (Python 3.9.6)

- `python3 -m unittest -v test_base.py`: **8/8 passed** (0.001 s).
- `python3 -m unittest -v test.py`: **12/12 passed** (0.344 s), covering empty tables, `""` vs `None` ordering, negative and $>2^{120}$ integer bounds, touching/zero-length/inverted intervals, shared IDs across sides, payload non-aliasing, all validation `ValueError` cases, SplitMix64 generator bit-exactness, 20 seeded randomized differential workloads across all 4 join types / `min_overlap` / `limit` combinations against an independent oracle, dense `limit` Fenwick + top-$k$ exactness, dict-tombstone adversarial sweep, and CLI stdout/immutability checks.
- `python3 engine.py sample.json`: outputs exact canonical JSON matching `run(json.loads(...))` (`total_output_rows = 6`, `total_overlap = 10`).

### Benchmarks (`4,800–5,000` rows per side)

| Case | Baseline (ms) | Optimized (ms) | Speedup | Total Output Rows |
|---|---:|---:|---:|---:|
| `multi_group_inner` (40 groups) | 553.52–590.21 | 8.44–9.05 | 65.2x–65.6x | 488 |
| `hot_group_skew_left` (90% hot group) | 998.32–1041.83 | 11.73–11.75 | 85.1x–88.7x | 6,993 |
| `umbrella_min_overlap_inner` (`min_overlap=40`) | 1167.44–1212.95 | 10.82–11.21 | 104.1x–112.1x | 13,066 |
| `sparse_semi_hot` (1 hot group) | 1206.72 | 5.68 | 212.3x | 1,051 |
| `sparse_anti_hot` (1 hot group) | 1164.02 | 5.32 | 218.6x | 3,882 |
| `umbrella_min_ov_semi` (`min_overlap=50`) | 1315.53 | 2.41 | 545.6x | 41 |
| `dense_umbrella_anti_late` (umbrellas at end) | 1342.08 | 4.24 | 316.8x | 0 |
| `dense_umbrella_semi` (early umbrellas) | 5.58 | 5.42 | 1.0x | 4,847 |
| `dense_umbrella_anti` (early umbrellas) | 9.46 | 4.09 | 2.3x | 373 |
| `dense_umbrella_inner_limit0` | (skipped) | 34.23 | N/A | 4,282,584 |
| `dense_umbrella_left_limit25` | (skipped) | 47.95 | N/A | 4,316,345 |
| `dense_inner_5000_all_umb_lim0` | (skipped) | 31.41 | N/A | 15,262,228 |

Note: On `dense_umbrella_semi` and `dense_umbrella_anti` with early random umbrellas, the baseline short-circuits in its inner loop after inspecting just a few right rows (5–9 ms); our optimized engine still completes in 4–5 ms and stays $O((N + M) \log M)$ even when umbrellas appear at the end (`dense_umbrella_anti_late`: 316.8x) or are filtered by `min_overlap` (`umbrella_min_ov_semi`: 545.6x).
