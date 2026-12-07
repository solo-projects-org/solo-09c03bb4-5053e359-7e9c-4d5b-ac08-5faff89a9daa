"""同场/分场判定核心逻辑。

规则（同站两个有雨小时 h1 < h2 之间）：
- 两者之间出现连续 6 小时零雨 → 分场（split）；
- 否则为同场（same）；
- 现有读数不足以判定 → undetermined，并给出最少需要补查的小时集合，
  查回后无论补到零还是有雨，都能得到确定结论。

关键性质（区间法证明，见 README）：在“尚不能判定分场”的长段
（连续无已知有雨、长度 ≥ 6 的段）中，该段内的每个缺报小时都必须
补查；因此补查集合就是所有“长度 ≥ 6 且不含连续 6 个已知零雨小时”
的长段内的缺报小时。全程只做区间运算，不逐小时展开。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import intervals as iv

ZERO_RUN_HOURS = 6


@dataclass
class Assessment:
    verdict: str  # "same" | "split" | "undetermined"
    reason: str
    split_window: Optional[tuple[int, int]] = None
    needed_hours: List[tuple[int, int]] = field(default_factory=list)
    needed_count: int = 0


def assess(
    h1: int,
    h2: int,
    readings: Dict[int, float],
    zero_run: int = ZERO_RUN_HOURS,
) -> Assessment:
    """依据给定读数判定两个有雨小时是否同场。

    readings 必须同时包含 h1、h2，且两处雨量 > 0。
    readings 可以是数据库当前读数，也可以是一次重判提交的读数。
    """
    if h1 >= h2:
        raise ValueError("h1 必须早于 h2")
    if h1 not in readings or h2 not in readings:
        raise KeyError("两个端点小时都必须有读数")
    if readings[h1] <= 0 or readings[h2] <= 0:
        raise ValueError("两个端点必须是有雨小时（雨量 > 0）")

    universe: List[iv.Interval] = [(h1 + 1, h2 - 1)] if h2 - h1 > 1 else []
    if not universe:
        return Assessment("same", "两个有雨小时相邻，之间不存在零雨断档")

    rainy_pts = [h for h, v in readings.items() if h1 < h < h2 and v > 0]
    rainy = iv.points_to_intervals(rainy_pts)
    known_zero_pts = [h for h, v in readings.items() if h1 < h < h2 and v == 0]
    known_zero = iv.points_to_intervals(known_zero_pts)

    # 已知有雨小时把中间时段切成若干“无已知有雨”的连续段
    stretches = iv.subtract(universe, rainy)

    uncertain_missing: List[iv.Interval] = []
    for s, e in stretches:
        length = e - s + 1
        if length < zero_run:
            continue  # 短段物理上容纳不下连续 6 小时窗口，缺报也无需补查
        zeros_here = iv.intersect([(s, e)], known_zero)
        if iv.has_run_of(zeros_here, zero_run):
            # 找一个具体的连续 6 小时零雨窗口（端点坐标由上层转 ISO 时间）
            for zs, ze in zeros_here:
                if ze - zs + 1 >= zero_run:
                    return Assessment(
                        "split",
                        f"发现连续 {zero_run} 小时零雨窗口",
                        split_window=(zs, zs + zero_run - 1),
                    )
        # 长段且尚无连续 6 个已知零雨：在“本段局部”求缺报（本段已知只有零雨）
        known_here = iv.intersect([(s, e)], known_zero)
        missing_here = iv.subtract([(s, e)], known_here)
        uncertain_missing.append(missing_here)

    needed = iv.normalize([x for seg in uncertain_missing for x in seg])
    if needed:
        count = iv.length(needed)
        return Assessment(
            "undetermined",
            f"现有读数不足，至少补查 {count} 个小时（以连续时段给出）后可确定同场或分场",
            needed_hours=needed,
            needed_count=count,
        )
    return Assessment(
        "same",
        f"两有雨小时之间不存在连续 {zero_run} 小时零雨",
    )
