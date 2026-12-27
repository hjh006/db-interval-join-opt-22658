from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import engine

STARTER_DIR = Path(__file__).resolve().parent


def _oracle_run(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Independent O(N * M) nested-loop reference oracle matching the baseline contract."""
    join_type = workload.get("join_type", "INNER")
    min_overlap = workload.get("min_overlap", 1)
    limit = workload.get("limit", None)
    if "left" in workload and "right" in workload:
        left = workload["left"]
        right = workload["right"]
    else:
        left, right = engine.generate_tables(workload["generator"])

    rows: List[Dict[str, Any]] = []
    total_overlap = 0

    if join_type in ("INNER", "LEFT"):
        for l_row in left:
            lg = l_row["group_key"]
            ls = l_row["start"]
            le = l_row["end"]
            lid = l_row["id"]
            lp = l_row.get("payload", None)
            matched = False
            if lg is not None and ls < le:
                for r_row in right:
                    if r_row["group_key"] != lg:
                        continue
                    rs = r_row["start"]
                    re = r_row["end"]
                    if rs >= re:
                        continue
                    if ls < re and rs < le:
                        os_ = max(ls, rs)
                        oe_ = min(le, re)
                        ol = oe_ - os_
                        if ol >= min_overlap:
                            matched = True
                            total_overlap += ol
                            rows.append(
                                {
                                    "group_key": lg,
                                    "left_id": lid,
                                    "right_id": r_row["id"],
                                    "overlap_start": os_,
                                    "overlap_end": oe_,
                                    "overlap_len": ol,
                                    "left_payload": copy.deepcopy(lp),
                                    "right_payload": copy.deepcopy(r_row.get("payload", None)),
                                }
                            )
            if join_type == "LEFT" and not matched:
                rows.append(
                    {
                        "group_key": lg,
                        "left_id": lid,
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy.deepcopy(lp),
                        "right_payload": None,
                    }
                )
        rows.sort(
            key=lambda r: (
                r["group_key"] is None,
                r["group_key"] or "",
                r["left_id"],
                r["right_id"] is None,
                r["right_id"] or "",
            )
        )
    else:
        want_match = join_type == "SEMI"
        for l_row in left:
            lg = l_row["group_key"]
            ls = l_row["start"]
            le = l_row["end"]
            matched = False
            if lg is not None and ls < le:
                for r_row in right:
                    if r_row["group_key"] != lg:
                        continue
                    rs = r_row["start"]
                    re = r_row["end"]
                    if rs >= re:
                        continue
                    if ls < re and rs < le:
                        if min(le, re) - max(ls, rs) >= min_overlap:
                            matched = True
                            break
            if matched == want_match:
                rows.append(
                    {
                        "group_key": lg,
                        "left_id": l_row["id"],
                        "left_payload": copy.deepcopy(l_row.get("payload", None)),
                    }
                )
        rows.sort(key=lambda r: (r["group_key"] is None, r["group_key"] or "", r["left_id"]))

    total_output_rows = len(rows)
    returned = rows[:limit] if limit is not None else rows
    return {
        "join_type": join_type,
        "min_overlap": min_overlap,
        "limit": limit,
        "stats": {
            "left_input_rows": len(left),
            "right_input_rows": len(right),
            "total_output_rows": total_output_rows,
            "returned_rows": len(returned),
            "total_overlap": total_overlap,
        },
        "rows": returned,
    }


def _baseline_timed_run(workload: Dict[str, Any]) -> Tuple[Dict[str, Any], float]:
    t0 = time.perf_counter()
    res = _oracle_run(workload)
    return res, (time.perf_counter() - t0) * 1000.0


def _ref_generate_tables(spec: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Reference SplitMix64 generator matching starter/engine.py exactly."""
    mask64 = (1 << 64) - 1
    state = int(spec.get("seed", 22658)) & mask64

    def next_u64() -> int:
        nonlocal state
        state = (state + 0x9E3779B97F4A7C15) & mask64
        z = state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & mask64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & mask64
        return (z ^ (z >> 31)) & mask64

    def next_float() -> float:
        return (next_u64() >> 11) * (1.0 / (1 << 53))

    def randint(lo: int, hi: int) -> int:
        return lo + (next_u64() % (hi - lo + 1))

    left_count = int(spec.get("left_count", 1000))
    right_count = int(spec.get("right_count", 1000))
    groups = int(spec.get("groups", 10))
    hot_group_ratio = float(spec.get("hot_group_ratio", 0.0))
    domain_size = int(spec.get("domain_size", 100000))
    base_offset = int(spec.get("base_offset", 0))
    min_len = int(spec.get("min_len", 1))
    max_len = int(spec.get("max_len", 50))
    umbrella_ratio = float(spec.get("umbrella_ratio", 0.0))
    umbrella_min_len = int(spec.get("umbrella_min_len", max(1, domain_size // 4)))
    umbrella_max_len = int(spec.get("umbrella_max_len", max(umbrella_min_len, domain_size // 2)))
    null_group_ratio = float(spec.get("null_group_ratio", 0.0))
    empty_interval_ratio = float(spec.get("empty_interval_ratio", 0.0))

    def build_side(prefix: str, count: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for idx in range(count):
            if null_group_ratio > 0.0 and next_float() < null_group_ratio:
                gkey: Optional[str] = None
            elif groups == 1 or (hot_group_ratio > 0.0 and next_float() < hot_group_ratio):
                gkey = "g0"
            else:
                g_idx = randint(1, groups - 1) if hot_group_ratio > 0.0 and groups > 1 else randint(0, groups - 1)
                gkey = f"g{g_idx}"
            start = base_offset + randint(0, domain_size - 1)
            if empty_interval_ratio > 0.0 and next_float() < empty_interval_ratio:
                end = start - randint(0, 5)
            elif umbrella_ratio > 0.0 and next_float() < umbrella_ratio:
                end = start + randint(umbrella_min_len, umbrella_max_len)
            else:
                end = start + randint(min_len, max_len)
            out.append({"id": f"{prefix}{idx:06d}", "group_key": gkey, "start": start, "end": end, "payload": idx % 17})
        return out

    return build_side("L", left_count), build_side("R", right_count)


class TestOptimizedIntervalJoin(unittest.TestCase):
    def _assert_matches_oracle(self, workload: Dict[str, Any]) -> Dict[str, Any]:
        snapshot = copy.deepcopy(workload)
        got = engine.run(workload)
        self.assertEqual(workload, snapshot, "engine.run mutated input workload")
        expected = _oracle_run(snapshot)
        self.assertEqual(got, expected)
        return got

    def test_empty_tables(self) -> None:
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            self._assert_matches_oracle({"join_type": jt, "left": [], "right": []})
            self._assert_matches_oracle(
                {
                    "join_type": jt,
                    "left": [{"id": "L1", "group_key": "g1", "start": 0, "end": 10}],
                    "right": [],
                }
            )
            self._assert_matches_oracle(
                {
                    "join_type": jt,
                    "left": [],
                    "right": [{"id": "R1", "group_key": "g1", "start": 0, "end": 10}],
                }
            )

    def test_empty_string_group_and_null_ordering(self) -> None:
        workload = {
            "left": [
                {"id": "L1", "group_key": None, "start": 0, "end": 10, "payload": "null"},
                {"id": "L2", "group_key": "", "start": 0, "end": 10, "payload": "empty"},
                {"id": "L3", "group_key": "a", "start": 0, "end": 10, "payload": "a"},
                {"id": "L4", "group_key": "0", "start": 0, "end": 10, "payload": "zero"},
                {"id": "L5", "group_key": "", "start": 100, "end": 110, "payload": "empty-miss"},
            ],
            "right": [
                {"id": "R1", "group_key": None, "start": 0, "end": 10, "payload": "null-r"},
                {"id": "R2", "group_key": "", "start": 5, "end": 15, "payload": "empty-r"},
                {"id": "R3", "group_key": "a", "start": 0, "end": 5, "payload": "a-r"},
            ],
        }
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            for lim in (None, 0, 1, 2, 10):
                self._assert_matches_oracle({**workload, "join_type": jt, "limit": lim})

    def test_extreme_integer_bounds_and_min_overlap_edges(self) -> None:
        base_ns = 1_700_000_000_000_000_000
        huge = 1 << 120
        workload = {
            "left": [
                {"id": "A", "group_key": "ns", "start": base_ns, "end": base_ns + 10},
                {"id": "B", "group_key": "neg", "start": -100, "end": -50},
                {"id": "C", "group_key": "huge", "start": -huge, "end": huge},
                {"id": "D", "group_key": "neg", "start": -60, "end": -60},
                {"id": "E", "group_key": "neg", "start": -50, "end": -60},
            ],
            "right": [
                {"id": "A", "group_key": "ns", "start": base_ns + 3, "end": base_ns + 15},
                {"id": "B", "group_key": "ns", "start": base_ns + 10, "end": base_ns + 20},
                {"id": "C", "group_key": "neg", "start": -55, "end": -40},
                {"id": "D", "group_key": "neg", "start": -110, "end": -95},
                {"id": "E", "group_key": "huge", "start": huge - 7, "end": huge + 100},
            ],
        }
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            for min_ov in (1, 5, 6, 7, 8, 10):
                self._assert_matches_oracle({**workload, "join_type": jt, "min_overlap": min_ov})

    def test_equal_starts_ends_and_shared_ids_and_short_right_group(self) -> None:
        workload = {
            "left": [
                {"id": "X1", "group_key": "g", "start": 10, "end": 20, "payload": {"k": [1, 2]}},
                {"id": "X2", "group_key": "g", "start": 10, "end": 20, "payload": [3, 4]},
                {"id": "X3", "group_key": "g", "start": 10, "end": 12, "payload": None},
                {"id": "X4", "group_key": "g", "start": 10, "end": 10},
                {"id": "X5", "group_key": "short_only", "start": 0, "end": 100},
            ],
            "right": [
                {"id": "X1", "group_key": "g", "start": 10, "end": 20, "payload": {"r": True}},
                {"id": "X2", "group_key": "g", "start": 10, "end": 15, "payload": "s"},
                {"id": "X3", "group_key": "g", "start": 15, "end": 20, "payload": 3.5},
                {"id": "X4", "group_key": "short_only", "start": 10, "end": 13},
            ],
        }
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            for min_ov in (1, 4, 5, 6, 10, 11):
                self._assert_matches_oracle({**workload, "join_type": jt, "min_overlap": min_ov})

    def test_payload_deepcopy_and_non_aliasing(self) -> None:
        lp = {"nested": [1, 2, {"a": "b"}]}
        rp = [{"x": 10}]
        workload = {
            "join_type": "INNER",
            "left": [
                {"id": "L1", "group_key": "g1", "start": 0, "end": 10, "payload": lp},
                {"id": "L2", "group_key": "g1", "start": 0, "end": 10, "payload": lp},
            ],
            "right": [
                {"id": "R1", "group_key": "g1", "start": 2, "end": 8, "payload": rp},
                {"id": "R2", "group_key": "g1", "start": 2, "end": 8, "payload": rp},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(len(res["rows"]), 4)
        res["rows"][0]["left_payload"]["nested"].append(999)
        res["rows"][0]["right_payload"][0]["x"] = -1
        self.assertEqual(lp, {"nested": [1, 2, {"a": "b"}]})
        self.assertEqual(rp, [{"x": 10}])
        self.assertEqual(res["rows"][1]["left_payload"], {"nested": [1, 2, {"a": "b"}]})
        self.assertEqual(res["rows"][2]["right_payload"], [{"x": 10}])

    def test_validation_errors(self) -> None:
        good_row = {"id": "1", "group_key": "g", "start": 0, "end": 10}
        invalid_cases: List[Any] = [
            "not-a-dict",
            {},
            {"join_type": "OUTER", "left": [], "right": []},
            {"join_type": 123, "left": [], "right": []},
            {"min_overlap": 0, "left": [], "right": []},
            {"min_overlap": -1, "left": [], "right": []},
            {"min_overlap": True, "left": [], "right": []},
            {"min_overlap": 1.0, "left": [], "right": []},
            {"limit": -1, "left": [], "right": []},
            {"limit": False, "left": [], "right": []},
            {"limit": 1.5, "left": [], "right": []},
            {"left": []},
            {"right": []},
            {"left": "bad", "right": []},
            {"left": [], "right": {}},
            {"generator": "bad"},
            {"left": ["not-dict"], "right": []},
            {"left": [], "right": ["not-dict"]},
            {"left": [{"group_key": "g", "start": 0, "end": 1}], "right": []},
            {"left": [{"id": 1, "group_key": "g", "start": 0, "end": 1}], "right": []},
            {"left": [{"id": "1", "start": 0, "end": 1}], "right": []},
            {"left": [{"id": "1", "group_key": 7, "start": 0, "end": 1}], "right": []},
            {"left": [{"id": "1", "group_key": "g", "start": True, "end": 2}], "right": []},
            {"left": [{"id": "1", "group_key": "g", "start": 0, "end": False}], "right": []},
            {"left": [{"id": "1", "group_key": "g", "start": 0.0, "end": 2}], "right": []},
            {"left": [good_row], "right": [{"id": "2", "group_key": 5, "start": 0, "end": 2}]},
            {"left": [good_row], "right": [{"id": "2", "start": 0, "end": 2}]},
            {"left": [good_row], "right": [{"id": "2", "group_key": "g", "start": "0", "end": 2}]},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    engine.run(case)

    def test_generator_bit_exactness(self) -> None:
        specs = [
            {"seed": 22658, "left_count": 50, "right_count": 60, "groups": 5},
            {
                "seed": 999,
                "left_count": 80,
                "right_count": 70,
                "groups": 1,
                "hot_group_ratio": 0.9,
                "domain_size": 1000,
                "base_offset": -500,
                "umbrella_ratio": 0.25,
                "null_group_ratio": 0.1,
                "empty_interval_ratio": 0.15,
            },
        ]
        for spec in specs:
            self.assertEqual(engine.generate_tables(spec), _ref_generate_tables(spec))

    def test_randomized_differential_against_oracle(self) -> None:
        for seed in range(1, 21):
            gen_spec = {
                "seed": 22658 + seed * 131,
                "left_count": 35 + (seed % 4) * 20,
                "right_count": 30 + (seed % 5) * 18,
                "groups": [1, 2, 4, 8][seed % 4],
                "hot_group_ratio": [0.0, 0.5, 0.85, 1.0][seed % 4],
                "domain_size": [20, 60, 200, 1000][seed % 4],
                "base_offset": [-500, 0, 1_700_000_000_000_000_000][seed % 3],
                "min_len": 1,
                "max_len": [5, 12, 30][seed % 3],
                "umbrella_ratio": [0.0, 0.1, 0.35][seed % 3],
                "null_group_ratio": [0.0, 0.12][seed % 2],
                "empty_interval_ratio": [0.0, 0.15][seed % 2],
            }
            left, right = engine.generate_tables(gen_spec)
            for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
                min_ov = [1, 2, 5, 15][seed % 4]
                lim = [None, 0, 1, 7, 50][seed % 5]
                self._assert_matches_oracle(
                    {
                        "join_type": jt,
                        "min_overlap": min_ov,
                        "limit": lim,
                        "left": left,
                        "right": right,
                    }
                )

    def test_dense_limit_fenwick_and_topk_exactness(self) -> None:
        # 300 x 300 overlapping umbrellas -> 90,000 raw matches (> 50,000 abort threshold!)
        left = [
            {"id": f"L{i:04d}", "group_key": "g0", "start": i % 5, "end": 500 + (i % 13), "payload": {"i": i}}
            for i in range(300)
        ]
        # Add degenerate, non-matching, empty-string group, and NULL group rows
        left.extend(
            [
                {"id": "L0000_degenerate", "group_key": "g0", "start": 10, "end": 10, "payload": "deg"},
                {"id": "L0000_miss", "group_key": "g0", "start": 900, "end": 950, "payload": "miss"},
                {"id": "L_empty_grp", "group_key": "", "start": 0, "end": 50, "payload": "e"},
                {"id": "L_null_grp", "group_key": None, "start": 0, "end": 50, "payload": "n"},
            ]
        )
        right = [
            {"id": f"R{j:04d}", "group_key": "g0", "start": j % 7, "end": 490 + (j % 17), "payload": j}
            for j in range(300)
        ]
        for jt in ("INNER", "LEFT"):
            for lim in (0, 1, 5, 25):
                # Compute expected analytically in O(N + M) for the dense block without O(N*M) dict bloat
                got = engine.run({"join_type": jt, "min_overlap": 4, "limit": lim, "left": left, "right": right})
                # Independently verify stats using exact math on the 300x300 block
                exp_matches = 0
                exp_ov = 0
                for l in left:
                    if l["group_key"] != "g0" or l["end"] - l["start"] < 4:
                        continue
                    ls, le = l["start"], l["end"]
                    for r in right:
                        rs, re = r["start"], r["end"]
                        ol = min(le, re) - max(ls, rs)
                        if ol >= 4:
                            exp_matches += 1
                            exp_ov += ol
                exp_total = exp_matches + (3 if jt == "LEFT" else 0)  # deg, miss, L_empty_grp, L_null_grp -> 4!
                if jt == "LEFT":
                    exp_total = exp_matches + 4
                self.assertEqual(got["stats"]["total_output_rows"], exp_total)
                self.assertEqual(got["stats"]["total_overlap"], exp_ov)
                self.assertEqual(got["stats"]["returned_rows"], min(lim, exp_total))
                # Verify first rows are canonically ordered and exact
                if jt == "LEFT" and lim >= 1:
                    self.assertEqual(got["rows"][0]["group_key"], "")
                    self.assertEqual(got["rows"][0]["left_id"], "L_empty_grp")
                    self.assertIsNone(got["rows"][0]["right_id"])
                if jt == "INNER" and lim >= 1:
                    self.assertEqual(got["rows"][0]["group_key"], "g0")
                    self.assertEqual(got["rows"][0]["left_id"], "L0000")
                    self.assertEqual(got["rows"][0]["right_id"], "R0000")

        # Also test direct Fenwick-vs-sweep agreement on varied multi-group workload with limit=0 and limit=10
        left2, right2 = engine.generate_tables(
            {
                "seed": 7777,
                "left_count": 300,
                "right_count": 300,
                "groups": 1,
                "domain_size": 100,
                "umbrella_ratio": 0.9,
                "null_group_ratio": 0.05,
                "empty_interval_ratio": 0.05,
            }
        )
        for jt in ("INNER", "LEFT"):
            full = engine.run({"join_type": jt, "min_overlap": 10, "limit": None, "left": left2, "right": right2})
            for lim in (0, 1, 17, 100):
                trunc = engine.run({"join_type": jt, "min_overlap": 10, "limit": lim, "left": left2, "right": right2})
                self.assertEqual(trunc["stats"]["total_output_rows"], full["stats"]["total_output_rows"])
                self.assertEqual(trunc["stats"]["total_overlap"], full["stats"]["total_overlap"])
                self.assertEqual(trunc["stats"]["returned_rows"], min(lim, full["stats"]["total_output_rows"]))
                self.assertEqual(trunc["rows"], full["rows"][:lim])

    def test_dense_limit_with_sparse_early_left_rows(self) -> None:
        # Ensure L0000_miss (no match), L0000_deg (degenerate), and L0001 (matches) order properly on abort path.
        left = [
            {"id": "L0000", "group_key": "g0", "start": 2000, "end": 2010, "payload": "no-match"},
            {"id": "L0001", "group_key": "g0", "start": 10, "end": 10, "payload": "deg"},
        ]
        left.extend(
            {"id": f"L{i:04d}", "group_key": "g0", "start": 0, "end": 100, "payload": i}
            for i in range(2, 260)
        )
        right = [
            {"id": f"R{j:04d}", "group_key": "g0", "start": 0, "end": 100, "payload": j}
            for j in range(260)
        ]
        # 258 * 260 = 67,080 matches > 50,000 threshold
        res_left = engine.run({"join_type": "LEFT", "min_overlap": 50, "limit": 5, "left": left, "right": right})
        self.assertEqual(res_left["stats"]["total_output_rows"], 258 * 260 + 2)
        self.assertEqual(res_left["stats"]["total_overlap"], 258 * 260 * 100)
        self.assertEqual(
            [(r["left_id"], r["right_id"], r["overlap_len"]) for r in res_left["rows"]],
            [
                ("L0000", None, 0),
                ("L0001", None, 0),
                ("L0002", "R0000", 100),
                ("L0002", "R0001", 100),
                ("L0002", "R0002", 100),
            ],
        )

    def test_dict_tombstone_adversarial_sweep(self) -> None:
        # 3,000 short right intervals expire at t=1 while 1 umbrella stays active for 3,000 left rows.
        right = [{"id": f"Rs{i:04d}", "group_key": "g0", "start": 0, "end": 1} for i in range(3000)]
        right.append({"id": "Rumb", "group_key": "g0", "start": 0, "end": 10000})
        left = [{"id": f"L{i:04d}", "group_key": "g0", "start": 2 + i, "end": 4 + i} for i in range(3000)]
        t0 = time.perf_counter()
        res = engine.run({"join_type": "INNER", "min_overlap": 1, "left": left, "right": right})
        ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(res["stats"]["total_output_rows"], 3000)
        self.assertEqual(res["stats"]["total_overlap"], 6000)
        self.assertLess(ms, 200.0)

    def test_cli_matches_run_and_does_not_modify_file(self) -> None:
        sample_path = STARTER_DIR / "sample.json"
        raw_before = sample_path.read_text(encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(STARTER_DIR / "engine.py"), str(sample_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(sample_path.read_text(encoding="utf-8"), raw_before)
        self.assertEqual(json.loads(proc.stdout), engine.run(json.loads(raw_before)))

        bad = subprocess.run(
            [sys.executable, str(STARTER_DIR / "engine.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 2)


def run_benchmarks() -> None:
    cases = [
        (
            "multi_group_inner",
            {
                "join_type": "INNER",
                "min_overlap": 1,
                "generator": {
                    "seed": 101,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 40,
                    "domain_size": 100000,
                    "min_len": 1,
                    "max_len": 80,
                },
            },
        ),
        (
            "hot_group_skew_left",
            {
                "join_type": "LEFT",
                "min_overlap": 3,
                "generator": {
                    "seed": 202,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 20,
                    "hot_group_ratio": 0.9,
                    "domain_size": 200000,
                    "min_len": 1,
                    "max_len": 60,
                    "null_group_ratio": 0.03,
                    "empty_interval_ratio": 0.05,
                },
            },
        ),
        (
            "umbrella_min_overlap_inner",
            {
                "join_type": "INNER",
                "min_overlap": 40,
                "generator": {
                    "seed": 303,
                    "left_count": 4800,
                    "right_count": 4800,
                    "groups": 1,
                    "domain_size": 500000,
                    "min_len": 1,
                    "max_len": 45,
                    "umbrella_ratio": 0.02,
                    "umbrella_min_len": 20000,
                    "umbrella_max_len": 80000,
                },
            },
        ),
        (
            "dense_umbrella_semi",
            {
                "join_type": "SEMI",
                "min_overlap": 5,
                "generator": {
                    "seed": 404,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 1,
                    "domain_size": 100000,
                    "min_len": 10,
                    "max_len": 40,
                    "umbrella_ratio": 0.25,
                    "umbrella_min_len": 30000,
                    "umbrella_max_len": 60000,
                    "empty_interval_ratio": 0.03,
                },
            },
        ),
        (
            "dense_umbrella_anti",
            {
                "join_type": "ANTI",
                "min_overlap": 5,
                "generator": {
                    "seed": 505,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 1,
                    "domain_size": 100000,
                    "min_len": 10,
                    "max_len": 40,
                    "umbrella_ratio": 0.25,
                    "umbrella_min_len": 30000,
                    "umbrella_max_len": 60000,
                    "null_group_ratio": 0.05,
                    "empty_interval_ratio": 0.03,
                },
            },
        ),
        (
            "dense_umbrella_inner_limit0",
            {
                "join_type": "INNER",
                "min_overlap": 5,
                "limit": 0,
                "generator": {
                    "seed": 606,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 1,
                    "domain_size": 100000,
                    "min_len": 10,
                    "max_len": 40,
                    "umbrella_ratio": 0.25,
                    "umbrella_min_len": 30000,
                    "umbrella_max_len": 60000,
                },
            },
        ),
        (
            "dense_umbrella_left_limit25",
            {
                "join_type": "LEFT",
                "min_overlap": 5,
                "limit": 25,
                "generator": {
                    "seed": 707,
                    "left_count": 5000,
                    "right_count": 5000,
                    "groups": 1,
                    "domain_size": 100000,
                    "min_len": 10,
                    "max_len": 40,
                    "umbrella_ratio": 0.25,
                    "umbrella_min_len": 30000,
                    "umbrella_max_len": 60000,
                },
            },
        ),
    ]

    # Pre-materialize inputs so timings measure engine.run() strictly (and compare with baseline for non-millions cases)
    print(f"{'Case':<30} {'Base(ms)':>10} {'Opt(ms)':>10} {'Speedup':>10} {'OutRows':>10}")
    print("-" * 74)
    for name, wl in cases:
        left, right = engine.generate_tables(wl["generator"])
        mat_wl: Dict[str, Any] = {
            "join_type": wl["join_type"],
            "min_overlap": wl["min_overlap"],
            "left": left,
            "right": right,
        }
        if "limit" in wl:
            mat_wl["limit"] = wl["limit"]

        t0 = time.perf_counter()
        opt_res = engine.run(mat_wl)
        opt_ms = (time.perf_counter() - t0) * 1000.0

        if name in ("dense_umbrella_inner_limit0", "dense_umbrella_left_limit25"):
            print(f"{name:<30} {'(skipped)':>10} {opt_ms:>10.2f} {'N/A':>10} {opt_res['stats']['total_output_rows']:>10}")
            continue

        base_res, base_ms = _baseline_timed_run(mat_wl)
        assert opt_res == base_res, f"Mismatch on benchmark {name}!"
        speedup = base_ms / opt_ms if opt_ms > 0 else float("inf")
        print(f"{name:<30} {base_ms:>10.2f} {opt_ms:>10.2f} {speedup:>9.1f}x {opt_res['stats']['total_output_rows']:>10}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--bench":
        run_benchmarks()
    else:
        unittest.main()
