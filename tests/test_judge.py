"""判定逻辑测试。

除常规场景外，对小规模情形做穷举：
1. assess 给出的 undetermined 补查集合 S，对每个缺失小时任意赋值
   （0 或有雨）后，重判结果一定是 same/split（可判定性）；
2. S 的任何真子集都不具备上述性质（最少性）；
3. assess 的结论与“全量展开逐小时判定”的朴素参考实现一致。
"""
from __future__ import annotations

import itertools

import pytest

from app.intervals import length, normalize, points_to_intervals, subtract
from app.judge import ZERO_RUN_HOURS, assess


def reference_verdict(h1: int, h2: int, readings: dict,
                      ignore_missing: set[int] | None = None) -> str:
    """朴素参考实现：逐小时展开。

    落在“长度 <6 的无已知有雨段”内的缺报点不参与任何 6 小时窗口，
    不影响判定，可通过 ignore_missing 忽略。
    """
    ignore = ignore_missing or set()
    run = 0
    for h in range(h1 + 1, h2):
        if h in ignore:
            continue
        if h not in readings:
            return "undetermined"
        if readings[h] == 0:
            run += 1
            if run >= ZERO_RUN_HOURS:
                return "split"
        else:
            run = 0
    return "same"


def short_segment_missing(h1: int, h2: int, readings: dict) -> set[int]:
    """找出处于长度 <6 的无已知有雨段中的缺报小时。"""
    from app.intervals import points_to_intervals, subtract
    universe = [(h1 + 1, h2 - 1)] if h2 - h1 > 1 else []
    rainy_pts = [h for h, v in readings.items() if h1 < h < h2 and v > 0]
    stretches = subtract(universe, points_to_intervals(rainy_pts))
    short = [(s, e) for s, e in stretches if e - s + 1 < ZERO_RUN_HOURS]
    result: set[int] = set()
    for s, e in short:
        for h in range(s, e + 1):
            if h not in readings:
                result.add(h)
    return result


def test_adjacent_rainy_hours_are_same():
    asm = assess(10, 11, {10: 1.0, 11: 2.0})
    assert asm.verdict == "same"


def test_six_zero_hours_split():
    # h1=0 有雨，1..6 七个已知零雨；窗口 1..6 即连续 6 零
    readings = {0: 1.0, 7: 1.0}
    readings.update({h: 0.0 for h in range(1, 7)})
    asm = assess(0, 7, readings)
    assert asm.verdict == "split"
    assert asm.split_window == (1, 6)


def test_five_zero_hours_same():
    readings = {0: 1.0, 6: 1.0}
    readings.update({h: 0.0 for h in range(1, 6)})
    asm = assess(0, 6, readings)
    assert asm.verdict == "same"


def test_rain_inside_resets_zero_run_same():
    # 两段零雨各 5 小时，中间有雨 → 同场
    readings = {0: 1.0, 12: 1.0, 6: 3.0}
    readings.update({h: 0.0 for h in list(range(1, 6)) + list(range(7, 12))})
    asm = assess(0, 12, readings)
    assert asm.verdict == "same"


def test_two_stretches_one_split_wins():
    # 两个无雨段：第一段 7 小时含缺报，第二段 6 个全零 → 直接 split
    readings = {0: 1.0, 8: 1.0, 15: 1.0}
    readings.update({h: 0.0 for h in (1, 2, 3)})          # 段 1..7 中 4..7 缺报
    readings.update({h: 0.0 for h in range(9, 15)})       # 段 9..14 全零
    asm = assess(0, 15, readings)
    assert asm.verdict == "split"
    assert asm.split_window == (9, 14)


def test_undetermined_single_missing_in_six_window():
    # 窗口 1..6 中只缺 1 个小时，补查清单应恰好 1 个
    readings = {0: 1.0, 7: 1.0}
    readings.update({h: 0.0 for h in (2, 3, 4, 5, 6)})
    asm = assess(0, 7, readings)
    assert asm.verdict == "undetermined"
    assert asm.needed_hours == [(1, 1)]
    assert asm.needed_count == 1


def test_undetermined_long_gap_reports_continuous_ranges():
    # 1..13 全缺报（长断档）→ 一个连续时段，不逐小时展开
    readings = {0: 1.0, 14: 1.0}
    asm = assess(0, 14, readings)
    assert asm.verdict == "undetermined"
    assert asm.needed_hours == [(1, 13)]
    assert asm.needed_count == 13


