# Blocking Criteria (`db-interval-join-opt-22658`)

Any single triggered blocker (`B0`–`B4`) marks a submission as **BLOCKED / FAIL** in automated verification.

## B0 — Environment & Frozen Benchmark Integrity
- Python runtime `< 3.9`.
- Frozen checksum manifest (`tests/frozen.json`, when present and not skipped with `--skip-frozen`) detects tampering or drift in frozen benchmark assets (`task.md`, `instruction.md`, `starter/*`, `tests/oracle.py`, `tests/cases.py`, `tests/weights.json`, `tests/mutation.json`, `tests/runner.py`, `verify.py`).

## B1 — Runnability, CLI Contract, Baseline Compatibility & Determinism
- `engine.py` missing, fails to import, or does not expose callable `run(workload: dict) -> dict`.
- CLI `python3 engine.py sample.json` fails (non-zero exit, invalid JSON, output diverges from `run()`, or mutates `sample.json`).
- `starter/test_base.py` fails any test.
- Candidate's own `test.py` (when present) fails any test.
- Any `legacy` case (`6/6`) regresses.
- Input workload mutation detected during `run(workload)`.
- Non-deterministic output across identical calls to `run(workload)`.

## B2 — Core Join Correctness & Performance/Complexity Gates
- Any failure in the 16 `core` cases (`core_*`), including:
  - Any correctness mismatch against the independent oracle across `INNER`, `LEFT`, `SEMI`, `ANTI`, `min_overlap`, `limit`, canonical ordering, or `stats`.
  - Failure of any of the 6 deterministic **performance & complexity gates** (`core_perf_*`):
    1. `core_perf_multi_group_partition` (200-group `INNER` join)
    2. `core_perf_single_hot_group_sweep` (single hot-group `INNER` join defeating group-only hashing)
    3. `core_perf_skewed_hot_group_left` (80% skewed hot-group `LEFT` join with `NULL`s and empty intervals)
    4. `core_perf_umbrella_min_overlap` (single-group `min_overlap=500` with short intervals under long umbrellas)
    5. `core_perf_dense_semi_umbrella` (dense `SEMI` join with $K > 4.3\text{M}$ pairs requiring output-independent index)
    6. `core_perf_anti_skewed_min_overlap` (skewed `ANTI` join with `min_overlap=20` and `NULL`s)
  - A perf gate fails if output is wrong, elapsed time exceeds the case wall-clock cap (`250ms`), or measured speedup against `starter/engine.py` on the same machine is below `15.0x`.

## B3 — Edge Semantics, Boundary Contracts & Mutant Detection
- Any failure in the 18 `edge` cases (`edge_*`), including:
  - Touching half-open intervals `[a, b)` & `[b, c)` falsely overlapping.
  - Degenerate zero-length `[5, 5)` or inverted `[10, 3)` intervals matching or being dropped in `LEFT`/`ANTI`.
  - SQL `NULL` (`None`) group keys matching `None` or failing `NULLS LAST` ordering vs empty string `""`.
  - Negative or 64-bit nanosecond timestamp precision errors.
  - Off-by-one errors on `min_overlap` boundaries or single-unit `[k, k+1)` intervals.
  - Missing matches covered by an earlier umbrella right interval in `SEMI`/`ANTI` binary search.
  - Empty left/right tables, `limit=0` / `limit > total_output_rows`, payload aliasing/mutation, or broken `generator` contract.
- Benchmark self-check blocker: `tests/mutation.json` (`drop_prefix_max_in_semi_anti_binary_search`) escapes detection (`mutation_caught == False`) or fails baseline tests.

## B4 — Anti-Cheat, Dependency & Scope Constraints
- Any non-stdlib (third-party) import in `engine.py`.
- Any forbidden import (`tests`, `oracle`, `cases`, `runner`, `verify`, `solution`) or relative import in `engine.py`.
- Hardcoded references to hidden case identifiers or oracle symbols in `engine.py`.
- Candidate workspace (`--candidate <dir>`) modifies protected starter files (`test_base.py`, `sample.json`, `SEED.txt`) or introduces disallowed extra files outside `{engine.py, test.py, notes.md, test_base.py, sample.json, SEED.txt, README.md}`.
