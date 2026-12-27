from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

import engine


class TestBaseIntervalJoin(unittest.TestCase):
    def test_01_inner_basic_overlap(self) -> None:
        workload = {
            "join_type": "INNER",
            "left": [
                {"id": "L1", "group_key": "g1", "start": 0, "end": 10, "payload": "a"},
                {"id": "L2", "group_key": "g1", "start": 15, "end": 25, "payload": "b"},
            ],
            "right": [
                {"id": "R1", "group_key": "g1", "start": 5, "end": 20, "payload": "x"},
                {"id": "R2", "group_key": "g2", "start": 0, "end": 30, "payload": "y"},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(res["stats"]["total_output_rows"], 2)
        self.assertEqual(res["stats"]["total_overlap"], 10)
        self.assertEqual(
            [(r["left_id"], r["right_id"], r["overlap_start"], r["overlap_end"], r["overlap_len"]) for r in res["rows"]],
            [("L1", "R1", 5, 10, 5), ("L2", "R1", 15, 20, 5)],
        )

    def test_02_half_open_touching_does_not_overlap(self) -> None:
        workload = {
            "join_type": "INNER",
            "left": [{"id": "L1", "group_key": "g1", "start": 0, "end": 5}],
            "right": [
                {"id": "R1", "group_key": "g1", "start": 5, "end": 10},
                {"id": "R2", "group_key": "g1", "start": -5, "end": 0},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(res["rows"], [])
        self.assertEqual(res["stats"]["total_output_rows"], 0)
        self.assertEqual(res["stats"]["total_overlap"], 0)

    def test_03_null_groups_and_empty_intervals(self) -> None:
        workload = {
            "join_type": "LEFT",
            "left": [
                {"id": "L1", "group_key": None, "start": 0, "end": 10, "payload": 1},
                {"id": "L2", "group_key": "g1", "start": 5, "end": 5, "payload": 2},
                {"id": "L3", "group_key": "g1", "start": 10, "end": 3, "payload": 3},
            ],
            "right": [
                {"id": "R1", "group_key": None, "start": 0, "end": 10, "payload": 9},
                {"id": "R2", "group_key": "g1", "start": 0, "end": 20, "payload": 8},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(res["stats"]["total_output_rows"], 3)
        self.assertEqual([r["left_id"] for r in res["rows"]], ["L2", "L3", "L1"])
        for row in res["rows"]:
            self.assertIsNone(row["right_id"])
            self.assertEqual(row["overlap_len"], 0)

    def test_04_left_join_mixed_and_ordering(self) -> None:
        workload = {
            "join_type": "LEFT",
            "left": [
                {"id": "L2", "group_key": "b", "start": 10, "end": 20},
                {"id": "L1", "group_key": "a", "start": 0, "end": 10},
                {"id": "L3", "group_key": "a", "start": 50, "end": 60},
            ],
            "right": [
                {"id": "R2", "group_key": "a", "start": 8, "end": 12},
                {"id": "R1", "group_key": "a", "start": 2, "end": 6},
            ],
        }
        res = engine.run(workload)
        self.assertEqual(
            [(r["group_key"], r["left_id"], r["right_id"], r["overlap_len"]) for r in res["rows"]],
            [
                ("a", "L1", "R1", 4),
                ("a", "L1", "R2", 2),
                ("a", "L3", None, 0),
                ("b", "L2", None, 0),
            ],
        )

    def test_05_semi_and_anti_joins(self) -> None:
        base = {
            "left": [
                {"id": "L1", "group_key": "g1", "start": 0, "end": 10, "payload": "p1"},
                {"id": "L2", "group_key": "g1", "start": 20, "end": 30, "payload": "p2"},
                {"id": "L3", "group_key": None, "start": 0, "end": 10, "payload": "p3"},
            ],
            "right": [
                {"id": "R1", "group_key": "g1", "start": 1, "end": 4},
                {"id": "R2", "group_key": "g1", "start": 5, "end": 8},
                {"id": "R3", "group_key": None, "start": 0, "end": 10},
            ],
        }
        semi = engine.run({**base, "join_type": "SEMI"})
        self.assertEqual([(r["group_key"], r["left_id"]) for r in semi["rows"]], [("g1", "L1")])
        self.assertEqual(semi["stats"]["total_overlap"], 0)

        anti = engine.run({**base, "join_type": "ANTI"})
        self.assertEqual(
            [(r["group_key"], r["left_id"]) for r in anti["rows"]],
            [("g1", "L2"), (None, "L3")],
        )

    def test_06_min_overlap_and_limit_stats(self) -> None:
        workload = {
            "join_type": "INNER",
            "min_overlap": 4,
            "limit": 1,
            "left": [
                {"id": "L1", "group_key": "g1", "start": 0, "end": 10},
                {"id": "L2", "group_key": "g1", "start": 10, "end": 20},
            ],
            "right": [
                {"id": "R1", "group_key": "g1", "start": 7, "end": 15},
                {"id": "R2", "group_key": "g1", "start": 2, "end": 14},
            ],
        }
        res = engine.run(workload)
        # L1-R1 overlap=3 (<4), L1-R2 overlap=8 (>=4), L2-R1 overlap=5 (>=4), L2-R2 overlap=4 (>=4)
        self.assertEqual(res["stats"]["total_output_rows"], 3)
        self.assertEqual(res["stats"]["returned_rows"], 1)
        self.assertEqual(res["stats"]["total_overlap"], 17)
        self.assertEqual(res["rows"][0]["left_id"], "L1")
        self.assertEqual(res["rows"][0]["right_id"], "R2")

    def test_07_generator_mode_deterministic(self) -> None:
        workload = {
            "join_type": "INNER",
            "min_overlap": 1,
            "generator": {
                "seed": 22658,
                "left_count": 40,
                "right_count": 40,
                "groups": 4,
                "domain_size": 200,
                "min_len": 5,
                "max_len": 25,
            },
        }
        r1 = engine.run(workload)
        r2 = engine.run(workload)
        self.assertEqual(r1, r2)
        self.assertEqual(r1["stats"]["left_input_rows"], 40)
        self.assertEqual(r1["stats"]["right_input_rows"], 40)
        self.assertGreater(r1["stats"]["total_output_rows"], 0)

    def test_08_sample_json_immutability(self) -> None:
        sample_path = Path(__file__).resolve().parent / "sample.json"
        data = json.loads(sample_path.read_text(encoding="utf-8"))
        before = copy.deepcopy(data)
        res = engine.run(data)
        self.assertEqual(data, before)
        self.assertEqual(res["stats"]["left_input_rows"], 5)
        self.assertEqual(res["stats"]["right_input_rows"], 5)
        self.assertEqual(res["stats"]["total_output_rows"], 6)
        self.assertEqual(res["stats"]["total_overlap"], 10)


if __name__ == "__main__":
    unittest.main()
