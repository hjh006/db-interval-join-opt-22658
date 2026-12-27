from __future__ import annotations

"""40 deterministic hidden test cases for db-interval-join-opt-22658.

Breakdown:
  - 16 core cases (10 algorithmic/semantic + 6 performance/complexity gates)
  - 18 edge cases (boundaries, degenerate intervals, NULLs, 64-bit timestamps,
    umbrella SEMI/ANTI, empty sides, limits, payload immutability, generator)
  - 6 legacy cases (small correctness baseline tests passing on starter)
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    group: str  # "core" | "edge" | "legacy"
    category: str
    title: str
    workload: Dict[str, Any]
    is_perf: bool = False
    min_speedup: float = 0.0
    max_seconds: float = 10.0


_MASK64 = (1 << 64) - 1


class _CaseRng:
    __slots__ = ("_s",)

    def __init__(self, seed: int) -> None:
        self._s = seed & _MASK64

    def next_u64(self) -> int:
        self._s = (self._s + 0x9E3779B97F4A7C15) & _MASK64
        z = self._s
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
        return (z ^ (z >> 31)) & _MASK64

    def next_float(self) -> float:
        return (self.next_u64() >> 11) * (1.0 / (1 << 53))

    def randint(self, lo: int, hi: int) -> int:
        return lo + (self.next_u64() % (hi - lo + 1))


def _row(
    rid: str,
    group_key: Optional[str],
    start: int,
    end: int,
    payload: Any = None,
) -> Dict[str, Any]:
    return {
        "id": rid,
        "group_key": group_key,
        "start": start,
        "end": end,
        "payload": payload,
    }


def _gen_multi_group_perf() -> Dict[str, Any]:
    """200 groups, 5600 x 5600 rows, sparse overlaps."""
    rng = _CaseRng(2265801)
    n_left, n_right = 5600, 5600
    groups = 200
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    for i in range(n_left):
        g = f"tenant-{rng.randint(0, groups - 1):03d}"
        s = rng.randint(0, 150_000)
        e = s + rng.randint(50, 300)
        left.append(_row(f"L{i:05d}", g, s, e, i % 13))
    for j in range(n_right):
        g = f"tenant-{rng.randint(0, groups - 1):03d}"
        s = rng.randint(0, 150_000)
        e = s + rng.randint(50, 300)
        right.append(_row(f"R{j:05d}", g, s, e, j % 11))
    return {"join_type": "INNER", "min_overlap": 1, "limit": None, "left": left, "right": right}


def _gen_single_hot_group_perf() -> Dict[str, Any]:
    """Single hot group, 4500 x 4500 rows across wide timeline, defeating group-only hashing."""
    rng = _CaseRng(2265802)
    n_left, n_right = 4500, 4500
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    for i in range(n_left):
        s = rng.randint(0, 6_000_000)
        e = s + rng.randint(100, 600)
        left.append(_row(f"L{i:05d}", "hot-0", s, e, i % 7))
    for j in range(n_right):
        s = rng.randint(0, 6_000_000)
        e = s + rng.randint(100, 600)
        right.append(_row(f"R{j:05d}", "hot-0", s, e, j % 9))
    return {"join_type": "INNER", "min_overlap": 1, "limit": None, "left": left, "right": right}


def _gen_skewed_hot_group_left_perf() -> Dict[str, Any]:
    """80% hot group + 80 cold groups + 5% NULL + 5% empty intervals, 4800 x 4800 LEFT join."""
    rng = _CaseRng(2265803)
    n_left, n_right = 4800, 4800
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    for i in range(n_left):
        u = rng.next_float()
        if u < 0.05:
            g: Optional[str] = None
        elif u < 0.85:
            g = "hot-main"
        else:
            g = f"cold-{rng.randint(0, 79):02d}"
        s = rng.randint(0, 5_000_000)
        if rng.next_float() < 0.05:
            e = s - rng.randint(0, 3)
        else:
            e = s + rng.randint(80, 500)
        left.append(_row(f"L{i:05d}", g, s, e, i % 5))
    for j in range(n_right):
        u = rng.next_float()
        if u < 0.05:
            g = None
        elif u < 0.85:
            g = "hot-main"
        else:
            g = f"cold-{rng.randint(0, 79):02d}"
        s = rng.randint(0, 5_000_000)
        if rng.next_float() < 0.05:
            e = s
        else:
            e = s + rng.randint(80, 500)
        right.append(_row(f"R{j:05d}", g, s, e, j % 5))
    return {"join_type": "LEFT", "min_overlap": 10, "limit": None, "left": left, "right": right}


def _gen_umbrella_min_overlap_perf() -> Dict[str, Any]:
    """Single group with min_overlap=500: thousands of short intervals under long umbrellas."""
    rng = _CaseRng(2265804)
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    # 3800 short intervals (len 10..499 -> CANNOT satisfy min_overlap=500)
    # + 600 long intervals (len 1000..3500 across wide domain -> sparse valid matches)
    for i in range(3800):
        s = rng.randint(0, 120_000)
        e = s + rng.randint(10, 499)
        left.append(_row(f"LS{i:05d}", "grp-u", s, e, 1))
    for i in range(600):
        s = rng.randint(0, 500_000)
        e = s + rng.randint(1000, 3500)
        left.append(_row(f"LU{i:05d}", "grp-u", s, e, 2))
    for j in range(3800):
        s = rng.randint(0, 120_000)
        e = s + rng.randint(10, 499)
        right.append(_row(f"RS{j:05d}", "grp-u", s, e, 3))
    for j in range(600):
        s = rng.randint(0, 500_000)
        e = s + rng.randint(1000, 3500)
        right.append(_row(f"RU{j:05d}", "grp-u", s, e, 4))
    left.append(_row("L_BND_MISS", "grp-u", 900_000, 901_000, 9))
    left.append(_row("L_BND_HIT", "grp-u", 910_000, 911_000, 9))
    right.append(_row("R_BND_MISS", "grp-u", 900_501, 902_000, 9))
    right.append(_row("R_BND_HIT", "grp-u", 910_500, 912_000, 9))
    return {"join_type": "INNER", "min_overlap": 500, "limit": None, "left": left, "right": right}


def _gen_dense_semi_umbrella_perf() -> Dict[str, Any]:
    """Dense SEMI join where 1800 umbrella left rows overlap 2400 right rows (K > 4.3M)
    plus 3200 unmatched left rows and a nested-right umbrella probe."""
    rng = _CaseRng(2265805)
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    for i in range(1800):
        left.append(_row(f"LU{i:05d}", "dense", rng.randint(0, 500), 50_000 + rng.randint(0, 500), i % 3))
    for i in range(3200):
        s = 200_000 + rng.randint(0, 99_000)
        left.append(_row(f"LN{i:05d}", "dense", s, s + rng.randint(5, 30), i % 3))
    left.append(_row("L_UMBRELLA_PROBE", "dense", 130_000, 130_100, 99))

    for j in range(2400):
        s = rng.randint(1_000, 48_000)
        right.append(_row(f"RD{j:05d}", "dense", s, s + rng.randint(10, 200), j % 3))
    right.append(_row("R_UMBRELLA_SPAN", "dense", 100_000, 150_000, 88))
    for j in range(2599):
        s = rng.randint(110_000, 125_000)
        right.append(_row(f"RS{j:05d}", "dense", s, s + rng.randint(2, 15), j % 3))

    return {"join_type": "SEMI", "min_overlap": 1, "limit": None, "left": left, "right": right}


def _gen_anti_skewed_min_overlap_perf() -> Dict[str, Any]:
    """ANTI join with 3 skewed hot groups + NULLs + min_overlap=20, 5200 x 5200 mostly unmatched."""
    rng = _CaseRng(2265806)
    n_left, n_right = 5200, 5200
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    hot_names = ("h0", "h1", "h2")
    for i in range(n_left):
        u = rng.next_float()
        g: Optional[str] = None if u < 0.05 else hot_names[i % 3]
        s = rng.randint(0, 2_500_000)
        e = s + rng.randint(25, 250)
        left.append(_row(f"L{i:05d}", g, s, e, i % 10))
    for j in range(n_right):
        u = rng.next_float()
        g = None if u < 0.05 else hot_names[j % 3]
        s = rng.randint(0, 2_500_000)
        e = s + rng.randint(25, 250)
        right.append(_row(f"R{j:05d}", g, s, e, j % 10))
    return {"join_type": "ANTI", "min_overlap": 20, "limit": None, "left": left, "right": right}


def _gen_randomized_mixed_core() -> Dict[str, Any]:
    """Deterministic seeded mixed stress case (180 x 180) cross-checked against brute-force oracle."""
    rng = _CaseRng(2265899)
    groups: List[Optional[str]] = ["alpha", "beta", "gamma", "", None]
    left: List[Dict[str, Any]] = []
    right: List[Dict[str, Any]] = []
    for i in range(180):
        g = groups[rng.randint(0, len(groups) - 1)]
        s = rng.randint(-100, 300)
        kind = rng.randint(0, 9)
        if kind == 0:
            e = s - rng.randint(0, 5)  # empty/inverted
        elif kind == 1:
            e = s + rng.randint(80, 150)  # umbrella
        else:
            e = s + rng.randint(1, 25)
        left.append(_row(f"L{i:03d}", g, s, e, {"i": i, "k": kind}))
    for j in range(180):
        g = groups[rng.randint(0, len(groups) - 1)]
        s = rng.randint(-100, 300)
        kind = rng.randint(0, 9)
        if kind == 0:
            e = s - rng.randint(0, 5)
        elif kind == 1:
            e = s + rng.randint(80, 150)
        else:
            e = s + rng.randint(1, 25)
        right.append(_row(f"R{j:03d}", g, s, e, {"j": j, "k": kind}))
    return {"join_type": "LEFT", "min_overlap": 3, "limit": None, "left": left, "right": right}


def build_cases() -> List[CaseSpec]:
    cases: List[CaseSpec] = [
        # =====================================================================
        # CORE CASES (16 total: 10 correctness/semantics + 6 perf/scaling gates)
        # =====================================================================
        CaseSpec(
            case_id="core_inner_multi_group_basic",
            group="core",
            category="core_correctness",
            title="Multi-group unsorted INNER join with canonical ordering",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L3", "g2", 10, 25, "p3"),
                    _row("L1", "g1", 20, 35, "p1"),
                    _row("L2", "g1", 0, 12, "p2"),
                    _row("L4", "g3", 0, 100, "p4"),
                ],
                "right": [
                    _row("R2", "g1", 5, 25, "q2"),
                    _row("R1", "g1", 30, 40, "q1"),
                    _row("R3", "g2", 0, 15, "q3"),
                    _row("R4", "g2", 24, 50, "q4"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_inner_equal_starts_and_containment",
            group="core",
            category="core_correctness",
            title="Identical starts, identical ends, exact duplicates, and full containment",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L1", "g", 10, 50, 1),
                    _row("L2", "g", 10, 20, 2),
                    _row("L3", "g", 30, 50, 3),
                    _row("L4", "g", 20, 30, 4),
                ],
                "right": [
                    _row("R1", "g", 10, 50, 10),
                    _row("R2", "g", 10, 15, 20),
                    _row("R3", "g", 20, 50, 30),
                    _row("R4", "g", 10, 50, 40),
                ],
            },
        ),
        CaseSpec(
            case_id="core_inner_min_overlap_filtering",
            group="core",
            category="core_correctness",
            title="INNER join with min_overlap=10 filtering partial & short overlaps",
            workload={
                "join_type": "INNER",
                "min_overlap": 10,
                "left": [
                    _row("L1", "g", 0, 20, "a"),
                    _row("L2", "g", 0, 9, "too-short"),
                    _row("L3", "g", 50, 80, "c"),
                ],
                "right": [
                    _row("R1", "g", 11, 40, "ov9"),
                    _row("R2", "g", 10, 40, "ov10"),
                    _row("R3", "g", 0, 20, "ov20"),
                    _row("R4", "g", 70, 85, "ov10-b"),
                    _row("R5", "g", 71, 85, "ov9-b"),
                    _row("R6", "g", 55, 64, "short-r"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_left_outer_mixed_matched_unmatched",
            group="core",
            category="core_correctness",
            title="LEFT join combining matched, unmatched, missing-group, NULL, and empty rows",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [
                    _row("L1", "g1", 0, 10, "m"),
                    _row("L2", "g1", 20, 30, "unm-gap"),
                    _row("L3", "g-only-left", 0, 10, "unm-grp"),
                    _row("L4", None, 0, 10, "unm-null"),
                    _row("L5", "g1", 5, 5, "unm-zero"),
                    _row("L6", "g1", 9, 4, "unm-inv"),
                ],
                "right": [
                    _row("R1", "g1", 5, 15, "r1"),
                    _row("R2", "g1", 0, 3, "r2"),
                    _row("R3", None, 0, 100, "r-null"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_semi_deduplication_multi_match",
            group="core",
            category="core_correctness",
            title="SEMI join emits each matched left row exactly once despite many right matches",
            workload={
                "join_type": "SEMI",
                "min_overlap": 2,
                "left": [
                    _row("L1", "g1", 0, 100, "many"),
                    _row("L2", "g1", 200, 210, "one"),
                    _row("L3", "g1", 300, 310, "too-thin"),
                    _row("L4", None, 0, 100, "null"),
                ],
                "right": [
                    _row(f"R{k}", "g1", k * 5, k * 5 + 10, k) for k in range(10)
                ]
                + [
                    _row("R_ONE", "g1", 208, 220, 100),
                    _row("R_THIN", "g1", 309, 320, 101),
                    _row("R_NULL", None, 0, 100, 102),
                ],
            },
        ),
        CaseSpec(
            case_id="core_anti_mixed_groups_and_nulls",
            group="core",
            category="core_correctness",
            title="ANTI join retains unmatched, NULL-group, empty, and insufficient-overlap left rows",
            workload={
                "join_type": "ANTI",
                "min_overlap": 5,
                "left": [
                    _row("L1", "g1", 0, 20, "matched"),
                    _row("L2", "g1", 25, 35, "thin-match"),
                    _row("L3", "g2", 0, 50, "missing-grp"),
                    _row("L4", None, 0, 50, "null-grp"),
                    _row("L5", "g1", 10, 10, "empty"),
                ],
                "right": [
                    _row("R1", "g1", 15, 29, "r1"),
                    _row("R2", None, 0, 100, "r-null"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_umbrella_intervals_both_sides",
            group="core",
            category="core_correctness",
            title="Long umbrella intervals on both sides mixed with short dense intervals",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L_UMB1", "g", 0, 1000, "u1"),
                    _row("L_UMB2", "g", 100, 900, "u2"),
                    _row("L_S1", "g", 50, 60, "s1"),
                    _row("L_S2", "g", 500, 510, "s2"),
                    _row("L_S3", "g", 950, 960, "s3"),
                ],
                "right": [
                    _row("R_UMB1", "g", 0, 1000, "ru1"),
                    _row("R_S1", "g", 55, 65, "rs1"),
                    _row("R_S2", "g", 495, 505, "rs2"),
                    _row("R_S3", "g", 955, 1020, "rs3"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_left_min_overlap_fallback_unmatched",
            group="core",
            category="core_correctness",
            title="LEFT join emits left row unmatched when overlaps exist but all < min_overlap",
            workload={
                "join_type": "LEFT",
                "min_overlap": 15,
                "left": [
                    _row("L1", "g", 0, 30, "p1"),
                    _row("L2", "g", 100, 150, "p2"),
                ],
                "right": [
                    _row("R1", "g", 16, 40, "ov14"),
                    _row("R2", "g", -10, 14, "ov14-left"),
                    _row("R3", "g", 135, 160, "ov15-hit"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_limit_ordering_and_full_stats",
            group="core",
            category="core_correctness",
            title="LIMIT truncates after canonical sort while stats report full pre-limit totals",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "limit": 4,
                "left": [
                    _row("L2", "g2", 0, 20, "b"),
                    _row("L1", "g1", 0, 20, "a"),
                    _row("L3", "g1", 5, 25, "c"),
                ],
                "right": [
                    _row("R3", "g2", 10, 30, "z"),
                    _row("R2", "g1", 10, 30, "y"),
                    _row("R1", "g1", 0, 15, "x"),
                ],
            },
        ),
        CaseSpec(
            case_id="core_randomized_seeded_mixed_ops",
            group="core",
            category="core_correctness",
            title="Seeded 180x180 mixed groups/NULLs/empty/umbrellas/negative LEFT join",
            workload=_gen_randomized_mixed_core(),
        ),
        # --- 6 Performance & Complexity Optimization Gates ---
        CaseSpec(
            case_id="core_perf_multi_group_partition",
            group="core",
            category="core_performance",
            title="Perf gate: 200-group 5600x5600 INNER join (group partitioning + sweep)",
            workload=_gen_multi_group_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        CaseSpec(
            case_id="core_perf_single_hot_group_sweep",
            group="core",
            category="core_performance",
            title="Perf gate: single hot-group 4500x4500 INNER join (defeats group-only hash)",
            workload=_gen_single_hot_group_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        CaseSpec(
            case_id="core_perf_skewed_hot_group_left",
            group="core",
            category="core_performance",
            title="Perf gate: 80% skewed hot-group + NULL/empty 4800x4800 LEFT join",
            workload=_gen_skewed_hot_group_left_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        CaseSpec(
            case_id="core_perf_umbrella_min_overlap",
            group="core",
            category="core_performance",
            title="Perf gate: single-group min_overlap=500 with thousands of short intervals under umbrellas",
            workload=_gen_umbrella_min_overlap_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        CaseSpec(
            case_id="core_perf_dense_semi_umbrella",
            group="core",
            category="core_performance",
            title="Perf gate: dense umbrella SEMI join (K > 4.3M pairs, requires O((N+M)logM) index)",
            workload=_gen_dense_semi_umbrella_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        CaseSpec(
            case_id="core_perf_anti_skewed_min_overlap",
            group="core",
            category="core_performance",
            title="Perf gate: skewed 5200x5200 ANTI join with min_overlap=20 and NULL groups",
            workload=_gen_anti_skewed_min_overlap_perf(),
            is_perf=True,
            min_speedup=15.0,
            max_seconds=0.25,
        ),
        # =====================================================================
        # EDGE CASES (18 total)
        # =====================================================================
        CaseSpec(
            case_id="edge_touching_boundaries_no_overlap",
            group="edge",
            category="boundary",
            title="Touching half-open endpoints [a,b) and [b,c) never overlap in either order",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L1", "g", 0, 5),
                    _row("L2", "g", 10, 15),
                ],
                "right": [
                    _row("R1", "g", 5, 10),
                    _row("R2", "g", 15, 20),
                    _row("R3", "g", -5, 0),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_touching_boundaries_left_anti",
            group="edge",
            category="boundary",
            title="Touching intervals emit as unmatched in LEFT join with overlap_len=0",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [_row("L1", "g", 0, 5, "a"), _row("L2", "g", 5, 10, "b")],
                "right": [_row("R1", "g", 5, 5, "zero"), _row("R2", "g", 10, 20, "touch"), _row("R3", "g", -10, 0, "touch2")],
            },
        ),
        CaseSpec(
            case_id="edge_zero_length_and_inverted_intervals",
            group="edge",
            category="degenerate",
            title="Zero-length [5,5) and inverted [10,3) intervals never match on either side",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [
                    _row("L1", "g", 5, 5, "z"),
                    _row("L2", "g", 10, 3, "inv"),
                    _row("L3", "g", 0, 20, "valid"),
                ],
                "right": [
                    _row("R1", "g", 5, 5, "rz"),
                    _row("R2", "g", 15, 2, "rinv"),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_null_group_keys_never_match",
            group="edge",
            category="null_semantics",
            title="SQL NULL group_key never matches NULL in INNER join",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [_row("L1", None, 0, 100), _row("L2", None, 10, 20)],
                "right": [_row("R1", None, 0, 100), _row("R2", None, 10, 20)],
            },
        ),
        CaseSpec(
            case_id="edge_null_group_keys_left_ordering_nulls_last",
            group="edge",
            category="null_semantics",
            title="Empty string group_key matches empty string while NULL never matches and sorts NULLS LAST",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [
                    _row("L_NULL", None, 0, 10, "n"),
                    _row("L_Z", "z", 0, 10, "z"),
                    _row("L_EMPTY", "", 0, 10, "e"),
                    _row("L_A", "a", 0, 10, "a"),
                ],
                "right": [
                    _row("R_EMPTY", "", 5, 15, "re"),
                    _row("R_NULL", None, 0, 20, "rn"),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_negative_timestamps",
            group="edge",
            category="timestamps",
            title="Negative and zero-crossing integer timestamps",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L1", "g", -1000, -500),
                    _row("L2", "g", -10, 10),
                    _row("L3", "g", -500, -400),
                ],
                "right": [
                    _row("R1", "g", -600, -500),
                    _row("R2", "g", -5, 5),
                    _row("R3", "g", -500, -499),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_large_64bit_timestamps",
            group="edge",
            category="timestamps",
            title="64-bit nanosecond epoch timestamps without float precision loss",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [
                    _row("L1", "ns", 1_700_000_000_000_000_000, 1_700_000_000_000_000_005),
                    _row("L2", "ns", 9_000_000_000_000_000_000, 9_000_000_000_000_000_002),
                ],
                "right": [
                    _row("R1", "ns", 1_700_000_000_000_000_004, 1_700_000_000_000_000_010),
                    _row("R2", "ns", 1_700_000_000_000_000_005, 1_700_000_000_000_000_010),
                    _row("R3", "ns", 9_000_000_000_000_000_001, 9_000_000_000_000_000_003),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_min_overlap_exact_boundary",
            group="edge",
            category="min_overlap",
            title="Exact boundary overlap_len == min_overlap - 1 vs min_overlap",
            workload={
                "join_type": "INNER",
                "min_overlap": 7,
                "left": [
                    _row("L1", "g", 10, 30),
                    _row("L2", "g", 100, 107),
                ],
                "right": [
                    _row("R1", "g", 24, 50),   # overlap=6 (reject)
                    _row("R2", "g", 23, 50),   # overlap=7 (accept)
                    _row("R3", "g", 0, 16),    # overlap=6 (reject)
                    _row("R4", "g", 0, 17),    # overlap=7 (accept)
                    _row("R5", "g", 100, 107), # exact match overlap=7 (accept)
                    _row("R6", "g", 101, 107), # overlap=6 (reject)
                ],
            },
        ),
        CaseSpec(
            case_id="edge_min_overlap_single_unit_intervals",
            group="edge",
            category="min_overlap",
            title="Single-unit [k, k+1) intervals with min_overlap=1 and min_overlap=2 behavior",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "left": [_row("L1", "g", 5, 6), _row("L2", "g", 6, 7)],
                "right": [_row("R1", "g", 5, 6), _row("R2", "g", 4, 6), _row("R3", "g", 6, 8)],
            },
        ),
        CaseSpec(
            case_id="edge_semi_umbrella_nested_right",
            group="edge",
            category="umbrella_index",
            title="SEMI join with earlier umbrella right interval covering query past shorter later right interval",
            workload={
                "join_type": "SEMI",
                "min_overlap": 1,
                "left": [
                    _row("L_HIT_BY_UMBRELLA", "g", 500, 510, "hit"),
                    _row("L_MISS_AFTER_UMBRELLA", "g", 1000, 1010, "miss"),
                    _row("L_HIT_BY_SHORT", "g", 402, 404, "short"),
                ],
                "right": [
                    _row("R_UMBRELLA", "g", 0, 1000, "big"),
                    _row("R_SHORT_1", "g", 300, 305, "s1"),
                    _row("R_SHORT_2", "g", 400, 405, "s2"),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_anti_umbrella_nested_right",
            group="edge",
            category="umbrella_index",
            title="ANTI join must exclude left row covered by earlier umbrella right interval despite later short interval",
            workload={
                "join_type": "ANTI",
                "min_overlap": 5,
                "left": [
                    _row("L_COVERED", "g", 500, 510, "covered"),
                    _row("L_NOT_COVERED", "g", 996, 1010, "overlap-only-4"),
                    _row("L_OUTSIDE", "g", 1100, 1200, "outside"),
                ],
                "right": [
                    _row("R_UMBRELLA", "g", 0, 1000, "big"),
                    _row("R_SHORT", "g", 400, 410, "short"),
                ],
            },
        ),
        CaseSpec(
            case_id="edge_empty_left_table",
            group="edge",
            category="empty_tables",
            title="Empty left table with non-empty right table in LEFT join",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [],
                "right": [_row("R1", "g", 0, 10)],
            },
        ),
        CaseSpec(
            case_id="edge_empty_right_table_left_join",
            group="edge",
            category="empty_tables",
            title="Non-empty left table with empty right table in LEFT join",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [
                    _row("L2", None, 0, 10, "n"),
                    _row("L1", "a", 5, 15, "a"),
                ],
                "right": [],
            },
        ),
        CaseSpec(
            case_id="edge_empty_right_table_semi_anti",
            group="edge",
            category="empty_tables",
            title="Non-empty left table with empty right table in ANTI join",
            workload={
                "join_type": "ANTI",
                "min_overlap": 1,
                "left": [
                    _row("L2", None, 0, 10, "n"),
                    _row("L1", "a", 5, 15, "a"),
                    _row("L3", "a", 5, 5, "empty"),
                ],
                "right": [],
            },
        ),
        CaseSpec(
            case_id="edge_limit_zero",
            group="edge",
            category="limit",
            title="limit=0 returns empty rows while stats reflect full match counts and overlap",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "limit": 0,
                "left": [_row("L1", "g", 0, 10)],
                "right": [_row("R1", "g", 2, 8), _row("R2", "g", 5, 15)],
            },
        ),
        CaseSpec(
            case_id="edge_limit_exceeds_matches",
            group="edge",
            category="limit",
            title="limit larger than total_output_rows returns all rows cleanly",
            workload={
                "join_type": "INNER",
                "min_overlap": 1,
                "limit": 50,
                "left": [_row("L1", "g", 0, 10)],
                "right": [_row("R1", "g", 0, 5), _row("R2", "g", 5, 10)],
            },
        ),
        CaseSpec(
            case_id="edge_payload_preservation_and_aliasing",
            group="edge",
            category="payload",
            title="Nested dict/list payloads and omitted payload keys preserved without aliasing",
            workload={
                "join_type": "LEFT",
                "min_overlap": 1,
                "left": [
                    {"id": "L1", "group_key": "g", "start": 0, "end": 10, "payload": {"tags": [1, 2], "ok": True}},
                    {"id": "L2", "group_key": "g", "start": 20, "end": 30},
                ],
                "right": [
                    {"id": "R1", "group_key": "g", "start": 5, "end": 15, "payload": [None, False, 0]},
                ],
            },
        ),
        CaseSpec(
            case_id="edge_generator_mode_contract",
            group="edge",
            category="generator",
            title="Deterministic generator-mode workload with skew, umbrellas, NULLs, and empty intervals",
            workload={
                "join_type": "LEFT",
                "min_overlap": 5,
                "limit": 25,
                "generator": {
                    "seed": 2265877,
                    "left_count": 120,
                    "right_count": 120,
                    "groups": 5,
                    "hot_group_ratio": 0.6,
                    "domain_size": 500,
                    "base_offset": -100,
                    "min_len": 2,
                    "max_len": 40,
                    "umbrella_ratio": 0.1,
                    "null_group_ratio": 0.1,
                    "empty_interval_ratio": 0.1,
                },
            },
        ),
        # =====================================================================
        # LEGACY CASES (6 total — all small correctness cases passing on starter)
        # =====================================================================
        CaseSpec(
            case_id="legacy_small_inner_basic",
            group="legacy",
            category="legacy",
            title="Small baseline INNER join across two groups",
            workload={
                "join_type": "INNER",
                "left": [
                    _row("L1", "g1", 0, 10, "a"),
                    _row("L2", "g1", 20, 30, "b"),
                    _row("L3", "g2", 5, 15, "c"),
                ],
                "right": [
                    _row("R1", "g1", 5, 25, "x"),
                    _row("R2", "g2", 10, 20, "y"),
                ],
            },
        ),
        CaseSpec(
            case_id="legacy_small_left_basic",
            group="legacy",
            category="legacy",
            title="Small baseline LEFT join with one unmatched left row",
            workload={
                "join_type": "LEFT",
                "left": [
                    _row("L1", "g1", 0, 10, "a"),
                    _row("L2", "g1", 50, 60, "b"),
                ],
                "right": [_row("R1", "g1", 2, 8, "x")],
            },
        ),
        CaseSpec(
            case_id="legacy_small_semi_basic",
            group="legacy",
            category="legacy",
            title="Small baseline SEMI join (non-umbrella)",
            workload={
                "join_type": "SEMI",
                "left": [
                    _row("L1", "g1", 0, 10, "a"),
                    _row("L2", "g1", 20, 30, "b"),
                    _row("L3", "g1", 40, 50, "c"),
                ],
                "right": [
                    _row("R1", "g1", 5, 12, "x"),
                    _row("R2", "g1", 42, 48, "y"),
                ],
            },
        ),
        CaseSpec(
            case_id="legacy_small_anti_basic",
            group="legacy",
            category="legacy",
            title="Small baseline ANTI join (non-umbrella)",
            workload={
                "join_type": "ANTI",
                "left": [
                    _row("L1", "g1", 0, 10, "a"),
                    _row("L2", "g1", 20, 30, "b"),
                    _row("L3", "g1", 40, 50, "c"),
                ],
                "right": [
                    _row("R1", "g1", 5, 12, "x"),
                    _row("R2", "g1", 42, 48, "y"),
                ],
            },
        ),
        CaseSpec(
            case_id="legacy_small_min_overlap",
            group="legacy",
            category="legacy",
            title="Small baseline INNER join with min_overlap=5",
            workload={
                "join_type": "INNER",
                "min_overlap": 5,
                "left": [_row("L1", "g1", 0, 10), _row("L2", "g1", 10, 20)],
                "right": [_row("R1", "g1", 6, 15), _row("R2", "g1", 0, 15)],
            },
        ),
        CaseSpec(
            case_id="legacy_small_limit",
            group="legacy",
            category="legacy",
            title="Small baseline INNER join with limit=2",
            workload={
                "join_type": "INNER",
                "limit": 2,
                "left": [_row("L1", "g1", 0, 20), _row("L2", "g1", 0, 20)],
                "right": [_row("R1", "g1", 5, 15), _row("R2", "g1", 10, 25)],
            },
        ),
    ]
    return cases
