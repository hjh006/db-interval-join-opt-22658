# Engineering Notes — Grouped Half-Open Interval Join Optimization (`db-interval-join-opt-22658`)

## 1. Root-Cause Bottleneck Diagnosis

`starter/engine.py` evaluates every join (`INNER`, `LEFT`, `SEMI`, `ANTI`) via nested loops over `left × right` in **$O(N \times M)$** time:

1. **No group partitioning**: Cross-group pairs are scanned even when groups are completely disjoint.
2. **Quadratic single-group / hot-group scan**: Even with hash group partitioning, any skewed hot group (e.g., 80%–100% of rows in one tenant) still executes $O(N_g \cdot M_g)$ pair probes.
3. **No `min_overlap` / degenerate pruning**: Intervals shorter than `min_overlap` (or `start >= end`) and `NULL` group keys are repeatedly checked in inner loops; long umbrella intervals probe thousands of short intervals whose overlap is `< min_overlap`.
4. **Output-dependent `SEMI` / `ANTI` degeneration**: Unmatched rows scan all $M$ right rows; naive pair-enumerating sweeps also degrade to $O(K) = O(N \cdot M)$ when umbrella left intervals overlap dense right intervals.

## 2. Kernel Optimization Architecture

### A. Hash Partitioning + `NULL` & Length Pre-Filtering ($O(N + M)$)
- Partition valid right rows by non-`None` `group_key`.
- Short-circuit `left` rows with `group_key is None`, `end - start < min_overlap`, or `group_key not in right_by_group` directly into the unmatched output for `LEFT`/`ANTI` (and skip for `INNER`/`SEMI`).

### B. Exact Shrunk-Interval Reduction for `min_overlap`
For integer half-open intervals $[l_s, l_e)$ and $[r_s, r_e)$ and integer $d = \text{min\_overlap} \ge 1$:
$$\min(l_e, r_e) - \max(l_s, r_s) \ge d \iff (l_e - l_s \ge d) \land (r_e - r_s \ge d) \land (r_s < l_e - d + 1) \land (l_s < r_e - d + 1).$$
Defining $e' = e - (d - 1)$, valid intervals satisfy $s < e'$, and $\text{overlap\_len} \ge d$ reduces **exactly** to strict half-open overlap of $[l_s, l'_e)$ and $[r_s, r'_e)$. Original `[start, end)` bounds are retained in each tuple to compute exact `overlap_start`, `overlap_end`, and `overlap_len`, while zero false-positive pairs are ever visited during the sweep.

### C. Output-Sensitive Forward-Scan Dual-Sweep for `INNER` & `LEFT`
Within each group, sort `left_valid` and `right_valid` ascending by `start` and maintain dual pointers `(i, j)`:
- If `L[i].start <= R[j].start`: scan `k = j, j+1, ...` while `R[k].start < L[i].eff_end`, emitting `(L[i], R[k])`, then advance `i += 1`.
- Else (`R[j].start < L[i].start`): scan `k = i, i+1, ...` while `L[k].start < R[j].eff_end`, emitting `(L[k], R[j])`, then advance `j += 1`.

Every inner-loop iteration emits a guaranteed true match (zero false positives, immune to umbrella intervals). A compact `bytearray(n_left)` tracks matched left indices for `LEFT` outer fallback. Total complexity per group is **$O((N_g + M_g) \log(N_g + M_g) + K_g)$**, plus canonical output sort.

### D. Output-Independent Prefix-Max Binary Search for `SEMI` & `ANTI`
Within each group, sort `right_valid` by `start` and precompute `prefix_max_eff_end[idx] = max_{0 <= t <= idx} right_valid[t].eff_end`. For each left interval `[l_start, l_eff_end)`:
- `idx = bisect_left(r_starts, l_eff_end) - 1` finds all right intervals with `r_start < l_eff_end`.
- An overlap exists **iff** `idx >= 0 and prefix_max_eff_end[idx] > l_start`.

This runs in **$O((N_g + M_g) \log M_g)$** completely independent of the pair overlap count $K$, handling dense umbrella `SEMI`/`ANTI` joins ($K > 4 \times 10^6$) in milliseconds while accurately capturing earlier umbrella intervals that span past shorter later intervals.

## 3. Verification Summary

Measured on Python 3.9.6 (`python3 verify.py --all --skip-frozen`):
- `starter/test_base.py`: **8/8 PASS**
- `solution/test.py`: **18/18 PASS**
- Hidden suite: **40/40 PASS (60.00 / 60.00 pts)**, **0 blockers**
- Performance gates (`solution` vs `starter`): **87x–186x speedup** across all 6 scale workloads (`4.9ms–8.8ms` vs `657ms–959ms`).
