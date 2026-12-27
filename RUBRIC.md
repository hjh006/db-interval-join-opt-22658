# Executable Evaluation Rubric (`db-interval-join-opt-22658`)

Total score: **100.0 points** = **60.0 points Automated Verification (Correctness + Performance Gates)** + **40.0 points Structured Engineering Review**.

Any blocking failure defined in [BLOCKING.md](BLOCKING.md) (`B0`–`B4`) disqualifies a passing badge regardless of raw points.

---

## Part 1: Automated Verification & Performance Gates (60.0 points)

Computed deterministically by `python3 verify.py` against the independent brute-force + event-timeline sweep oracle (`tests/oracle.py`), on-machine starter baseline timings, and weights in `tests/weights.json`:

| Group | Cases | Weight / Case | Subtotal | Coverage |
|---|---:|---:|---:|---|
| `core` (correctness) | 10 | 2.25 pts | **22.50 pts** | Multi-group unsorted `INNER`, equal starts/ends & containment, `min_overlap` filtering, `LEFT` mixed matched/unmatched/NULL/empty, `SEMI` deduplication, `ANTI` with NULLs/empty, two-sided umbrellas, `LEFT` `min_overlap` unmatched fallback, `limit` + full pre-limit `stats`, seeded 180×180 randomized mixed workload |
| `core` (perf gates) | 6 | 2.25 pts | **13.50 pts** | Bit-exact correctness **AND** `speedup >= 15.0x` vs `starter/engine.py` **AND** `elapsed <= 250ms` across: (1) 200-group partition `INNER`, (2) single hot-group `INNER` sweep, (3) 80% skewed hot-group `LEFT`, (4) single-group `min_overlap=500` umbrella pruning, (5) dense umbrella `SEMI` ($K > 4.3\text{M}$), (6) skewed `ANTI` with `min_overlap=20` |
| `edge` | 18 | 0.80 pts | **14.40 pts** | Touching `[a,b)`/`[b,c)` boundaries, zero-length/inverted intervals, `NULL` vs `""` group keys & `NULLS LAST`, negative & 64-bit timestamps, exact `min_overlap` boundary & unit intervals, umbrella-nested `SEMI`/`ANTI`, empty left/right tables, `limit=0` / `limit > total`, payload immutability/aliasing, deterministic `generator` contract |
| `legacy` | 6 | 1.60 pts | **9.60 pts** | Small baseline `INNER`, `LEFT`, `SEMI`, `ANTI`, `min_overlap`, `limit` (100% passing on `starter/engine.py`) |
| **Total** | **40** | — | **60.00 pts** | Exact oracle parity + hardware-calibrated speedup + determinism + immutability |

---

## Part 2: Structured Engineering Review (40.0 points)

Each dimension is scored on a 0–5 anchor scale and multiplied by `max_points / 5`.

### Code Quality (14.0 points)

#### `Q1` — Algorithmic Complexity & Kernel Architecture (**8.0 pts**)
- **5 (8.0 pts)**: Eliminates all quadratic bottlenecks architecturally — hash group partitioning, `NULL`/degenerate/`min_overlap` pre-filtering, exact shrunk-interval or equivalent zero-false-positive sweep-line / indexed interval join achieving $O((N+M)\log(N+M)+K)$ for `INNER`/`LEFT` (immune to hot-group skew and umbrella intervals), and $O((N+M)\log(N+M))$ output-independent indexing (e.g., prefix-max binary search or event-counter sweep) for `SEMI`/`ANTI`.
- **3 (4.8 pts)**: Passes perf gates via solid algorithmic speedup on most cases, but leaves a minor complexity weakness (e.g., false-positive probing under `min_overlap`, or suboptimal dense `SEMI` handling, or unnecessary extra passes).
- **0 (0.0 pts)**: Remains $O(N \times M)$ overall or on hot groups, relies on micro-optimized nested loops, or breaks join semantics to gain speed.

#### `Q2` — Code Clarity, Modularity & Edge-Case Safety (**6.0 pts**)
- **5 (6.0 pts)**: Clean, well-factored per-group join helpers, strict bool-safe integer validation (`not isinstance(v, bool)`), exact `NULLS LAST` canonical sorting, zero input mutation, payload copy isolation, and intact `generate_tables` contract.
- **3 (3.6 pts)**: Readable and mostly modular, with minor duplication, verbose conditionals, or slight validation/immutability gaps.
- **0 (0.0 pts)**: Tangled monolithic logic, hidden cross-call mutable state, float timestamp precision bugs, or crashes on valid edge inputs.

### Test Quality (18.0 points)

#### `T1` — Performance & Scaling Benchmark Coverage in `test.py` (**8.0 pts**)
- **5 (8.0 pts)**: `test.py` explicitly verifies performance/scaling across hot-group skew, `min_overlap` umbrella pruning, dense `SEMI` ($K \gg N+M$), `ANTI` scaling, and an asymptotic growth / ratio check.
- **3 (4.8 pts)**: `test.py` includes 1–2 basic timing tests but omits key adversarial distributions (e.g., umbrella `min_overlap` or dense `SEMI`).
- **0 (0.0 pts)**: No `test.py` added, or no performance/scaling coverage beyond `test_base.py`.

#### `T2` — Edge-Case & Correctness Regression Depth (**6.0 pts**)
- **5 (6.0 pts)**: Covers high-signal edge regressions: touching boundaries across all 4 join modes, `NULL` vs `""` group ordering, umbrella-nested right intervals in `SEMI`/`ANTI`, exact `min_overlap` boundaries, 64-bit timestamps, `limit=0` stats, payload aliasing, invalid input errors, and seeded randomized equivalence against an independent brute-force oracle.
- **3 (3.6 pts)**: Covers several edge cases (e.g., touching boundaries, empty inputs) but misses subtle index/boundary regressions (such as umbrella-nested `SEMI`/`ANTI` or `NULL` vs `""`).
- **0 (0.0 pts)**: Only happy-path smoke tests or failing tests.

#### `T3` — Test Determinism & Independence (**4.0 pts**)
- **5 (4.0 pts)**: 100% deterministic (fixed seeds), fast (`<2s`), stdlib-only, independent reference verification, with zero flakiness or workspace file mutations.
- **2 (1.6 pts)**: Mostly deterministic but relies on overly tight machine-specific timers or unnecessary coupling to private helpers.
- **0 (0.0 pts)**: Flaky tests, non-stdlib dependencies, or tests that modify starter fixtures.

### Scope & Engineering Hygiene (8.0 points)

#### `S` — Modification Scope (**4.0 pts**)
- **5 (4.0 pts)**: Only `engine.py` modified and optional `test.py` / `notes.md` added; `test_base.py`, `sample.json`, and `SEED.txt` untouched; zero extraneous artifacts.
- **2 (1.6 pts)**: Minor benign extra file or unused helper left behind, with protected starter files still intact.
- **0 (0.0 pts)**: Modifies protected starter files (`test_base.py`, `sample.json`, `SEED.txt`) or introduces disallowed workspace changes.

#### `F` — Conventions, Determinism & Notes (**4.0 pts**)
- **5 (4.0 pts)**: Pure Python 3.9+ stdlib (`from __future__ import annotations`), clean CLI & deterministic JSON output, and clear complexity analysis + measured speedup notes in `notes.md`.
- **2 (1.6 pts)**: Follows Python 3.9+ stdlib conventions cleanly, but `notes.md` is missing or superficial.
- **0 (0.0 pts)**: Breaks Python 3.9 compatibility, introduces third-party imports, or produces non-deterministic output.
