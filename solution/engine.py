#!/usr/bin/env python3
from __future__ import annotations

"""Optimized grouped half-open interval join [start, end) engine.

Implements:
  1. Hash group-partitioning with SQL NULL group-key short-circuiting and
     degenerate / min_overlap length pre-filtering.
  2. Exact shrunk-interval reduction [start, end - min_overlap + 1) so every
     overlap predicate reduces to strict half-open overlap with zero false
     positives.
  3. Output-sensitive O((N + M) log(N + M) + K) Forward-Scan Dual-Sweep for
     INNER and LEFT joins (resilient to hot-group skew and umbrella intervals).
  4. Output-independent O((N + M) log(N + M)) Prefix-Max Augmented Sorted-Index
     Binary Search for SEMI and ANTI joins (immune to dense K = O(N * M)
     umbrella overlaps).
"""

from bisect import bisect_left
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
    """Deterministically generate synthetic (left, right) interval tables."""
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


# Tuple layout for valid shrunk intervals:
#   (start, eff_end, end, id, payload)
# where eff_end = end - (min_overlap - 1) > start.
_IntervalTuple = Tuple[int, int, int, str, Any]


def _forward_scan_group(
    gkey: str,
    left_valid: List[_IntervalTuple],
    right_valid: List[_IntervalTuple],
    is_left_join: bool,
    out_rows: List[Dict[str, Any]],
) -> int:
    """Output-sensitive Forward-Scan Dual-Sweep for one group.

    Because intervals are pre-shrunk to [start, end - d + 1), every inner-loop
    comparison produces a guaranteed valid match with overlap_len >= d (zero
    false positives, Theta(|L| + |R| + K) after start-sorting).
    """
    left_valid.sort(key=lambda item: item[0])
    right_valid.sort(key=lambda item: item[0])

    n_left = len(left_valid)
    n_right = len(right_valid)
    matched_flags: Optional[bytearray] = bytearray(n_left) if is_left_join else None

    group_overlap = 0
    append_row = out_rows.append
    copy_payload = _copy_payload

    i = 0
    j = 0
    while i < n_left and j < n_right:
        l_item = left_valid[i]
        r_item = right_valid[j]
        l_start = l_item[0]
        r_start = r_item[0]

        if l_start <= r_start:
            l_eff_end = l_item[1]
            l_end = l_item[2]
            l_id = l_item[3]
            l_payload = l_item[4]
            k = j
            while k < n_right:
                rk = right_valid[k]
                rk_start = rk[0]
                if rk_start >= l_eff_end:
                    break
                rk_end = rk[2]
                ov_end = l_end if l_end <= rk_end else rk_end
                ov_len = ov_end - rk_start
                group_overlap += ov_len
                append_row(
                    {
                        "group_key": gkey,
                        "left_id": l_id,
                        "right_id": rk[3],
                        "overlap_start": rk_start,
                        "overlap_end": ov_end,
                        "overlap_len": ov_len,
                        "left_payload": copy_payload(l_payload),
                        "right_payload": copy_payload(rk[4]),
                    }
                )
                if matched_flags is not None:
                    matched_flags[i] = 1
                k += 1
            i += 1
        else:
            r_eff_end = r_item[1]
            r_end = r_item[2]
            r_id = r_item[3]
            r_payload = r_item[4]
            k = i
            while k < n_left:
                lk = left_valid[k]
                lk_start = lk[0]
                if lk_start >= r_eff_end:
                    break
                lk_end = lk[2]
                ov_end = lk_end if lk_end <= r_end else r_end
                ov_len = ov_end - lk_start
                group_overlap += ov_len
                append_row(
                    {
                        "group_key": gkey,
                        "left_id": lk[3],
                        "right_id": r_id,
                        "overlap_start": lk_start,
                        "overlap_end": ov_end,
                        "overlap_len": ov_len,
                        "left_payload": copy_payload(lk[4]),
                        "right_payload": copy_payload(r_payload),
                    }
                )
                if matched_flags is not None:
                    matched_flags[k] = 1
                k += 1
            j += 1

    if matched_flags is not None:
        for idx in range(n_left):
            if not matched_flags[idx]:
                l_item = left_valid[idx]
                append_row(
                    {
                        "group_key": gkey,
                        "left_id": l_item[3],
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy_payload(l_item[4]),
                        "right_payload": None,
                    }
                )

    return group_overlap


