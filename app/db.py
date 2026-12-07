"""SQLite 存储层。

- 雨量读数按 (站, 小时) 唯一；更正保留全量历史；
- 批量报送在单事务内完成，任一环节出错整批回滚（无效报送整批退回）；
- 批次表记录每批报送的受理结果。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

DB_PATH = os.environ.get("RAIN_DB_PATH", "/data/rain.db")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    accepted INTEGER NOT NULL DEFAULT 0,
    corrected INTEGER NOT NULL DEFAULT 0,
    inserted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    station_id TEXT NOT NULL,
    hour INTEGER NOT NULL,
    rain_mm REAL NOT NULL CHECK (rain_mm >= 0),
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (station_id, hour)
);

CREATE TABLE IF NOT EXISTS reading_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id TEXT NOT NULL,
    hour INTEGER NOT NULL,
    rain_mm REAL NOT NULL,
    previous_rain_mm REAL,
    batch_id INTEGER NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_station_hour
    ON reading_history(station_id, hour);

CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id TEXT NOT NULL,
    first_hour INTEGER NOT NULL,
    second_hour INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    created_batch_id INTEGER NOT NULL REFERENCES batches(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_judgments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    batch_id INTEGER REFERENCES batches(id),
    verdict TEXT NOT NULL CHECK (verdict IN ('same', 'split', 'undetermined')),
    reason TEXT NOT NULL,
    split_window_start INTEGER,
    split_window_end INTEGER,
    needed_hours TEXT NOT NULL,
    needed_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_judgments_case ON case_judgments(case_id);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db(path: Optional[str] = None) -> None:
    target = path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    with sqlite3.connect(target) as conn:
        conn.executescript(SCHEMA)


@contextmanager
def connect(path: Optional[str] = None):
    target = path or DB_PATH
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_batch(conn: sqlite3.Connection, source: str, item_count: int,
                 inserted: int, corrected: int) -> int:
    cur = conn.execute(
        "INSERT INTO batches(source, item_count, accepted, corrected, inserted, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (source, item_count, inserted + corrected, corrected, inserted, _now_iso()),
    )
    return int(cur.lastrowid)


def upsert_reading(conn: sqlite3.Connection, station_id: str, hour: int,
                   rain_mm: float, batch_id: int) -> str:
    """插入或更正一条读数，写入历史。返回 inserted / corrected。"""
    row = conn.execute(
        "SELECT rain_mm FROM readings WHERE station_id=? AND hour=?",
        (station_id, hour),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO readings(station_id, hour, rain_mm, batch_id, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (station_id, hour, rain_mm, batch_id, _now_iso()),
        )
        conn.execute(
            "INSERT INTO reading_history(station_id, hour, rain_mm, previous_rain_mm,"
            " batch_id, changed_at) VALUES (?, ?, ?, NULL, ?, ?)",
            (station_id, hour, rain_mm, batch_id, _now_iso()),
        )
        return "inserted"
    previous = float(row["rain_mm"])
    if previous == rain_mm:
        # 同值重复报送：不算插入也不算更正，保留原值，仅记历史
        conn.execute(
            "INSERT INTO reading_history(station_id, hour, rain_mm, previous_rain_mm,"
            " batch_id, changed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (station_id, hour, rain_mm, previous, batch_id, _now_iso()),
        )
        return "unchanged"
    conn.execute(
        "UPDATE readings SET rain_mm=?, batch_id=?, updated_at=?"
        " WHERE station_id=? AND hour=?",
        (rain_mm, batch_id, _now_iso(), station_id, hour),
    )
    conn.execute(
        "INSERT INTO reading_history(station_id, hour, rain_mm, previous_rain_mm,"
        " batch_id, changed_at) VALUES (?, ?, ?, ?, ?, ?)",
        (station_id, hour, rain_mm, previous, batch_id, _now_iso()),
    )
    return "corrected"


def get_readings(conn: sqlite3.Connection, station_id: str,
                 start_hour: int, end_hour: int) -> Dict[int, float]:
    rows = conn.execute(
        "SELECT hour, rain_mm FROM readings"
        " WHERE station_id=? AND hour BETWEEN ? AND ? ORDER BY hour",
        (station_id, start_hour, end_hour),
    ).fetchall()
    return {int(r["hour"]): float(r["rain_mm"]) for r in rows}


def get_history(conn: sqlite3.Connection, station_id: str,
                hour: int) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT batch_id, changed_at, rain_mm, previous_rain_mm"
        " FROM reading_history WHERE station_id=? AND hour=? ORDER BY id",
        (station_id, hour),
    ).fetchall()


def create_case(conn: sqlite3.Connection, station_id: str, first_hour: int,
                second_hour: int, batch_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO cases(station_id, first_hour, second_hour, status,"
        " created_batch_id, created_at) VALUES (?, ?, ?, 'open', ?, ?)",
        (station_id, first_hour, second_hour, batch_id, _now_iso()),
    )
    return int(cur.lastrowid)


def save_judgment(conn: sqlite3.Connection, case_id: int,
                  batch_id: Optional[int], verdict: str, reason: str,
                  split_window: Optional[Tuple[int, int]],
                  needed_hours: str, needed_count: int) -> int:
    sws = swe = None
    if split_window:
        sws, swe = split_window
    cur = conn.execute(
        "INSERT INTO case_judgments(case_id, batch_id, verdict, reason,"
        " split_window_start, split_window_end, needed_hours, needed_count, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (case_id, batch_id, verdict, reason, sws, swe, needed_hours,
         needed_count, _now_iso()),
    )
    return int(cur.lastrowid)


def get_case(conn: sqlite3.Connection, case_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()


def get_latest_judgment(conn: sqlite3.Connection, case_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM case_judgments WHERE case_id=? ORDER BY id DESC LIMIT 1",
        (case_id,),
    ).fetchone()


def get_judgment(conn: sqlite3.Connection, judgment_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM case_judgments WHERE id=?", (judgment_id,)
    ).fetchone()


def close_case(conn: sqlite3.Connection, case_id: int) -> None:
    conn.execute("UPDATE cases SET status='closed' WHERE id=?", (case_id,))
