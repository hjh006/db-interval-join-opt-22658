from __future__ import annotations

"""100% independent mathematical oracle for db-interval-join-opt-22658.

Imports ZERO code from starter/ or solution/.
Uses:
  - Direct brute-force mathematical specification for small/medium workloads
    (len(left) * len(right) <= 400_000).
  - Independent discrete event-timeline active-set sweep for large scale
    workloads (completely distinct algorithm from Forward-Scan Dual-Sweep and
    Prefix-Max Binary Search).
"""

import copy
from typing import Any, Dict, List, Optional, Set, Tuple

_MASK64 = (1 << 64) - 1
_BRUTEFORCE_PAIR_THRESHOLD = 400_000


class _OracleSplitMix64:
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
        span = hi - lo + 1
        return lo + (self.next_u64() % span)


def _oracle_generate_tables(spec: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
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

    rng = _OracleSplitMix64(seed)

    def _side(prefix: str, count: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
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
                end = start + rng.randint(umbrella_min_len, umbrella_max_len)
            else:
                end = start + rng.randint(min_len, max_len)

            out.append(
                {
                    "id": f"{prefix}{idx:06d}",
                    "group_key": gkey,
                    "start": start,
                    "end": end,
                    "payload": idx % 17,
                }
            )
        return out

    return _side("L", left_count), _side("R", right_count)


def _materialize(workload: Dict[str, Any]) -> Tuple[str, int, Optional[int], List[Dict[str, Any]], List[Dict[str, Any]]]:
    join_type = str(workload.get("join_type", "INNER"))
    min_overlap = int(workload.get("min_overlap", 1))
    limit = workload.get("limit", None)
    if "left" in workload and "right" in workload:
        left = workload["left"]
        right = workload["right"]
    else:
        left, right = _oracle_generate_tables(workload["generator"])
    return join_type, min_overlap, limit, left, right


def _evaluate_bruteforce(
    join_type: str,
    min_overlap: int,
    limit: Optional[int],
    left: List[Dict[str, Any]],
    right: List[Dict[str, Any]],
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    total_overlap = 0

    if join_type in ("INNER", "LEFT"):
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
                    re_ = r_row["end"]
                    if rs >= re_:
                        continue
                    ov_s = ls if ls >= rs else rs
                    ov_e = le if le <= re_ else re_
                    ov_len = ov_e - ov_s
                    if ov_len >= min_overlap:
                        matched = True
                        total_overlap += ov_len
                        rows.append(
                            {
                                "group_key": lg,
                                "left_id": l_row["id"],
                                "right_id": r_row["id"],
                                "overlap_start": ov_s,
                                "overlap_end": ov_e,
                                "overlap_len": ov_len,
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
            lg = l_row["group_key"]
            ls = l_row["start"]
            le = l_row["end"]
            matched = False
            if lg is not None and ls < le:
                for r_row in right:
                    if r_row["group_key"] != lg:
                        continue
                    rs = r_row["start"]
                    re_ = r_row["end"]
                    if rs >= re_:
                        continue
                    ov_s = ls if ls >= rs else rs
                    ov_e = le if le <= re_ else re_
                    if ov_e - ov_s >= min_overlap:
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
        rows.sort(
            key=lambda r: (
                r["group_key"] is None,
                r["group_key"] or "",
                r["left_id"],
            )
        )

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


def _evaluate_event_sweep(
    join_type: str,
    min_overlap: int,
    limit: Optional[int],
    left: List[Dict[str, Any]],
    right: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Independent discrete event-timeline active-set sweep oracle."""
    shrink = min_overlap - 1
    right_groups: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, r_row in enumerate(right):
        g = r_row["group_key"]
        if g is None or r_row["end"] - r_row["start"] < min_overlap:
            continue
        right_groups.setdefault(g, []).append((idx, r_row))

    left_groups: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    rows: List[Dict[str, Any]] = []
    total_overlap = 0

    for idx, l_row in enumerate(left):
        g = l_row["group_key"]
        if g is None or l_row["end"] - l_row["start"] < min_overlap or g not in right_groups:
            if join_type == "LEFT":
                rows.append(
                    {
                        "group_key": g,
                        "left_id": l_row["id"],
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy.deepcopy(l_row.get("payload", None)),
                        "right_payload": None,
                    }
                )
            elif join_type == "ANTI":
                rows.append(
                    {
                        "group_key": g,
                        "left_id": l_row["id"],
                        "left_payload": copy.deepcopy(l_row.get("payload", None)),
                    }
                )
            continue
        left_groups.setdefault(g, []).append((idx, l_row))

    # Event kinds at identical timestamps:
    #   0: R_END, 1: L_END, 2: L_START, 3: R_START
    if join_type in ("INNER", "LEFT"):
        for g, l_items in left_groups.items():
            r_items = right_groups[g]
            events: List[Tuple[int, int, int]] = []
            l_map: Dict[int, Dict[str, Any]] = {}
            r_map: Dict[int, Dict[str, Any]] = {}
            for l_idx, l_row in l_items:
                l_map[l_idx] = l_row
                events.append((l_row["start"], 2, l_idx))
                events.append((l_row["end"] - shrink, 1, l_idx))
            for r_idx, r_row in r_items:
                r_map[r_idx] = r_row
                events.append((r_row["start"], 3, r_idx))
                events.append((r_row["end"] - shrink, 0, r_idx))

            events.sort(key=lambda e: (e[0], e[1]))
            active_l: Dict[int, Dict[str, Any]] = {}
            active_r: Dict[int, Dict[str, Any]] = {}
            matched_l: Set[int] = set()

            for _ts, kind, idx in events:
                if kind == 0:
                    active_r.pop(idx, None)
                elif kind == 1:
                    active_l.pop(idx, None)
                elif kind == 2:
                    l_row = l_map[idx]
                    ls = l_row["start"]
                    le = l_row["end"]
                    for r_row in active_r.values():
                        ov_s = ls if ls >= r_row["start"] else r_row["start"]
                        ov_e = le if le <= r_row["end"] else r_row["end"]
                        ov_len = ov_e - ov_s
                        total_overlap += ov_len
                        matched_l.add(idx)
                        rows.append(
                            {
                                "group_key": g,
                                "left_id": l_row["id"],
                                "right_id": r_row["id"],
                                "overlap_start": ov_s,
                                "overlap_end": ov_e,
                                "overlap_len": ov_len,
                                "left_payload": copy.deepcopy(l_row.get("payload", None)),
                                "right_payload": copy.deepcopy(r_row.get("payload", None)),
                            }
                        )
                    active_l[idx] = l_row
                else:
                    r_row = r_map[idx]
                    rs = r_row["start"]
                    re_ = r_row["end"]
                    for l_idx, l_row in active_l.items():
                        ov_s = rs if rs >= l_row["start"] else l_row["start"]
                        ov_e = re_ if re_ <= l_row["end"] else l_row["end"]
                        ov_len = ov_e - ov_s
                        total_overlap += ov_len
                        matched_l.add(l_idx)
                        rows.append(
                            {
                                "group_key": g,
                                "left_id": l_row["id"],
                                "right_id": r_row["id"],
                                "overlap_start": ov_s,
                                "overlap_end": ov_e,
                                "overlap_len": ov_len,
                                "left_payload": copy.deepcopy(l_row.get("payload", None)),
                                "right_payload": copy.deepcopy(r_row.get("payload", None)),
                            }
                        )
                    active_r[idx] = r_row

            if join_type == "LEFT":
                for l_idx, l_row in l_items:
                    if l_idx not in matched_l:
                        rows.append(
                            {
                                "group_key": g,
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
        for g, l_items in left_groups.items():
            r_items = right_groups[g]
            events = []
            for l_idx, l_row in l_items:
                events.append((l_row["start"], 2, l_idx))
                events.append((l_row["end"] - shrink, 1, l_idx))
            for r_idx, r_row in r_items:
                events.append((r_row["start"], 3, r_idx))
                events.append((r_row["end"] - shrink, 0, r_idx))

            events.sort(key=lambda e: (e[0], e[1]))
            active_r_count = 0
            pending_l: Set[int] = set()
            matched_l = set()

            for _ts, kind, idx in events:
                if kind == 0:
                    active_r_count -= 1
                elif kind == 1:
                    pending_l.discard(idx)
                elif kind == 2:
                    if active_r_count > 0:
                        matched_l.add(idx)
                    else:
                        pending_l.add(idx)
                else:
                    active_r_count += 1
                    if pending_l:
                        matched_l.update(pending_l)
                        pending_l.clear()

            for l_idx, l_row in l_items:
                if (l_idx in matched_l) == want:
                    rows.append(
                        {
                            "group_key": g,
                            "left_id": l_row["id"],
                            "left_payload": copy.deepcopy(l_row.get("payload", None)),
                        }
                    )

        rows.sort(
            key=lambda r: (
                r["group_key"] is None,
                r["group_key"] or "",
                r["left_id"],
            )
        )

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


def evaluate_oracle(workload: Dict[str, Any]) -> Dict[str, Any]:
    join_type, min_overlap, limit, left, right = _materialize(workload)
    if len(left) * len(right) <= _BRUTEFORCE_PAIR_THRESHOLD:
        return _evaluate_bruteforce(join_type, min_overlap, limit, left, right)
    return _evaluate_event_sweep(join_type, min_overlap, limit, left, right)


def compare_with_oracle(actual: Any, expected: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    if not isinstance(actual, dict):
        return False, f"Expected dict result, got {type(actual).__name__}"

    expected_keys = set(expected.keys())
    actual_keys = set(actual.keys())
    if actual_keys != expected_keys:
        return False, f"Top-level keys mismatch: actual={sorted(actual_keys)} expected={sorted(expected_keys)}"

    for key in ("join_type", "min_overlap", "limit", "stats"):
        if actual.get(key) != expected.get(key):
            return False, f"Field '{key}' mismatch: actual={actual.get(key)!r} expected={expected.get(key)!r}"

    act_rows = actual.get("rows")
    exp_rows = expected.get("rows")
    if not isinstance(act_rows, list):
        return False, f"Field 'rows' must be list, got {type(act_rows).__name__}"
    if len(act_rows) != len(exp_rows):
        return False, f"Row count mismatch: actual={len(act_rows)} expected={len(exp_rows)}"

    for idx, (a_row, e_row) in enumerate(zip(act_rows, exp_rows)):
        if a_row != e_row:
            return False, f"Row[{idx}] mismatch: actual={a_row!r} expected={e_row!r}"

    return True, None
