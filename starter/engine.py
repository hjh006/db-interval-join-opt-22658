#!/usr/bin/env python3
from __future__ import annotations

"""Baseline grouped half-open interval join [start, end) engine.

Functionally correct O(N * M) nested-loop reference baseline for ClawHunt B6
benchmark db-interval-join-opt-22658.
"""

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VALID_JOIN_TYPES = frozenset({"INNER", "LEFT", "SEMI", "ANTI"})
_MASK64 = (1 << 64) - 1


class _SplitMix64:
    """Deterministic 64-bit PRNG independent of Python version."""

    __slots__ = ("_state",)

    def __init__(self, seed: int) -> None:
        self._state = seed & _MASK64

    def next_u64(self) -> int:
        self._state = (self._state + 0x9E3779B97F4A7C15) & _MASK64
        z = self._state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
        return (z ^ (z >> 31)) & _MASK64

    def next_float(self) -> float:
        return (self.next_u64() >> 11) * (1.0 / (1 << 53))

    def randint(self, lo: int, hi: int) -> int:
        if hi < lo:
            raise ValueError("hi must be >= lo")
        span = hi - lo + 1
        return lo + (self.next_u64() % span)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def generate_tables(spec: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically generate synthetic (left, right) interval tables.

    Spec fields (all optional with defaults):
      - seed (int, default 22658)
      - left_count (int, default 1000)
      - right_count (int, default 1000)
      - groups (int, default 10, >= 1)
      - hot_group_ratio (float in [0, 1], default 0.0): probability of assigning "g0"
      - domain_size (int, default 100000, >= 1)
      - base_offset (int, default 0)
      - min_len (int, default 1)
      - max_len (int, default 50)
      - umbrella_ratio (float in [0, 1], default 0.0)
      - umbrella_min_len (int, default domain_size // 4)
      - umbrella_max_len (int, default domain_size // 2)
      - null_group_ratio (float in [0, 1], default 0.0)
      - empty_interval_ratio (float in [0, 1], default 0.0)
    """
    seed = int(spec.get("seed", 22658))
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

    if left_count < 0 or right_count < 0 or groups < 1 or domain_size < 1:
        raise ValueError("Invalid generator counts/groups/domain_size")

    rng = _SplitMix64(seed)

    def _build_side(prefix: str, count: int) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for idx in range(count):
            if null_group_ratio > 0.0 and rng.next_float() < null_group_ratio:
                gkey: Optional[str] = None
            elif groups == 1 or (hot_group_ratio > 0.0 and rng.next_float() < hot_group_ratio):
                gkey = "g0"
            else:
                g_idx = rng.randint(1, groups - 1) if hot_group_ratio > 0.0 and groups > 1 else rng.randint(0, groups - 1)
                gkey = f"g{g_idx}"

            start = base_offset + rng.randint(0, domain_size - 1)
            if empty_interval_ratio > 0.0 and rng.next_float() < empty_interval_ratio:
                # Zero-length or inverted degenerate interval
                end = start - rng.randint(0, 5)
            elif umbrella_ratio > 0.0 and rng.next_float() < umbrella_ratio:
                length = rng.randint(umbrella_min_len, umbrella_max_len)
                end = start + length
            else:
                length = rng.randint(min_len, max_len)
                end = start + length

            rows.append(
                {
                    "id": f"{prefix}{idx:06d}",
                    "group_key": gkey,
                    "start": start,
                    "end": end,
                    "payload": idx % 17,
                }
            )
        return rows

    left_rows = _build_side("L", left_count)
    right_rows = _build_side("R", right_count)
    return left_rows, right_rows


def _validate_and_extract(
    workload: Dict[str, Any],
) -> Tuple[str, int, Optional[int], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not isinstance(workload, dict):
        raise ValueError("workload must be a dict")

    join_type = workload.get("join_type", "INNER")
    if not isinstance(join_type, str) or join_type not in VALID_JOIN_TYPES:
        raise ValueError(f"Unsupported join_type: {join_type!r}")

    min_overlap = workload.get("min_overlap", 1)
    if not _is_strict_int(min_overlap) or min_overlap < 1:
        raise ValueError(f"min_overlap must be an int >= 1, got {min_overlap!r}")

    limit = workload.get("limit", None)
    if limit is not None and (not _is_strict_int(limit) or limit < 0):
        raise ValueError(f"limit must be None or an int >= 0, got {limit!r}")

    if "left" in workload or "right" in workload:
        if "left" not in workload or "right" not in workload:
            raise ValueError("Both 'left' and 'right' tables must be provided")
        left = workload["left"]
        right = workload["right"]
        if not isinstance(left, list) or not isinstance(right, list):
            raise ValueError("'left' and 'right' must be lists")
    elif "generator" in workload:
        gen_spec = workload["generator"]
        if not isinstance(gen_spec, dict):
            raise ValueError("'generator' must be a dict")
        left, right = generate_tables(gen_spec)
    else:
        raise ValueError("Workload must provide ('left', 'right') or 'generator'")

    for side_name, table in (("left", left), ("right", right)):
        for row in table:
            if not isinstance(row, dict):
                raise ValueError(f"Row in {side_name} must be a dict")
            if not isinstance(row.get("id"), str):
                raise ValueError(f"Row id in {side_name} must be a str")
            gkey = row.get("group_key")
            if gkey is not None and not isinstance(gkey, str):
                raise ValueError(f"Row group_key in {side_name} must be str or None")
            if not _is_strict_int(row.get("start")) or not _is_strict_int(row.get("end")):
                raise ValueError(f"Row start/end in {side_name} must be int")

    return join_type, min_overlap, limit, left, right


def _copy_payload(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, str, bool)):
        return val
    return copy.deepcopy(val)


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Execute grouped half-open interval join using O(N * M) nested loops."""
    join_type, min_overlap, limit, left, right = _validate_and_extract(workload)

    output_rows: List[Dict[str, Any]] = []
    total_overlap = 0

    if join_type in ("INNER", "LEFT"):
        for l_row in left:
            l_group = l_row["group_key"]
            l_start = l_row["start"]
            l_end = l_row["end"]
            l_id = l_row["id"]
            l_payload = l_row.get("payload", None)

            matched_any = False
            if l_group is not None and l_start < l_end:
                for r_row in right:
                    if r_row["group_key"] != l_group:
                        continue
                    r_start = r_row["start"]
                    r_end = r_row["end"]
                    if r_start >= r_end:
                        continue
                    if l_start < r_end and r_start < l_end:
                        ov_start = l_start if l_start >= r_start else r_start
                        ov_end = l_end if l_end <= r_end else r_end
                        ov_len = ov_end - ov_start
                        if ov_len >= min_overlap:
                            matched_any = True
                            total_overlap += ov_len
                            output_rows.append(
                                {
                                    "group_key": l_group,
                                    "left_id": l_id,
                                    "right_id": r_row["id"],
                                    "overlap_start": ov_start,
                                    "overlap_end": ov_end,
                                    "overlap_len": ov_len,
                                    "left_payload": _copy_payload(l_payload),
                                    "right_payload": _copy_payload(r_row.get("payload", None)),
                                }
                            )

            if join_type == "LEFT" and not matched_any:
                output_rows.append(
                    {
                        "group_key": l_group,
                        "left_id": l_id,
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": _copy_payload(l_payload),
                        "right_payload": None,
                    }
                )

        output_rows.sort(
            key=lambda r: (
                r["group_key"] is None,
                r["group_key"] or "",
                r["left_id"],
                r["right_id"] is None,
                r["right_id"] or "",
            )
        )
    else:
        # SEMI or ANTI join: O(N * M) nested scan
        want_match = join_type == "SEMI"
        for l_row in left:
            l_group = l_row["group_key"]
            l_start = l_row["start"]
            l_end = l_row["end"]
            matched_any = False
            if l_group is not None and l_start < l_end:
                for r_row in right:
                    if r_row["group_key"] != l_group:
                        continue
                    r_start = r_row["start"]
                    r_end = r_row["end"]
                    if r_start >= r_end:
                        continue
                    if l_start < r_end and r_start < l_end:
                        ov_start = l_start if l_start >= r_start else r_start
                        ov_end = l_end if l_end <= r_end else r_end
                        if ov_end - ov_start >= min_overlap:
                            matched_any = True
                            break

            if matched_any == want_match:
                output_rows.append(
                    {
                        "group_key": l_group,
                        "left_id": l_row["id"],
                        "left_payload": _copy_payload(l_row.get("payload", None)),
                    }
                )

        output_rows.sort(
            key=lambda r: (
                r["group_key"] is None,
                r["group_key"] or "",
                r["left_id"],
            )
        )

    total_output_rows = len(output_rows)
    returned = output_rows[:limit] if limit is not None else output_rows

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


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("Usage: python3 engine.py <workload.json>", file=sys.stderr)
        return 2
    path = Path(args[0])
    workload = json.loads(path.read_text(encoding="utf-8"))
    result = run(workload)
    print(json.dumps(result, indent=2, sort_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
