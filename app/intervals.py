"""整数闭区间上的集合运算（区间均为 [start, end]，两端包含）。

长断档一律用连续时段表示，所有判定只做区间合并/相交/相减，
不把长时段展开成逐小时列表。
"""
from __future__ import annotations

from typing import List, Tuple

Interval = Tuple[int, int]


def normalize(intervals: List[Interval]) -> List[Interval]:
    """合并相交或相邻的区间，返回按起点排序的不相交区间列表。"""
    if not intervals:
        return []
    items = sorted(intervals)
    merged: List[Interval] = [items[0]]
    for start, end in items[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end + 1:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def union(a: List[Interval], b: List[Interval]) -> List[Interval]:
    return normalize(a + b)


def intersect(a: List[Interval], b: List[Interval]) -> List[Interval]:
    result: List[Interval] = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo <= hi:
            result.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return result


def subtract(a: List[Interval], b: List[Interval]) -> List[Interval]:
    """从区间集合 a 中减去 b。"""
    result: List[Interval] = []
    for a_start, a_end in a:
        pieces: List[Interval] = [(a_start, a_end)]
        for b_start, b_end in b:
            next_pieces: List[Interval] = []
            for s, e in pieces:
                if b_end < s or b_start > e:
                    next_pieces.append((s, e))
                    continue
                if b_start > s:
                    next_pieces.append((s, b_start - 1))
                if b_end < e:
                    next_pieces.append((b_end + 1, e))
            pieces = next_pieces
        result.extend(pieces)
    return normalize(result)


def length(intervals: List[Interval]) -> int:
    return sum(e - s + 1 for s, e in intervals)


def points_to_intervals(points: List[int]) -> List[Interval]:
    """把排序后的离散小时点合并成连续时段。"""
    if not points:
        return []
    points = sorted(points)
    result: List[Interval] = []
    start = prev = points[0]
    for p in points[1:]:
        if p == prev + 1:
            prev = p
        else:
            result.append((start, prev))
            start = prev = p
    result.append((start, prev))
    return result


def has_run_of(intervals: List[Interval], n: int) -> bool:
    """是否存在长度至少为 n 的连续段。"""
    return any(e - s + 1 >= n for s, e in intervals)
