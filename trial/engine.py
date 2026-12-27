#!/usr/bin/env python3
from __future__ import annotations

"""Optimized grouped half-open interval join [start, end) engine.

Pure Python 3.9+ stdlib implementation achieving:
- O(N + M) hash partitioning by non-NULL group_key with NULL and empty/short
  interval short-circuiting.
- Exact integer interval shrinking for min_overlap >= 1:
  [s, e) with e - s >= d  -->  [s, e - (d - 1)),
  so strict half-open overlap of shrunk intervals is equivalent to
  overlap_len >= min_overlap with zero false-positive probes.
- O((N_g + M_g) log M_g) output-independent SEMI and ANTI joins via union-merged
  shrunk right intervals and binary search (with O(1) single-span fast path).
- O((N_g + M_g) log(N_g + M_g) + K_g) skew-resilient, umbrella-safe INNER and
  LEFT joins via a two-way start-sorted plane sweep with min-heap eviction and
  dense swap-remove active arrays (no CPython dict tombstone bloat).
- O((N_g + M_g) log(N_g + M_g)) exact stats aggregation via Fenwick trees
  (count + endpoint sum) when output truncation (limit) skips row emission or
  when dense matches would otherwise exceed a bounded top-k budget.
"""

import bisect
import copy
import heapq
import json
import sys
from operator import itemgetter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VALID_JOIN_TYPES = frozenset({"INNER", "LEFT", "SEMI", "ANTI"})
_MASK64 = (1 << 64) - 1
_KEY0 = itemgetter(0)
_KEY01 = itemgetter(0, 1)
_TOP_K_ENUM_THRESHOLD_MIN = 50_000
_TOP_K_ENUM_MULTIPLIER = 16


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


def _copy_payload(val: Any) -> Any:
    if val is None:
        return None
    t = type(val)
    if t is int or t is str or t is float or t is bool:
        return val
    return copy.deepcopy(val)


