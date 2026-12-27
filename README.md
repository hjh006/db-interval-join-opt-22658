# ClawHunt B6 Benchmark — `db-interval-join-opt-22658`

**Database Kernel Grouped Half-Open Interval Join `[start, end)` Performance Optimization**  
**Order #22658 · 数据库内核 · Performance Optimization · 专家 (Expert)**

## Overview

This benchmark evaluates deep database kernel performance optimization on a **grouped half-open interval join `[start, end)`** operator supporting `INNER`, `LEFT`, `SEMI`, and `ANTI` joins, `min_overlap` filtering, SQL `NULL` group-key semantics (`NULL != NULL`, `NULLS LAST`), degenerate interval handling (`start >= end`), deterministic canonical ordering, and `limit` with full pre-limit statistics.

- **`starter/engine.py`** is a clean, **100% functionally correct** $O(N \times M)$ nested-loop baseline that passes all 8 baseline tests (`starter/test_base.py`) and all 34 correctness/edge/legacy cases, but fails all 6 performance/complexity gates (`656ms–959ms` per scale workload, `1.0x` speedup).
- **`solution/engine.py`** replaces quadratic probing with:
  1. Hash group-partitioning + `NULL` / length pre-filtering,
  2. Exact shrunk-interval reduction $[s, e - d + 1)$ for zero-false-positive `min_overlap` filtering,
  3. Output-sensitive $O((N + M) \log(N + M) + K)$ **Forward-Scan Dual-Sweep** for `INNER`/`LEFT` (resilient to hot-group skew and umbrella intervals),
  4. Output-independent $O((N + M) \log(N + M))$ **Prefix-Max Augmented Sorted-Index Binary Search** for `SEMI`/`ANTI` (immune to dense $K = \Theta(N \cdot M)$ umbrella overlaps).
- Verified speedups on `solution` vs `starter`: **87x–186x** (`4.9ms–8.8ms` vs `657ms–959ms`), **40/40 hidden cases PASS (60.00/60.00)**, **0 blockers**.

## Quick Start

```bash
# List all 40 hidden cases and weights
python3 verify.py --list

# Run full offline verification (starter, solution, mutant; auto-includes trial/ if present)
python3 verify.py --all --skip-frozen

# Evaluate a candidate workspace directory with strict scope checks
python3 verify.py --candidate ./solution --skip-frozen

# Run a single hidden case with JSON output
python3 verify.py --case core_perf_umbrella_min_overlap --skip-frozen --json
```

## Repository Layout (Harbor-Compatible + Self-Contained Offline Verifier)

```text
db-interval-join-opt-22658/
├── README.md
├── task.md                 # Complete task specification
├── instruction.md          # Byte-for-byte identical copy of task.md (Harbor)
├── task.toml               # Harbor benchmark metadata
├── ENVIRONMENT.md          # Runtime & Docker instructions
├── RUBRIC.md               # 60 automated (correctness + perf gates) + 40 structured review
├── BLOCKING.md             # B0-B4 automated blockers
├── SOURCES.md              # Originality, provenance & MIT + AI training/adaptation grant
├── verify.py               # Offline CLI verifier (--all, --candidate, --case, --list, --json)
├── environment/
│   └── Dockerfile          # python:3.12-slim Harbor environment
├── starter/
│   ├── README.md
│   ├── SEED.txt
│   ├── sample.json
│   ├── engine.py           # Correct O(N*M) nested-loop baseline
│   └── test_base.py        # 8 passing baseline correctness tests
├── solution/
│   ├── engine.py           # Optimal O((N+M)log(N+M)+K) / O((N+M)logM) engine
│   ├── test.py             # 18 correctness, edge-case & scaling benchmark tests
│   ├── notes.md            # Root-cause complexity analysis & proofs
│   ├── answer.patch        # Verified unified diff (starter/engine.py -> solution/engine.py)
│   ├── solve.sh            # Harbor solve script
│   └── review.json         # Structured 100/100 reference rubric review
└── tests/
    ├── oracle.py           # 100% independent brute-force + discrete event-sweep oracle
    ├── cases.py            # 40 deterministic cases (16 core [incl. 6 perf gates], 18 edge, 6 legacy)
    ├── weights.json        # Exact automated weights summing to 60.00
    ├── mutation.json       # Subtle 1-hunk regression spec for mutant self-check
    ├── runner.py           # Isolated workspace runner, AST safety & calibrated perf gates
    └── test.sh             # Harbor test entrypoint
```

## Scoring Summary

- **Automated Verification (60.0 pts)**: 16 `core` (10 correctness + 6 perf gates = 36.0 pts), 18 `edge` (14.4 pts), 6 `legacy` (9.6 pts).
- **Structured Engineering Review (40.0 pts)**: Code Quality (`Q1` 8 + `Q2` 6), Test Quality (`T1` 8 + `T2` 6 + `T3` 4), Scope & Hygiene (`S` 4 + `F` 4).
- **Blocking Gates (`B0`–`B4`)**: See [BLOCKING.md](BLOCKING.md).
