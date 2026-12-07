"""长断档压力测试：验证全程区间运算、不逐小时展开。"""
import time

from app.judge import assess


def test_huge_gap_uses_intervals_not_expansion():
    big = 100_000
    readings = {0: 1.0, big + 1: 5.0}  # 中间 10 万小时全部缺报

    start = time.perf_counter()
    asm = assess(0, big + 1, readings)
    elapsed = time.perf_counter() - start

    assert asm.verdict == "undetermined"
    # 输出是单个连续时段，而不是 10 万个小时对象
    assert asm.needed_hours == [(1, big)]
    assert len(asm.needed_hours) == 1
    assert asm.needed_count == big
    assert elapsed < 1.0  # 区间运算应在毫秒级完成

    # 补回中段一个有雨点后，变成两个长断档（仍以两个时段表示）
    readings[big // 2] = 2.0
    asm2 = assess(0, big + 1, readings)
    assert asm2.verdict == "undetermined"
    assert asm2.needed_hours == [(1, big // 2 - 1), (big // 2 + 1, big)]
    assert asm2.needed_count == big - 1


def test_huge_known_zero_run_splits_instantly():
    big = 100_000
    # 全部已知：用区间构造零雨段，不逐小时填字典也能快速判定
    readings = {0: 1.0, big + 1: 5.0}
    # 只放一个零雨区间的首尾采样不足以判定，这里直接用稀疏已知点：
    # 在第 10 小时放零雨、第 11..16 也放零雨形成连续 6 零窗口
    for h in range(10, 16):
        readings[h] = 0.0
    asm = assess(0, big + 1, readings)
    assert asm.verdict == "split"
    assert asm.split_window == (10, 15)