def test_missing_in_short_stretch_not_needed():
    # 有雨把间隔切成 <6 的小段，段内缺报无需补查即可判 same
    readings = {0: 1.0, 12: 1.0, 5: 1.0}
    # 1..4 缺 4 个（段长 4），6..11 中 6..10 缺 5 个、11 零雨（段长 6）
    readings[11] = 0.0
    asm = assess(0, 12, readings)
    # 段 6..11 长 6 且无连续 6 个已知零 → 需补 6..10；段 1..4 不需要
    assert asm.verdict == "undetermined"
    assert asm.needed_hours == [(6, 10)]


def test_endpoints_must_be_rainy():
    with pytest.raises(ValueError):
        assess(0, 7, {0: 0.0, 7: 1.0})
    with pytest.raises(KeyError):
        assess(0, 7, {7: 1.0})


def _all_known(h1, h2, readings):
    return all(h in readings for h in range(h1 + 1, h2))


@pytest.mark.parametrize("gap", range(1, 12))
def test_bruteforce_minimality_and_decidability(gap):
    """对每个内部小时状态 ∈ {缺报, 零, 有雨} 穷举，验证：
    - 与朴素实现结论一致（全已知时）；
    - undetermined 时补查集 S 保证任意补值都可判定；
    - S 的任何真子集都不能保证可判定（最少性）。"""
    h1, h2 = 0, gap + 1
    states = ("M", "Z", "R")  # missing / zero / rain
    for combo in itertools.product(states, repeat=gap):
        readings = {h1: 1.0, h2: 1.0}
        missing = []
        for i, st in enumerate(combo, start=h1 + 1):
            if st == "Z":
                readings[i] = 0.0
            elif st == "R":
                readings[i] = 2.0
            else:
                missing.append(i)

        asm = assess(h1, h2, readings)
        # 短段缺报点不参与判定，参考实现同样忽略
        ignore = short_segment_missing(h1, h2, readings)

        if _all_known(h1, h2, readings):
            assert asm.verdict == reference_verdict(h1, h2, readings, ignore)
            continue

        if asm.verdict in ("same", "split"):
            # 已有确定结论时，参考实现补全后必须给出同结论
            for fill in itertools.product((0.0, 1.0), repeat=len(missing)):
                full = dict(readings)
                full.update(dict(zip(missing, fill)))
                assert reference_verdict(h1, h2, full, ignore) == asm.verdict
            continue

        # undetermined：needed_hours 覆盖的点集必须恰好等于缺失点的一个子集
        needed_pts = set()
        for s, e in asm.needed_hours:
            needed_pts.update(range(s, e + 1))
        assert needed_pts.issubset(set(missing))
        assert asm.needed_count == len(needed_pts)

        # 性质 1：按 S 补查，任意补值都可判定
        needed_sorted = sorted(needed_pts)
        for fill in itertools.product((0.0, 1.0), repeat=len(needed_sorted)):
            full = dict(readings)
            full.update(dict(zip(needed_sorted, fill)))
            assert reference_verdict(h1, h2, full, ignore) in ("same", "split")

        # 性质 2：S 的任何真子集都不能保证可判定。
        # 构造：子集点全部赋有雨、被去掉的点保持缺报。此时任何“可能的
        # 全零窗口”都会被子集中的有雨点击穿（否则原状态就已确定分场，
        # 与当前 undetermined 矛盾），而缺报点仍在 → 必然仍不可判定。
        def remains_undetermined(sub_points):
            partial = dict(readings)
            partial.update({p: 1.0 for p in sub_points})
            return reference_verdict(h1, h2, partial, ignore) == "undetermined"

        for remove in needed_sorted:
            sub = [p for p in needed_sorted if p != remove]
            if not remains_undetermined(sub):
                pytest.fail(
                    f"补查集非最小：去掉 {remove} 后仍必然可判定，combo={combo}")


def test_interval_representation_does_not_expand():
    # 1000 小时断档：输出仍是单个区间对象，计数等于区间长度
    readings = {0: 1.0, 1001: 1.0}
    asm = assess(0, 1001, readings)
    assert asm.verdict == "undetermined"
    assert asm.needed_hours == [(1, 1000)]
    assert len(asm.needed_hours) == 1
    assert asm.needed_count == 1000


def test_interval_helpers():
    assert normalize([(1, 3), (4, 5), (10, 12)]) == [(1, 5), (10, 12)]
    assert subtract([(1, 10)], [(3, 4), (7, 7)]) == [(1, 2), (5, 6), (8, 10)]
    assert points_to_intervals([1, 2, 3, 7, 8, 12]) == [(1, 3), (7, 8), (12, 12)]
    assert length([(1, 3), (10, 12)]) == 6
