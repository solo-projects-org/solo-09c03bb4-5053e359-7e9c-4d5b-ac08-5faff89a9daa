"""旧库批次统计修复。

背景：修复前的版本在批量报送/持久化重判时，先“预判”每条读数是新增还是
更正，再登记批次统计；并发报送同一 (站, 小时) 或预判与实际写入不一致时，
``batches`` 表的 inserted/corrected/accepted 会记错，但读数本身与
``reading_history`` 留痕始终是正确的。

修复思路（只写批次统计，不碰读数、历史、复盘单、判定记录）：

- ``reading_history`` 中每条留痕对应当批次实际处理的一条读数：
  - ``previous_rain_mm IS NULL`` → 该批把这条读数**新增**入库；
  - 非空且 ``rain_mm != previous_rain_mm`` → 该批实际发生**更正**；
  - 非空且两值相等 → 同值重报，新增/更正均不计（历史照常保留）。
- 据此按 batch_id 聚合出每批应有的 item_count / inserted / corrected /
  accepted，与 ``batches`` 现值比对，只更新确实有偏差的批次。
- 每个批次一条独立事务、仅在有差异时写库：中断后重跑时，已修正的批次
  不再产生差异、自然跳过，整个修复可安全重跑且天然幂等。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import List, Optional

from . import db

# 从历史留痕重算每个批次的应有统计。
# history 一行 = 该批处理的一条读数；同值重报（previous 非空且两值相等）
# 只留痕，不计入 inserted/corrected。
RECOMPUTE_SQL = """
SELECT
    h.batch_id AS batch_id,
    COUNT(*) AS item_count,
    SUM(CASE WHEN h.previous_rain_mm IS NULL THEN 1 ELSE 0 END) AS inserted,
    SUM(CASE WHEN h.previous_rain_mm IS NOT NULL
              AND h.rain_mm != h.previous_rain_mm THEN 1 ELSE 0 END) AS corrected
FROM reading_history h
GROUP BY h.batch_id
"""

# 单批次版本（修复事务内对该批重新核对，避免修复期间又有新留痕）。
RECOMPUTE_ONE_SQL = """
SELECT
    COUNT(*) AS item_count,
    SUM(CASE WHEN previous_rain_mm IS NULL THEN 1 ELSE 0 END) AS inserted,
    SUM(CASE WHEN previous_rain_mm IS NOT NULL
              AND rain_mm != previous_rain_mm THEN 1 ELSE 0 END) AS corrected
FROM reading_history
WHERE batch_id = ?
"""


@dataclass
class BatchStatDiff:
    batch_id: int
    source: str
    before: tuple  # (item_count, inserted, corrected, accepted)
    after: tuple


def _expected_for_batch(conn: sqlite3.Connection, batch_id: int):
    row = conn.execute(RECOMPUTE_ONE_SQL, (batch_id,)).fetchone()
    if row is None or row["item_count"] in (None, 0):
        return 0, 0, 0
    return (int(row["item_count"]), int(row["inserted"] or 0),
            int(row["corrected"] or 0))


def find_stat_diffs(path: Optional[str] = None) -> List[BatchStatDiff]:
    """对照历史留痕，找出所有批次统计与实际写入不一致的批次（只读）。"""
    target = path or db.DB_PATH
    diffs: List[BatchStatDiff] = []
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        expected = {
            int(r["batch_id"]): (
                int(r["item_count"]),
                int(r["inserted"] or 0),
                int(r["corrected"] or 0),
            )
            for r in conn.execute(RECOMPUTE_SQL)
        }
        batches = conn.execute(
            "SELECT id, source, item_count, inserted, corrected, accepted"
            " FROM batches ORDER BY id"
        ).fetchall()
        for b in batches:
            bid = int(b["id"])
            item_count, inserted, corrected = expected.get(bid, (0, 0, 0))
            accepted = inserted + corrected
            after = (item_count, inserted, corrected, accepted)
            before = (int(b["item_count"]), int(b["inserted"]),
                      int(b["corrected"]), int(b["accepted"]))
            if before != after:
                diffs.append(BatchStatDiff(
                    batch_id=bid, source=str(b["source"]),
                    before=before, after=after))
    finally:
        conn.close()
    return diffs


def repair_batch_stats(path: Optional[str] = None,
                       dry_run: bool = False) -> List[BatchStatDiff]:
    """按历史留痕校正 batches 统计列。

    dry_run=True 时只返回差异清单、不写库。正式修复时每个批次一条独立
    事务，仅更新有差异的批次；中断后重跑，已修正的批次不再出现在差异
    清单中，因此可安全重复执行。
    """
    diffs = find_stat_diffs(path)
    if dry_run:
        return diffs
    target = path or db.DB_PATH
    for diff in diffs:
        # 独立事务 + 立即写锁：修复期间与正常报送互斥，避免边修边写
        conn = sqlite3.connect(target, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            # 以历史为准重新核对一次，防止修复期间该批又有新留痕
            re_item, re_ins, re_cor = _expected_for_batch(conn, diff.batch_id)
            re_acc = re_ins + re_cor
            conn.execute(
                "UPDATE batches SET item_count=?, inserted=?, corrected=?,"
                " accepted=? WHERE id=?",
                (re_item, re_ins, re_cor, re_acc, diff.batch_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return diffs


def _format_tuple(values: tuple) -> str:
    item_count, inserted, corrected, accepted = values
    return (f"item_count={item_count}, inserted={inserted}, "
            f"corrected={corrected}, accepted={accepted}")


def main(argv: Optional[List[str]] = None) -> int:
    """命令行入口：核对并修复旧库批次统计。

    用法：
      python -m app.repair                # 正式修复 RAIN_DB_PATH 指向的库
      python -m app.repair --dry-run      # 只核对、打印差异，不写库
      python -m app.repair --db /x/y.db   # 指定数据库文件
    """
    import argparse

    parser = argparse.ArgumentParser(description="按 reading_history 校正 batches 统计")
    parser.add_argument("--db", default=None, help="SQLite 文件路径（默认取 RAIN_DB_PATH）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只核对并打印差异，不写任何数据")
    args = parser.parse_args(argv)

    path = args.db
    if path is None:
        path = db.DB_PATH
    print(f"数据库：{path}")
    diffs = repair_batch_stats(path, dry_run=True)
    if not diffs:
        print("核对结果：所有批次统计与历史留痕一致，无需修复。")
        return 0

    print(f"核对结果：{len(diffs)} 个批次统计有偏差"
          f"（顺序为 item_count / inserted / corrected / accepted）：")
    for d in diffs:
        print(f"  批次 #{d.batch_id} source={d.source!r}")
        print(f"    现值: {_format_tuple(d.before)}")
        print(f"    应为: {_format_tuple(d.after)}")

    if args.dry_run:
        print("\ndry-run：未写库。去掉 --dry-run 执行正式修复。")
        return 0

    repair_batch_stats(path, dry_run=False)
    # 修复后再核对一遍，确认清零
    remain = find_stat_diffs(path)
    if remain:
        print(f"\n修复后仍有 {len(remain)} 个批次不一致，请检查：")
        for d in remain:
            print(f"  批次 #{d.batch_id}: {_format_tuple(d.before)}"
                  f" -> {_format_tuple(d.after)}")
        return 1
    print(f"\n已修复 {len(diffs)} 个批次，复核全部一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