def _semi_anti_group(
    gkey: str,
    left_valid: List[_IntervalTuple],
    right_valid: List[_IntervalTuple],
    want_match: bool,
    out_rows: List[Dict[str, Any]],
) -> None:
    """Output-independent O((|L| + |R|) log |R|) SEMI/ANTI join for one group.

    Builds a start-sorted right index augmented with prefix maximum effective
    endpoints so each left interval is decided in O(log |R|) even under dense
    umbrella overlaps where K = Theta(|L| * |R|).
    """
    right_valid.sort(key=lambda item: item[0])
    r_starts: List[int] = [item[0] for item in right_valid]
    r_eff_ends: List[int] = [item[1] for item in right_valid]

    prefix_max_eff_end: List[int] = []
    running_max = r_eff_ends[0]
    for eff_end in r_eff_ends:
        if eff_end > running_max:
            running_max = eff_end
        prefix_max_eff_end.append(running_max)

    append_row = out_rows.append
    copy_payload = _copy_payload

    for l_start, l_eff_end, _l_end, l_id, l_payload in left_valid:
        idx = bisect_left(r_starts, l_eff_end) - 1
        has_match = idx >= 0 and prefix_max_eff_end[idx] > l_start
        if has_match == want_match:
            append_row(
                {
                    "group_key": gkey,
                    "left_id": l_id,
                    "left_payload": copy_payload(l_payload),
                }
            )


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Execute grouped half-open interval join with O((N + M) log(N + M) + K) algorithms."""
    join_type, min_overlap, limit, left, right = _validate_and_extract(workload)
    shrink = min_overlap - 1
    is_outer_like = join_type in ("LEFT", "ANTI")
    is_pair_join = join_type in ("INNER", "LEFT")

    # 1. Partition valid right intervals by non-NULL group_key and prune intervals shorter than min_overlap.
    right_by_group: Dict[str, List[_IntervalTuple]] = {}
    for r_row in right:
        gkey = r_row["group_key"]
        if gkey is None:
            continue
        r_start = r_row["start"]
        r_end = r_row["end"]
        r_eff_end = r_end - shrink
        if r_start >= r_eff_end:
            continue
        bucket = right_by_group.get(gkey)
        entry: _IntervalTuple = (r_start, r_eff_end, r_end, r_row["id"], r_row.get("payload", None))
        if bucket is None:
            right_by_group[gkey] = [entry]
        else:
            bucket.append(entry)

    # 2. Partition valid left intervals; short-circuit NULL groups, degenerate/short intervals,
    #    and groups absent from right_by_group.
    left_by_group: Dict[str, List[_IntervalTuple]] = {}
    output_rows: List[Dict[str, Any]] = []
    copy_payload = _copy_payload
    append_row = output_rows.append

    for l_row in left:
        gkey = l_row["group_key"]
        l_start = l_row["start"]
        l_end = l_row["end"]
        l_eff_end = l_end - shrink

        if gkey is None or l_start >= l_eff_end or gkey not in right_by_group:
            if is_outer_like:
                if join_type == "LEFT":
                    append_row(
                        {
                            "group_key": gkey,
                            "left_id": l_row["id"],
                            "right_id": None,
                            "overlap_start": None,
                            "overlap_end": None,
                            "overlap_len": 0,
                            "left_payload": copy_payload(l_row.get("payload", None)),
                            "right_payload": None,
                        }
                    )
                else:
                    append_row(
                        {
                            "group_key": gkey,
                            "left_id": l_row["id"],
                            "left_payload": copy_payload(l_row.get("payload", None)),
                        }
                    )
            continue

        bucket = left_by_group.get(gkey)
        entry = (l_start, l_eff_end, l_end, l_row["id"], l_row.get("payload", None))
        if bucket is None:
            left_by_group[gkey] = [entry]
        else:
            bucket.append(entry)

    # 3. Execute optimal per-group interval join.
    total_overlap = 0
    if is_pair_join:
        is_left_join = join_type == "LEFT"
        for gkey, l_bucket in left_by_group.items():
            r_bucket = right_by_group[gkey]
            total_overlap += _forward_scan_group(
                gkey, l_bucket, r_bucket, is_left_join, output_rows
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
        want_match = join_type == "SEMI"
        for gkey, l_bucket in left_by_group.items():
            r_bucket = right_by_group[gkey]
            _semi_anti_group(gkey, l_bucket, r_bucket, want_match, output_rows)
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
