from __future__ import annotations

import copy
import time
import unittest
from typing import Any, Dict, List, Optional

import engine


def _bruteforce_ref(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Independent brute-force specification check used only inside tests."""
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
            lg, ls, le = l_row["group_key"], l_row["start"], l_row["end"]
            matched = False
            if lg is not None and ls < le:
                for r_row in right:
                    if r_row["group_key"] != lg or r_row["start"] >= r_row["end"]:
                        continue
                    ov_s = max(ls, r_row["start"])
                    ov_e = min(le, r_row["end"])
                    if ov_e - ov_s >= min_overlap:
                        matched = True
                        total_overlap += ov_e - ov_s
                        rows.append(
                            {
                                "group_key": lg,
                                "left_id": l_row["id"],
                                "right_id": r_row["id"],
                                "overlap_start": ov_s,
                                "overlap_end": ov_e,
                                "overlap_len": ov_e - ov_s,
                                "left_payload": copy.deepcopy(l_row.get("payload", None)),
                                "right_payload": copy.deepcopy(r_row.get("payload", None)),
                            }
                        )
            if join_type == "LEFT" and not matched:
                rows.append(
                    {
                        "group_key": lg,
                        "left_id": l_row["id"],
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy.deepcopy(l_row.get("payload", None)),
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
        want = join_type == "SEMI"
        for l_row in left:
            lg, ls, le = l_row["group_key"], l_row["start"], l_row["end"]
            matched = False
            if lg is not None and ls < le:
                for r_row in right:
                    if r_row["group_key"] != lg or r_row["start"] >= r_row["end"]:
                        continue
                    if min(le, r_row["end"]) - max(ls, r_row["start"]) >= min_overlap:
                        matched = True
                        break
            if matched == want:
                rows.append(
                    {
                        "group_key": lg,
                        "left_id": l_row["id"],
                        "left_payload": copy.deepcopy(l_row.get("payload", None)),
                    }
                )
        rows.sort(key=lambda r: (r["group_key"] is None, r["group_key"] or "", r["left_id"]))

    total_rows = len(rows)
    returned = rows[:limit] if limit is not None else rows
    return {
        "join_type": join_type,
        "min_overlap": min_overlap,
        "limit": limit,
        "stats": {
            "left_input_rows": len(left),
            "right_input_rows": len(right),
            "total_output_rows": total_rows,
            "returned_rows": len(returned),
            "total_overlap": total_overlap,
        },
        "rows": returned,
    }


class TestOptimizedIntervalJoin(unittest.TestCase):
    def test_01_half_open_touching_boundaries_all_modes(self) -> None:
        base = {
            "left": [{"id": "L1", "group_key": "g", "start": 0, "end": 5}, {"id": "L2", "group_key": "g", "start": 5, "end": 10}],
            "right": [{"id": "R1", "group_key": "g", "start": 5, "end": 5}, {"id": "R2", "group_key": "g", "start": 10, "end": 15}, {"id": "R3", "group_key": "g", "start": -5, "end": 0}],
        }
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            wl = {**base, "join_type": jt}
            self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_02_equal_starts_ends_and_duplicates(self) -> None:
        wl = {
            "join_type": "INNER",
            "left": [
                {"id": "L1", "group_key": "g", "start": 10, "end": 30},
                {"id": "L2", "group_key": "g", "start": 10, "end": 30},
                {"id": "L3", "group_key": "g", "start": 10, "end": 15},
            ],
            "right": [
                {"id": "R1", "group_key": "g", "start": 10, "end": 30},
                {"id": "R2", "group_key": "g", "start": 10, "end": 20},
                {"id": "R3", "group_key": "g", "start": 15, "end": 30},
            ],
        }
        self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_03_null_group_vs_empty_string_group(self) -> None:
        wl = {
            "join_type": "LEFT",
            "left": [
                {"id": "L1", "group_key": None, "start": 0, "end": 10, "payload": "n"},
                {"id": "L2", "group_key": "", "start": 0, "end": 10, "payload": "e"},
                {"id": "L3", "group_key": "a", "start": 0, "end": 10, "payload": "a"},
            ],
            "right": [
                {"id": "R1", "group_key": None, "start": 0, "end": 10, "payload": "rn"},
                {"id": "R2", "group_key": "", "start": 4, "end": 12, "payload": "re"},
            ],
        }
        res = engine.run(wl)
        self.assertEqual(res, _bruteforce_ref(wl))
        # Empty string sorts before "a", NULL sorts last
        self.assertEqual([r["group_key"] for r in res["rows"]], ["", "a", None])
        self.assertEqual(res["rows"][0]["right_id"], "R2")
        self.assertIsNone(res["rows"][2]["right_id"])

    def test_04_degenerate_zero_and_inverted_intervals(self) -> None:
        wl = {
            "join_type": "LEFT",
            "left": [
                {"id": "L1", "group_key": "g", "start": 5, "end": 5},
                {"id": "L2", "group_key": "g", "start": 10, "end": 2},
                {"id": "L3", "group_key": "g", "start": 0, "end": 10},
            ],
            "right": [
                {"id": "R1", "group_key": "g", "start": 5, "end": 5},
                {"id": "R2", "group_key": "g", "start": 8, "end": 1},
            ],
        }
        self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_05_min_overlap_exact_shrunk_boundary(self) -> None:
        wl = {
            "join_type": "LEFT",
            "min_overlap": 10,
            "left": [
                {"id": "L1", "group_key": "g", "start": 0, "end": 20},
                {"id": "L2", "group_key": "g", "start": 0, "end": 9},
                {"id": "L3", "group_key": "g", "start": 100, "end": 120},
            ],
            "right": [
                {"id": "R1", "group_key": "g", "start": 11, "end": 40},  # ov=9 -> miss
                {"id": "R2", "group_key": "g", "start": 10, "end": 40},  # ov=10 -> hit
                {"id": "R3", "group_key": "g", "start": 111, "end": 150},  # ov=9 -> miss
            ],
        }
        self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_06_semi_umbrella_nested_right_prefix_max(self) -> None:
        """Directly validates prefix-max augmentation in SEMI binary search."""
        wl = {
            "join_type": "SEMI",
            "min_overlap": 1,
            "left": [
                {"id": "L_UMBRELLA_HIT", "group_key": "g", "start": 500, "end": 510},
                {"id": "L_MISS", "group_key": "g", "start": 1000, "end": 1020},
            ],
            "right": [
                {"id": "R_UMBRELLA", "group_key": "g", "start": 0, "end": 1000},
                {"id": "R_SHORT_LATER", "group_key": "g", "start": 400, "end": 405},
            ],
        }
        res = engine.run(wl)
        self.assertEqual(res, _bruteforce_ref(wl))
        self.assertEqual([r["left_id"] for r in res["rows"]], ["L_UMBRELLA_HIT"])

    def test_07_anti_umbrella_nested_right_with_min_overlap(self) -> None:
        """Directly validates prefix-max augmentation in ANTI binary search with min_overlap."""
        wl = {
            "join_type": "ANTI",
            "min_overlap": 5,
            "left": [
                {"id": "L_COVERED", "group_key": "g", "start": 500, "end": 510},
                {"id": "L_TOO_THIN", "group_key": "g", "start": 996, "end": 1010},
                {"id": "L_OUTSIDE", "group_key": "g", "start": 1200, "end": 1300},
            ],
            "right": [
                {"id": "R_UMBRELLA", "group_key": "g", "start": 0, "end": 1000},
                {"id": "R_SHORT_LATER", "group_key": "g", "start": 400, "end": 410},
            ],
        }
        res = engine.run(wl)
        self.assertEqual(res, _bruteforce_ref(wl))
        self.assertEqual([r["left_id"] for r in res["rows"]], ["L_OUTSIDE", "L_TOO_THIN"])

    def test_08_negative_and_64bit_timestamps(self) -> None:
        wl = {
            "join_type": "INNER",
            "min_overlap": 1,
            "left": [
                {"id": "L1", "group_key": "neg", "start": -10_000, "end": -5_000},
                {"id": "L2", "group_key": "big", "start": 9_000_000_000_000_000_000, "end": 9_000_000_000_000_000_003},
            ],
            "right": [
                {"id": "R1", "group_key": "neg", "start": -5_001, "end": 0},
                {"id": "R2", "group_key": "big", "start": 9_000_000_000_000_000_002, "end": 9_000_000_000_000_000_010},
            ],
        }
        self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_09_empty_tables_all_join_types(self) -> None:
        sample_rows = [
            {"id": "A", "group_key": "g1", "start": 0, "end": 10},
            {"id": "B", "group_key": None, "start": 0, "end": 10},
        ]
        for jt in ("INNER", "LEFT", "SEMI", "ANTI"):
            for left, right in (([], []), ([], sample_rows), (sample_rows, [])):
                wl = {"join_type": jt, "left": left, "right": right}
                self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_10_limit_zero_and_truncation_preserves_full_stats(self) -> None:
        wl = {
            "join_type": "INNER",
            "min_overlap": 1,
            "limit": 0,
            "left": [{"id": "L1", "group_key": "g", "start": 0, "end": 10}],
            "right": [{"id": "R1", "group_key": "g", "start": 0, "end": 5}, {"id": "R2", "group_key": "g", "start": 5, "end": 10}],
        }
        res = engine.run(wl)
        self.assertEqual(res, _bruteforce_ref(wl))
        self.assertEqual(res["rows"], [])
        self.assertEqual(res["stats"]["total_output_rows"], 2)
        self.assertEqual(res["stats"]["total_overlap"], 10)

    def test_11_payload_immutability_and_no_aliasing(self) -> None:
        wl = {
            "join_type": "LEFT",
            "left": [{"id": "L1", "group_key": "g", "start": 0, "end": 10, "payload": {"k": [1, 2]}}],
            "right": [{"id": "R1", "group_key": "g", "start": 5, "end": 15, "payload": {"r": [3, 4]}}],
        }
        before = copy.deepcopy(wl)
        res = engine.run(wl)
        self.assertEqual(wl, before)
        res["rows"][0]["left_payload"]["k"].append(999)
        res["rows"][0]["right_payload"]["r"].append(888)
        self.assertEqual(wl, before)

    def test_12_input_validation_errors(self) -> None:
        with self.assertRaises(ValueError):
            engine.run({"join_type": "FULL", "left": [], "right": []})
        with self.assertRaises(ValueError):
            engine.run({"join_type": "INNER", "min_overlap": 0, "left": [], "right": []})
        with self.assertRaises(ValueError):
            engine.run({"join_type": "INNER", "min_overlap": True, "left": [], "right": []})
        with self.assertRaises(ValueError):
            engine.run({"join_type": "INNER", "limit": -1, "left": [], "right": []})
        with self.assertRaises(ValueError):
            engine.run({"join_type": "INNER", "left": [{"id": "L1", "group_key": "g", "start": True, "end": 5}], "right": []})

    def test_13_seeded_randomized_equivalence_all_join_types(self) -> None:
        for seed, jt, min_ov in (
            (226581, "INNER", 1),
            (226582, "LEFT", 4),
            (226583, "SEMI", 3),
            (226584, "ANTI", 5),
        ):
            wl = {
                "join_type": jt,
                "min_overlap": min_ov,
                "generator": {
                    "seed": seed,
                    "left_count": 90,
                    "right_count": 90,
                    "groups": 4,
                    "hot_group_ratio": 0.65,
                    "domain_size": 250,
                    "base_offset": -50,
                    "min_len": 1,
                    "max_len": 30,
                    "umbrella_ratio": 0.15,
                    "null_group_ratio": 0.1,
                    "empty_interval_ratio": 0.1,
                },
            }
            self.assertEqual(engine.run(wl), _bruteforce_ref(wl))

    def test_14_perf_single_hot_group_sweep_budget(self) -> None:
        left, right = engine.generate_tables(
            {"seed": 9001, "left_count": 4000, "right_count": 4000, "groups": 1, "domain_size": 5_000_000, "min_len": 100, "max_len": 400}
        )
        t0 = time.perf_counter()
        res = engine.run({"join_type": "INNER", "left": left, "right": right})
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.25)
        self.assertEqual(res["stats"]["left_input_rows"], 4000)

    def test_15_perf_umbrella_min_overlap_pruning(self) -> None:
        left = [{"id": f"LS{i}", "group_key": "g", "start": i * 3, "end": i * 3 + 50} for i in range(3000)]
        left.append({"id": "LU0", "group_key": "g", "start": 0, "end": 50_000})
        right = [{"id": f"RS{j}", "group_key": "g", "start": j * 3, "end": j * 3 + 50} for j in range(3000)]
        right.append({"id": "RU0", "group_key": "g", "start": 10_000, "end": 60_000})
        t0 = time.perf_counter()
        res = engine.run({"join_type": "INNER", "min_overlap": 500, "left": left, "right": right})
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.10)
        self.assertEqual(res["stats"]["total_output_rows"], 1)
        self.assertEqual(res["rows"][0]["overlap_len"], 40_000)

    def test_16_perf_dense_semi_independent_of_k(self) -> None:
        # K = 2000 * 2000 = 4,000,000 overlapping pairs, yet SEMI runs in O((N+M) log M)
        left = [{"id": f"L{i:04d}", "group_key": "g", "start": 0, "end": 100_000} for i in range(2000)]
        left.extend({"id": f"LN{i:04d}", "group_key": "g", "start": 200_000 + i * 10, "end": 200_005 + i * 10} for i in range(2000))
        right = [{"id": f"R{j:04d}", "group_key": "g", "start": 1_000 + j, "end": 50_000 + j} for j in range(2000)]
        t0 = time.perf_counter()
        res = engine.run({"join_type": "SEMI", "left": left, "right": right})
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.15)
        self.assertEqual(res["stats"]["total_output_rows"], 2000)

    def test_17_perf_anti_skewed_scaling(self) -> None:
        left, right = engine.generate_tables(
            {"seed": 9002, "left_count": 4000, "right_count": 4000, "groups": 3, "hot_group_ratio": 0.85, "domain_size": 3_000_000, "min_len": 20, "max_len": 200}
        )
        t0 = time.perf_counter()
        res = engine.run({"join_type": "ANTI", "min_overlap": 15, "left": left, "right": right})
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.25)
        self.assertGreater(res["stats"]["total_output_rows"], 3000)

    def test_18_asymptotic_scaling_4x_ratio(self) -> None:
        """Verify sub-quadratic scaling: 4x input size takes far less than 16x runtime."""
        l_small, r_small = engine.generate_tables(
            {"seed": 9003, "left_count": 1000, "right_count": 1000, "groups": 1, "domain_size": 2_000_000, "min_len": 50, "max_len": 200}
        )
        l_large, r_large = engine.generate_tables(
            {"seed": 9003, "left_count": 4000, "right_count": 4000, "groups": 1, "domain_size": 8_000_000, "min_len": 50, "max_len": 200}
        )
        # Warm up and measure min of 2 runs
        t_s = min(self._time_run({"join_type": "INNER", "left": l_small, "right": r_small}) for _ in range(2))
        t_l = min(self._time_run({"join_type": "INNER", "left": l_large, "right": r_large}) for _ in range(2))
        self.assertLess(t_l, max(t_s * 10.0, 0.05))

    @staticmethod
    def _time_run(workload: Dict[str, Any]) -> float:
        t0 = time.perf_counter()
        engine.run(workload)
        return time.perf_counter() - t0


if __name__ == "__main__":
    unittest.main()