def _validate_workload_header(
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

    return join_type, min_overlap, limit, left, right


def _validate_and_partition_right(
    right: List[Dict[str, Any]],
    min_overlap: int,
    shrink: int,
    need_details: bool,
) -> Dict[str, List[Tuple[Any, ...]]]:
    """Validate every right row and partition eligible shrunk intervals by group_key."""
    groups: Dict[str, List[Tuple[Any, ...]]] = {}
    t_dict = dict
    t_str = str
    t_int = int
    _isinstance = isinstance
    _bool = bool

    for row in right:
        if type(row) is not t_dict and not _isinstance(row, t_dict):
            raise ValueError("Row in right must be a dict")
        rid = row.get("id")
        if type(rid) is not t_str and not _isinstance(rid, t_str):
            raise ValueError("Row id in right must be a str")
        gkey = row.get("group_key")
        if gkey is None:
            if "group_key" not in row:
                raise ValueError("Row group_key in right must be str or None")
        elif type(gkey) is not t_str and not _isinstance(gkey, t_str):
            raise ValueError("Row group_key in right must be str or None")
        start = row.get("start")
        end = row.get("end")
        if (type(start) is not t_int and not (_isinstance(start, t_int) and not _isinstance(start, _bool))) or (
            type(end) is not t_int and not (_isinstance(end, t_int) and not _isinstance(end, _bool))
        ):
            raise ValueError("Row start/end in right must be int")

        if gkey is None or end - start < min_overlap:
            continue

        bucket = groups.get(gkey)
        if need_details:
            item: Tuple[Any, ...] = (start, end - shrink, end, rid, row.get("payload", None))
        else:
            item = (start, end - shrink)
        if bucket is None:
            groups[gkey] = [item]
        else:
            bucket.append(item)

    return groups


def _validate_and_partition_left(
    left: List[Dict[str, Any]],
    right_groups: Dict[str, List[Tuple[Any, ...]]],
    join_type: str,
    min_overlap: int,
    shrink: int,
) -> Tuple[
    Dict[str, List[Tuple[Any, ...]]],
    Dict[str, List[Tuple[str, Any]]],
    List[Tuple[str, Any]],
]:
    """Validate every left row and partition into eligible, unmatched, and NULL lists."""
    valid_by_group: Dict[str, List[Tuple[Any, ...]]] = {}
    unmatched_by_group: Dict[str, List[Tuple[str, Any]]] = {}
    null_rows: List[Tuple[str, Any]] = []
    keep_unmatched = join_type in ("LEFT", "ANTI")
    need_end = join_type in ("INNER", "LEFT")

    t_dict = dict
    t_str = str
    t_int = int
    _isinstance = isinstance
    _bool = bool

    for row in left:
        if type(row) is not t_dict and not _isinstance(row, t_dict):
            raise ValueError("Row in left must be a dict")
        lid = row.get("id")
        if type(lid) is not t_str and not _isinstance(lid, t_str):
            raise ValueError("Row id in left must be a str")
        gkey = row.get("group_key")
        if gkey is None:
            if "group_key" not in row:
                raise ValueError("Row group_key in left must be str or None")
        elif type(gkey) is not t_str and not _isinstance(gkey, t_str):
            raise ValueError("Row group_key in left must be str or None")
        start = row.get("start")
        end = row.get("end")
        if (type(start) is not t_int and not (_isinstance(start, t_int) and not _isinstance(start, _bool))) or (
            type(end) is not t_int and not (_isinstance(end, t_int) and not _isinstance(end, _bool))
        ):
            raise ValueError("Row start/end in left must be int")

        if gkey is None:
            if keep_unmatched:
                null_rows.append((lid, row.get("payload", None)))
            continue

        if end - start < min_overlap or gkey not in right_groups:
            if keep_unmatched:
                ubucket = unmatched_by_group.get(gkey)
                uitem = (lid, row.get("payload", None))
                if ubucket is None:
                    unmatched_by_group[gkey] = [uitem]
                else:
                    ubucket.append(uitem)
            continue

        bucket = valid_by_group.get(gkey)
        if need_end:
            item: Tuple[Any, ...] = (start, end - shrink, end, lid, row.get("payload", None))
        else:
            item = (start, end - shrink, lid, row.get("payload", None))
        if bucket is None:
            valid_by_group[gkey] = [item]
        else:
            bucket.append(item)

    return valid_by_group, unmatched_by_group, null_rows


def _merge_intervals(r_rows: List[Tuple[Any, ...]]) -> Tuple[List[int], List[int]]:
    """Sort shrunk right intervals [start, end_adj) and merge overlapping/touching spans."""
    r_rows.sort(key=_KEY0)
    first = r_rows[0]
    cur_s = first[0]
    cur_e = first[1]
    starts: List[int] = []
    ends: List[int] = []
    s_append = starts.append
    e_append = ends.append
    for idx in range(1, len(r_rows)):
        row = r_rows[idx]
        rs = row[0]
        re = row[1]
        if rs <= cur_e:
            if re > cur_e:
                cur_e = re
        else:
            s_append(cur_s)
            e_append(cur_e)
            cur_s = rs
            cur_e = re
    s_append(cur_s)
    e_append(cur_e)
    return starts, ends


def _run_semi_anti(
    join_type: str,
    limit: Optional[int],
    right_groups: Dict[str, List[Tuple[Any, ...]]],
    valid_by_group: Dict[str, List[Tuple[Any, ...]]],
    unmatched_by_group: Dict[str, List[Tuple[str, Any]]],
    null_rows: List[Tuple[str, Any]],
) -> Tuple[int, List[Dict[str, Any]]]:
    want_match = join_type == "SEMI"
    bisect_right = bisect.bisect_right
    copy_payload = _copy_payload

    total_output_rows = 0
    remaining: Optional[int] = limit
    output_rows: List[Dict[str, Any]] = []
    out_append = output_rows.append

    if want_match:
        group_keys = sorted(valid_by_group.keys())
    else:
        all_keys = set(valid_by_group.keys())
        all_keys.update(unmatched_by_group.keys())
        group_keys = sorted(all_keys)

    for gkey in group_keys:
        if want_match:
            l_rows = valid_by_group[gkey]
            m_starts, m_ends = _merge_intervals(right_groups[gkey])
            m_len = len(m_starts)
            picked: List[Tuple[str, Any]] = []
            p_append = picked.append
            need_rows = remaining is None or remaining > 0

            if m_len == 1:
                ms0 = m_starts[0]
                me0 = m_ends[0]
                if need_rows:
                    for ls, le_adj, lid, lpayload in l_rows:
                        if ls < me0 and ms0 < le_adj:
                            p_append((lid, lpayload))
                else:
                    cnt = 0
                    for ls, le_adj, _, _ in l_rows:
                        if ls < me0 and ms0 < le_adj:
                            cnt += 1
                    total_output_rows += cnt
                    continue
            else:
                if need_rows:
                    for ls, le_adj, lid, lpayload in l_rows:
                        pos = bisect_right(m_ends, ls)
                        if pos < m_len and m_starts[pos] < le_adj:
                            p_append((lid, lpayload))
                else:
                    cnt = 0
                    for ls, le_adj, _, _ in l_rows:
                        pos = bisect_right(m_ends, ls)
                        if pos < m_len and m_starts[pos] < le_adj:
                            cnt += 1
                    total_output_rows += cnt
                    continue

            total_output_rows += len(picked)
            if remaining is not None and len(picked) > remaining:
                picked = heapq.nsmallest(remaining, picked, key=_KEY0)
            else:
                picked.sort(key=_KEY0)
            for lid, lpayload in picked:
                out_append(
                    {
                        "group_key": gkey,
                        "left_id": lid,
                        "left_payload": copy_payload(lpayload),
                    }
                )
            if remaining is not None:
                remaining -= len(picked)
        else:
            # ANTI join
            picked = unmatched_by_group.get(gkey, [])
            l_rows = valid_by_group.get(gkey)
            need_rows = remaining is None or remaining > 0

            if l_rows is not None:
                m_starts, m_ends = _merge_intervals(right_groups[gkey])
                m_len = len(m_starts)
                if need_rows:
                    p_append = picked.append
                    if m_len == 1:
                        ms0 = m_starts[0]
                        me0 = m_ends[0]
                        for ls, le_adj, lid, lpayload in l_rows:
                            if not (ls < me0 and ms0 < le_adj):
                                p_append((lid, lpayload))
                    else:
                        for ls, le_adj, lid, lpayload in l_rows:
                            pos = bisect_right(m_ends, ls)
                            if not (pos < m_len and m_starts[pos] < le_adj):
                                p_append((lid, lpayload))
                else:
                    cnt = len(picked)
                    if m_len == 1:
                        ms0 = m_starts[0]
                        me0 = m_ends[0]
                        for ls, le_adj, _, _ in l_rows:
                            if not (ls < me0 and ms0 < le_adj):
                                cnt += 1
                    else:
                        for ls, le_adj, _, _ in l_rows:
                            pos = bisect_right(m_ends, ls)
                            if not (pos < m_len and m_starts[pos] < le_adj):
                                cnt += 1
                    total_output_rows += cnt
                    continue

            total_output_rows += len(picked)
            if not need_rows:
                continue
            if remaining is not None and len(picked) > remaining:
                picked = heapq.nsmallest(remaining, picked, key=_KEY0)
            else:
                picked.sort(key=_KEY0)
            for lid, lpayload in picked:
                out_append(
                    {
                        "group_key": gkey,
                        "left_id": lid,
                        "left_payload": copy_payload(lpayload),
                    }
                )
            if remaining is not None:
                remaining -= len(picked)

    if not want_match and null_rows:
        total_output_rows += len(null_rows)
        if remaining is None or remaining > 0:
            if remaining is not None and len(null_rows) > remaining:
                picked = heapq.nsmallest(remaining, null_rows, key=_KEY0)
            else:
                null_rows.sort(key=_KEY0)
                picked = null_rows
            for lid, lpayload in picked:
                out_append(
                    {
                        "group_key": None,
                        "left_id": lid,
                        "left_payload": copy_payload(lpayload),
                    }
                )

    return total_output_rows, output_rows


def _fenwick_group_stats(
    l_rows: List[Tuple[Any, ...]],
    r_rows: List[Tuple[Any, ...]],
) -> Tuple[int, int]:
    """Compute exact (match_count, total_overlap) in O((N_g + M_g) log(N_g + M_g)).

    Requires l_rows and r_rows to already be sorted ascending by start coordinate
    (index 0), containing only valid shrunk intervals (start < end_adj).
    """
    n_l = len(l_rows)
    n_r = len(r_rows)

    l_ends_sorted = sorted({row[2] for row in l_rows})
    r_ends_sorted = sorted({row[2] for row in r_rows})
    u_l = len(l_ends_sorted)
    u_r = len(r_ends_sorted)
    l_min_end = l_ends_sorted[0]
    l_max_end = l_ends_sorted[-1]
    r_min_end = r_ends_sorted[0]
    r_max_end = r_ends_sorted[-1]

    bisect_left = bisect.bisect_left
    bisect_right = bisect.bisect_right
    heappush = heapq.heappush
    heappop = heapq.heappop

    bit_lcnt = [0] * (u_l + 1)
    bit_lsum = [0] * (u_l + 1)
    bit_rcnt = [0] * (u_r + 1)
    bit_rsum = [0] * (u_r + 1)
    heap_l: List[Tuple[int, int, int]] = []
    heap_r: List[Tuple[int, int, int]] = []

    act_lcnt = 0
    act_lsum = 0
    act_rcnt = 0
    act_rsum = 0
    match_count = 0
    total_overlap = 0

    i = 0
    j = 0
    while i < n_l or j < n_r:
        if i < n_l and (j == n_r or l_rows[i][0] <= r_rows[j][0]):
            ls, le_adj, le, _, _ = l_rows[i]
            i += 1

            # Evict expired right intervals (r_end_adj <= ls)
            while heap_r and heap_r[0][0] <= ls:
                _, dead_rank, dead_end = heappop(heap_r)
                act_rcnt -= 1
                act_rsum -= dead_end
                k = dead_rank
                while k <= u_r:
                    bit_rcnt[k] -= 1
                    bit_rsum[k] -= dead_end
                    k += k & -k

            # Query active right intervals against [ls, le)
            if act_rcnt:
                if le < r_min_end:
                    c_le = 0
                    s_le = 0
                elif le >= r_max_end:
                    c_le = act_rcnt
                    s_le = act_rsum
                else:
                    k = bisect_right(r_ends_sorted, le)
                    c_le = 0
                    s_le = 0
                    while k > 0:
                        c_le += bit_rcnt[k]
                        s_le += bit_rsum[k]
                        k -= k & -k
                match_count += act_rcnt
                total_overlap += s_le + (act_rcnt - c_le) * le - act_rcnt * ls

            # Insert L only if future right intervals remain
            if j < n_r:
                rank = bisect_left(l_ends_sorted, le) + 1
                heappush(heap_l, (le_adj, rank, le))
                act_lcnt += 1
                act_lsum += le
                k = rank
                while k <= u_l:
                    bit_lcnt[k] += 1
                    bit_lsum[k] += le
                    k += k & -k
            elif not act_rcnt:
                break
        else:
            rs, re_adj, re, _, _ = r_rows[j]
            j += 1

            # Evict expired left intervals (l_end_adj <= rs)
            while heap_l and heap_l[0][0] <= rs:
                _, dead_rank, dead_end = heappop(heap_l)
                act_lcnt -= 1
                act_lsum -= dead_end
                k = dead_rank
                while k <= u_l:
                    bit_lcnt[k] -= 1
                    bit_lsum[k] -= dead_end
                    k += k & -k

            # Query active left intervals against [rs, re)
            if act_lcnt:
                if re < l_min_end:
                    c_le = 0
                    s_le = 0
                elif re >= l_max_end:
                    c_le = act_lcnt
                    s_le = act_lsum
                else:
                    k = bisect_right(l_ends_sorted, re)
                    c_le = 0
                    s_le = 0
                    while k > 0:
                        c_le += bit_lcnt[k]
                        s_le += bit_lsum[k]
                        k -= k & -k
                match_count += act_lcnt
                total_overlap += s_le + (act_lcnt - c_le) * re - act_lcnt * rs

            # Insert R only if future left intervals remain
            if i < n_l:
                rank = bisect_left(r_ends_sorted, re) + 1
                heappush(heap_r, (re_adj, rank, re))
                act_rcnt += 1
                act_rsum += re
                k = rank
                while k <= u_r:
                    bit_rcnt[k] += 1
                    bit_rsum[k] += re
                    k += k & -k
            elif not act_lcnt:
                break

    return match_count, total_overlap


def _count_unmatched_valid(
    l_rows: Sequence[Tuple[Any, ...]],
    m_starts: List[int],
    m_ends: List[int],
) -> int:
    m_len = len(m_starts)
    cnt = 0
    if m_len == 1:
        ms0 = m_starts[0]
        me0 = m_ends[0]
        for row in l_rows:
            if not (row[0] < me0 and ms0 < row[1]):
                cnt += 1
    else:
        bisect_right = bisect.bisect_right
        for row in l_rows:
            pos = bisect_right(m_ends, row[0])
            if not (pos < m_len and m_starts[pos] < row[1]):
                cnt += 1
    return cnt


def _collect_top_k_group(
    gkey: str,
    l_rows: List[Tuple[Any, ...]],
    r_rows: List[Tuple[Any, ...]],
    extra_unmatched: List[Tuple[str, Any]],
    remaining: int,
    is_left: bool,
) -> List[Dict[str, Any]]:
    """Emit the exact first `remaining` canonical rows for one group without enumerating all K."""
    copy_payload = _copy_payload
    if is_left and extra_unmatched:
        combined: List[Tuple[Any, ...]] = [
            (row[3], True, row[0], row[1], row[2], row[4]) for row in l_rows
        ]
        for lid, lpayload in extra_unmatched:
            combined.append((lid, False, 0, 0, 0, lpayload))
        combined.sort(key=_KEY0)
    else:
        combined = [(row[3], True, row[0], row[1], row[2], row[4]) for row in l_rows]
        combined.sort(key=_KEY0)

    r_by_id = [(row[3], row[0], row[1], row[2], row[4]) for row in r_rows]
    r_by_id.sort(key=_KEY0)

    m_starts, m_ends = _merge_intervals(r_rows)
    m_len = len(m_starts)
    bisect_right = bisect.bisect_right
    ms0 = m_starts[0]
    me0 = m_ends[0]

    out: List[Dict[str, Any]] = []
    out_append = out.append
    for lid, is_valid, ls, le_adj, le, lpayload in combined:
        if not is_valid:
            out_append(
                {
                    "group_key": gkey,
                    "left_id": lid,
                    "right_id": None,
                    "overlap_start": None,
                    "overlap_end": None,
                    "overlap_len": 0,
                    "left_payload": copy_payload(lpayload),
                    "right_payload": None,
                }
            )
            if len(out) == remaining:
                return out
            continue

        if m_len == 1:
            has_match = ls < me0 and ms0 < le_adj
        else:
            pos = bisect_right(m_ends, ls)
            has_match = pos < m_len and m_starts[pos] < le_adj

        if not has_match:
            if is_left:
                out_append(
                    {
                        "group_key": gkey,
                        "left_id": lid,
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy_payload(lpayload),
                        "right_payload": None,
                    }
                )
                if len(out) == remaining:
                    return out
            continue

        for rid, rs, re_adj, re, rpayload in r_by_id:
            if ls < re_adj and rs < le_adj:
                ov_s = ls if ls >= rs else rs
                ov_e = le if le <= re else re
                out_append(
                    {
                        "group_key": gkey,
                        "left_id": lid,
                        "right_id": rid,
                        "overlap_start": ov_s,
                        "overlap_end": ov_e,
                        "overlap_len": ov_e - ov_s,
                        "left_payload": copy_payload(lpayload),
                        "right_payload": copy_payload(rpayload),
                    }
                )
                if len(out) == remaining:
                    return out

    return out


def _sweep_group_matches(
    l_rows: List[Tuple[Any, ...]],
    r_rows: List[Tuple[Any, ...]],
    is_left: bool,
    enum_limit: Optional[int],
) -> Optional[Tuple[List[Tuple[Any, ...]], List[Tuple[str, Any]], int]]:
    """Two-way start-sorted plane sweep with min-heap eviction and swap-remove active arrays.

    Returns None if enum_limit is set and match count exceeds enum_limit, signaling
    the caller to use the O((N_g + M_g) log(N_g + M_g)) Fenwick stats + top-k path.
    Otherwise returns (matches, unmatched_valid, group_overlap_sum).
    """
    n_l = len(l_rows)
    n_r = len(r_rows)
    heappush = heapq.heappush
    heappop = heapq.heappop

    heap_l: List[Tuple[int, int]] = []
    heap_r: List[Tuple[int, int]] = []
    act_lv: List[Tuple[Any, ...]] = []
    act_li: List[int] = []
    act_rv: List[Tuple[Any, ...]] = []
    act_ri: List[int] = []
    pos_l = [0] * n_l
    pos_r = [0] * n_r

    matched_l = bytearray(n_l) if is_left else None
    matches: List[Tuple[Any, ...]] = []
    m_append = matches.append
    group_overlap = 0

    i = 0
    j = 0
    while i < n_l or j < n_r:
        if i < n_l and (j == n_r or l_rows[i][0] <= r_rows[j][0]):
            l_idx = i
            ls, le_adj, le, lid, lpayload = l_rows[i]
            i += 1

            # Evict expired right intervals (r_end_adj <= ls)
            while heap_r and heap_r[0][0] <= ls:
                _, dead_idx = heappop(heap_r)
                p = pos_r[dead_idx]
                last_i = act_ri.pop()
                last_v = act_rv.pop()
                if p < len(act_rv):
                    act_rv[p] = last_v
                    act_ri[p] = last_i
                    pos_r[last_i] = p

            # Every active right interval strictly overlaps [ls, le_adj) with r_start < ls.
            if act_rv:
                if enum_limit is not None and len(matches) + len(act_rv) > enum_limit:
                    return None
                if matched_l is not None:
                    matched_l[l_idx] = 1
                for re, rid, rpayload in act_rv:
                    ov_e = le if le <= re else re
                    ov_len = ov_e - ls
                    group_overlap += ov_len
                    m_append((lid, rid, ls, ov_e, ov_len, lpayload, rpayload))

            if j < n_r:
                pos_l[l_idx] = len(act_lv)
                if matched_l is not None:
                    act_lv.append((l_idx, le, lid, lpayload))
                else:
                    act_lv.append((le, lid, lpayload))
                act_li.append(l_idx)
                heappush(heap_l, (le_adj, l_idx))
            elif not act_rv:
                break
        else:
            r_idx = j
            rs, re_adj, re, rid, rpayload = r_rows[j]
            j += 1

            # Evict expired left intervals (l_end_adj <= rs)
            while heap_l and heap_l[0][0] <= rs:
                _, dead_idx = heappop(heap_l)
                p = pos_l[dead_idx]
                last_i = act_li.pop()
                last_v = act_lv.pop()
                if p < len(act_lv):
                    act_lv[p] = last_v
                    act_li[p] = last_i
                    pos_l[last_i] = p

            # Every active left interval strictly overlaps [rs, re_adj) with l_start <= rs.
            if act_lv:
                if enum_limit is not None and len(matches) + len(act_lv) > enum_limit:
                    return None
                if matched_l is not None:
                    for l_idx, le, lid, lpayload in act_lv:
                        matched_l[l_idx] = 1
                        ov_e = re if re <= le else le
                        ov_len = ov_e - rs
                        group_overlap += ov_len
                        m_append((lid, rid, rs, ov_e, ov_len, lpayload, rpayload))
                else:
                    for le, lid, lpayload in act_lv:
                        ov_e = re if re <= le else le
                        ov_len = ov_e - rs
                        group_overlap += ov_len
                        m_append((lid, rid, rs, ov_e, ov_len, lpayload, rpayload))

            if i < n_l:
                pos_r[r_idx] = len(act_rv)
                act_rv.append((re, rid, rpayload))
                act_ri.append(r_idx)
                heappush(heap_r, (re_adj, r_idx))
            elif not act_lv:
                break

    unmatched_valid: List[Tuple[str, Any]] = []
    if matched_l is not None:
        u_append = unmatched_valid.append
        for idx, flag in enumerate(matched_l):
            if not flag:
                row = l_rows[idx]
                u_append((row[3], row[4]))

    return matches, unmatched_valid, group_overlap


def _emit_merged_group(
    gkey: str,
    matches: List[Tuple[Any, ...]],
    unmatched: List[Tuple[str, Any]],
    remaining: Optional[int],
    out_append: Any,
) -> int:
    """Sort and emit matched and unmatched rows for one group in canonical order."""
    copy_payload = _copy_payload
    if remaining is not None:
        if len(matches) > remaining:
            matches = heapq.nsmallest(remaining, matches, key=_KEY01)
        else:
            matches.sort(key=_KEY01)
        if unmatched:
            if len(unmatched) > remaining:
                unmatched = heapq.nsmallest(remaining, unmatched, key=_KEY0)
            else:
                unmatched.sort(key=_KEY0)
    else:
        matches.sort(key=_KEY01)
        if unmatched:
            unmatched.sort(key=_KEY0)

    emitted = 0
    if not unmatched:
        for lid, rid, ov_s, ov_e, ov_len, lpayload, rpayload in matches:
            out_append(
                {
                    "group_key": gkey,
                    "left_id": lid,
                    "right_id": rid,
                    "overlap_start": ov_s,
                    "overlap_end": ov_e,
                    "overlap_len": ov_len,
                    "left_payload": copy_payload(lpayload),
                    "right_payload": copy_payload(rpayload),
                }
            )
        return len(matches)

    if not matches:
        for lid, lpayload in unmatched:
            out_append(
                {
                    "group_key": gkey,
                    "left_id": lid,
                    "right_id": None,
                    "overlap_start": None,
                    "overlap_end": None,
                    "overlap_len": 0,
                    "left_payload": copy_payload(lpayload),
                    "right_payload": None,
                }
            )
        return len(unmatched)

    mi = 0
    ui = 0
    n_m = len(matches)
    n_u = len(unmatched)
    while (remaining is None or emitted < remaining) and (mi < n_m or ui < n_u):
        if mi < n_m and (ui == n_u or matches[mi][0] <= unmatched[ui][0]):
            lid, rid, ov_s, ov_e, ov_len, lpayload, rpayload = matches[mi]
            mi += 1
            out_append(
                {
                    "group_key": gkey,
                    "left_id": lid,
                    "right_id": rid,
                    "overlap_start": ov_s,
                    "overlap_end": ov_e,
                    "overlap_len": ov_len,
                    "left_payload": copy_payload(lpayload),
                    "right_payload": copy_payload(rpayload),
                }
            )
        else:
            lid, lpayload = unmatched[ui]
            ui += 1
            out_append(
                {
                    "group_key": gkey,
                    "left_id": lid,
                    "right_id": None,
                    "overlap_start": None,
                    "overlap_end": None,
                    "overlap_len": 0,
                    "left_payload": copy_payload(lpayload),
                    "right_payload": None,
                }
            )
        emitted += 1
    return emitted


def _run_inner_left(
    join_type: str,
    limit: Optional[int],
    right_groups: Dict[str, List[Tuple[Any, ...]]],
    valid_by_group: Dict[str, List[Tuple[Any, ...]]],
    unmatched_by_group: Dict[str, List[Tuple[str, Any]]],
    null_rows: List[Tuple[str, Any]],
) -> Tuple[int, int, List[Dict[str, Any]]]:
    is_left = join_type == "LEFT"
    copy_payload = _copy_payload

    total_output_rows = 0
    total_overlap = 0
    remaining: Optional[int] = limit
    output_rows: List[Dict[str, Any]] = []
    out_append = output_rows.append

    if is_left:
        all_keys = set(valid_by_group.keys())
        all_keys.update(unmatched_by_group.keys())
        group_keys = sorted(all_keys)
    else:
        group_keys = sorted(valid_by_group.keys())

    for gkey in group_keys:
        l_rows = valid_by_group.get(gkey)
        extra_unmatched = unmatched_by_group.get(gkey, []) if is_left else []

        if l_rows is None:
            total_output_rows += len(extra_unmatched)
            if remaining is None or remaining > 0:
                if remaining is not None and len(extra_unmatched) > remaining:
                    picked_u = heapq.nsmallest(remaining, extra_unmatched, key=_KEY0)
                else:
                    extra_unmatched.sort(key=_KEY0)
                    picked_u = extra_unmatched
                for lid, lpayload in picked_u:
                    out_append(
                        {
                            "group_key": gkey,
                            "left_id": lid,
                            "right_id": None,
                            "overlap_start": None,
                            "overlap_end": None,
                            "overlap_len": 0,
                            "left_payload": copy_payload(lpayload),
                            "right_payload": None,
                        }
                    )
                if remaining is not None:
                    remaining -= len(picked_u)
            continue

        r_rows = right_groups[gkey]
        l_rows.sort(key=_KEY0)
        r_rows.sort(key=_KEY0)

        if remaining is not None and remaining == 0:
            match_cnt, g_ov = _fenwick_group_stats(l_rows, r_rows)
            total_output_rows += match_cnt + len(extra_unmatched)
            total_overlap += g_ov
            if is_left:
                m_starts, m_ends = _merge_intervals(r_rows)
                total_output_rows += _count_unmatched_valid(l_rows, m_starts, m_ends)
            continue

        enum_limit: Optional[int] = None
        if remaining is not None:
            enum_limit = max(_TOP_K_ENUM_THRESHOLD_MIN, remaining * _TOP_K_ENUM_MULTIPLIER)

        sweep_res = _sweep_group_matches(l_rows, r_rows, is_left, enum_limit)
        if sweep_res is None:
            # Dense group with bounded limit: exact stats via Fenwick + top-k canonical emit.
            assert remaining is not None
            match_cnt, g_ov = _fenwick_group_stats(l_rows, r_rows)
            total_output_rows += match_cnt + len(extra_unmatched)
            total_overlap += g_ov
            if is_left:
                m_starts, m_ends = _merge_intervals(r_rows)
                total_output_rows += _count_unmatched_valid(l_rows, m_starts, m_ends)
            top_rows = _collect_top_k_group(gkey, l_rows, r_rows, extra_unmatched, remaining, is_left)
            output_rows.extend(top_rows)
            remaining -= len(top_rows)
            continue

        matches, unmatched_valid, g_ov = sweep_res
        total_overlap += g_ov
        if is_left:
            if extra_unmatched:
                unmatched_valid.extend(extra_unmatched)
            total_output_rows += len(matches) + len(unmatched_valid)
            emitted = _emit_merged_group(gkey, matches, unmatched_valid, remaining, out_append)
        else:
            total_output_rows += len(matches)
            emitted = _emit_merged_group(gkey, matches, [], remaining, out_append)

        if remaining is not None:
            remaining -= emitted

    if is_left and null_rows:
        total_output_rows += len(null_rows)
        if remaining is None or remaining > 0:
            if remaining is not None and len(null_rows) > remaining:
                picked_u = heapq.nsmallest(remaining, null_rows, key=_KEY0)
            else:
                null_rows.sort(key=_KEY0)
                picked_u = null_rows
            for lid, lpayload in picked_u:
                out_append(
                    {
                        "group_key": None,
                        "left_id": lid,
                        "right_id": None,
                        "overlap_start": None,
                        "overlap_end": None,
                        "overlap_len": 0,
                        "left_payload": copy_payload(lpayload),
                        "right_payload": None,
                    }
                )

    return total_output_rows, total_overlap, output_rows


def run(workload: Dict[str, Any]) -> Dict[str, Any]:
    """Execute grouped half-open interval join with optimal asymptotic complexity."""
    join_type, min_overlap, limit, left, right = _validate_workload_header(workload)
    shrink = min_overlap - 1
    need_details = join_type in ("INNER", "LEFT")

    right_groups = _validate_and_partition_right(right, min_overlap, shrink, need_details)
    valid_by_group, unmatched_by_group, null_rows = _validate_and_partition_left(
        left, right_groups, join_type, min_overlap, shrink
    )

    if need_details:
        total_output_rows, total_overlap, returned = _run_inner_left(
            join_type, limit, right_groups, valid_by_group, unmatched_by_group, null_rows
        )
    else:
        total_overlap = 0
        total_output_rows, returned = _run_semi_anti(
            join_type, limit, right_groups, valid_by_group, unmatched_by_group, null_rows
        )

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
