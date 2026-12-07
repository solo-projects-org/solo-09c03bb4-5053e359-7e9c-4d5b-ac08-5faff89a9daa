"""并发报送与旧库批次统计修复的测试。

- 用进程内 uvicorn + 真实 HTTP 请求制造并发，覆盖 SQLite 写锁排队路径；
- 直接构造“记错统计”的旧库，验证修复脚本按 reading_history 校正、
  只写 batches 且中断可重跑。
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

_tmp = tempfile.mkdtemp(prefix="rain_conc_")

from app import db, times  # noqa: E402
from app.main import app  # noqa: E402
from app.repair import find_stat_diffs, repair_batch_stats  # noqa: E402


def iso(hour: int) -> str:
    return f"2026-06-01T{hour:02d}:00:00Z"


def hidx(hour: int) -> int:
    """接口用的是 ISO 时间，库内存 unix 小时序号，原始 SQL 需用序号。"""
    from datetime import datetime
    return times.dt_to_hour(
        datetime.fromisoformat(iso(hour).replace("Z", "+00:00")))


def reading(station: str, hour: int, rain: float):
    return {"station_id": station, "hour": iso(hour), "rain_mm": rain}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _ServerHandle:
    def __init__(self, base_url: str, db_path: str):
        self.base_url = base_url
        self.db_path = db_path

    def connect(self):
        """显式按本服务库路径开连接，避免依赖全局 db.DB_PATH。"""
        return db.connect(self.db_path)

    def post(self, path: str, payload: dict):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base_url + path, data=data, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def get(self, path: str):
        with urllib.request.urlopen(self.base_url + path, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())


@pytest.fixture()
def server():
    """在后台线程启动一个指向独立临时库的真实 uvicorn 服务。"""
    path = tempfile.mktemp(prefix="rain_srv_", suffix=".db", dir=_tmp)
    old = db.DB_PATH
    db.DB_PATH = path
    db.init_db(path)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port,
                            log_level="warning", lifespan="on")
    server_obj = uvicorn.Server(config)
    thread = threading.Thread(target=server_obj.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            time.sleep(0.1)
    else:  # pragma: no cover - 启动失败保护
        raise RuntimeError("测试用 uvicorn 未能在时限内启动")
    try:
        yield _ServerHandle(f"http://127.0.0.1:{port}", path)
    finally:
        server_obj.should_exit = True
        thread.join(timeout=10)
        db.DB_PATH = old
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass


def _batch_payload(source: str, station: str, hour: int, rain: float):
    return {"source": source, "readings": [reading(station, hour, rain)]}


def _fetch_batches(conn):
    return {
        int(r["id"]): (int(r["item_count"]), int(r["inserted"]),
                       int(r["corrected"]), int(r["accepted"]))
        for r in conn.execute(
            "SELECT id, item_count, inserted, corrected, accepted"
            " FROM batches ORDER BY id")
    }


# ------------------------------------------------------------- 并发报送

def test_concurrent_batches_same_missing_hour_counts_actual_changes(server):
    """同一缺报小时并发收到两份不同雨量：一批新增、一批更正，
    回执动作/原值与批次台账都必须与实际写入一致。"""
    results: list = []
    errors: list = []

    def send(source, rain):
        try:
            results.append(server.post(
                "/readings/batch", _batch_payload(source, "S1", 5, rain)))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=send, args=("report-A", 1.0))
    t2 = threading.Thread(target=send, args=("report-B", 2.0))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert not errors
    assert len(results) == 2
    assert all(status == 201 for status, _ in results), results

    # 哪条请求先拿到写锁不确定，按动作而非提交顺序校验
    inserted_bodies = [b for _, b in results
                       if b["items"][0]["action"] == "inserted"]
    corrected_bodies = [b for _, b in results
                        if b["items"][0]["action"] == "corrected"]
    assert len(inserted_bodies) == 1 and len(corrected_bodies) == 1
    inserted_body, corrected_body = inserted_bodies[0], corrected_bodies[0]
    first_value = inserted_body["items"][0]["rain_mm"]

    # 先入账：新增（原值 None，计数 inserted=1）
    assert (inserted_body["inserted"], inserted_body["corrected"]) == (1, 0)
    assert inserted_body["items"][0]["previous_rain_mm"] is None
    # 后入账：更正（原值不得为空，且恰为先入账写入的值；计数 corrected=1）
    assert (corrected_body["inserted"], corrected_body["corrected"]) == (0, 1)
    assert corrected_body["items"][0]["previous_rain_mm"] == first_value
    final_value = corrected_body["items"][0]["rain_mm"]

    with server.connect() as conn:
        row = conn.execute(
            "SELECT rain_mm FROM readings WHERE station_id=? AND hour=?",
            ("S1", hidx(5))).fetchone()
        assert float(row["rain_mm"]) == final_value  # 现值为后入账雨量
        batches = _fetch_batches(conn)
        hist = conn.execute(
            "SELECT rain_mm, previous_rain_mm FROM reading_history"
            " WHERE station_id=? AND hour=? ORDER BY id",
            ("S1", hidx(5))).fetchall()

    # 台账合计：恰好 1 新增、1 更正
    totals = [sum(col) for col in zip(*batches.values())]
    assert tuple(totals[1:]) == (1, 1, 2)  # inserted, corrected, accepted
    # 历史留痕：先插入（previous NULL）后更正（previous=先入账值）
    assert [(float(h["rain_mm"]),
             None if h["previous_rain_mm"] is None
             else float(h["previous_rain_mm"])) for h in hist] == [
        (first_value, None), (final_value, first_value)]


def test_concurrent_same_value_resubmit_keeps_history_no_counts(server):
    """并发同值重报：留历史，但 inserted/corrected 都不增加。"""
    status, first = server.post(
        "/readings/batch", _batch_payload("base", "S2", 8, 3.3))
    assert status == 201

    results: list = []

    def send():
        results.append(server.post(
            "/readings/batch", _batch_payload("repeat", "S2", 8, 3.3)))

    threads = [threading.Thread(target=send) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(results) == 3
    for status, body in results:
        assert status == 201
        assert body["inserted"] == 0 and body["corrected"] == 0
        item = body["items"][0]
        assert item["action"] == "unchanged"
        assert item["previous_rain_mm"] == 3.3

    with server.connect() as conn:
        batches = _fetch_batches(conn)
        hist_count = conn.execute(
            "SELECT COUNT(*) AS n FROM reading_history"
            " WHERE station_id=? AND hour=?", ("S2", hidx(8))).fetchone()["n"]
    # 1 次新增 + 3 次同值重报：历史 4 条；新增合计 1、更正合计 0
    assert hist_count == 4
    assert tuple(
        [sum(col) for col in zip(*batches.values())][1:3]) == (1, 0)


# ----------------------------------------------------- 持久化重判台账

def test_persisted_rejudge_batch_stats_match_actual_writes(server):
    # 先开单：端点有雨、中段缺报
    server.post("/readings/batch", {"readings": [
        reading("S3", 0, 1.0), reading("S3", 7, 1.0),
        *[reading("S3", h, 0.0) for h in range(2, 7)],
    ]})
    _, case = server.post("/cases", {
        "station_id": "S3", "first_hour": iso(0), "second_hour": iso(7)})
    case_id = case["case_id"]

    # 持久化重判补报缺失小时 1（新增）
    status, body = server.post(f"/cases/{case_id}/rejudge", {
        "persist": True, "source": "backfill",
        "readings": [reading("S3", 1, 0.0)]})
    assert status == 200 and body["verdict"] == "split"
    backfill_batch = body["persisted_batch_id"]

    # 再持久化重判把小时 1 更正为有雨（更正）
    status, body = server.post(f"/cases/{case_id}/rejudge", {
        "persist": True, "source": "correction",
        "readings": [reading("S3", 1, 2.5)]})
    assert status == 200 and body["verdict"] == "same"
    correction_batch = body["persisted_batch_id"]

    # 同值再重判一次：unchanged，不计数但留痕
    status, body = server.post(f"/cases/{case_id}/rejudge", {
        "persist": True, "source": "repeat",
        "readings": [reading("S3", 1, 2.5)]})
    assert status == 200
    repeat_batch = body["persisted_batch_id"]

    with server.connect() as conn:
        batches = _fetch_batches(conn)
    # (item_count, inserted, corrected, accepted)
    assert batches[backfill_batch] == (1, 1, 0, 1)
    assert batches[correction_batch] == (1, 0, 1, 1)
    assert batches[repeat_batch] == (1, 0, 0, 0)


# ------------------------------------------------------------- 旧库修复

def _make_legacy_db(path: str):
    """造一个统计记错的旧库：读数与历史正确，batches 统计错误。"""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
        item_count INTEGER NOT NULL, accepted INTEGER NOT NULL DEFAULT 0,
        corrected INTEGER NOT NULL DEFAULT 0, inserted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL);
    CREATE TABLE readings (
        station_id TEXT NOT NULL, hour INTEGER NOT NULL, rain_mm REAL NOT NULL,
        batch_id INTEGER NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (station_id, hour));
    CREATE TABLE reading_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, station_id TEXT NOT NULL,
        hour INTEGER NOT NULL, rain_mm REAL NOT NULL,
        previous_rain_mm REAL, batch_id INTEGER NOT NULL,
        changed_at TEXT NOT NULL);
    """)
    # 批次 1：两条新增（历史 previous 均为 NULL），旧库却记错为 1 新增 1 更正
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('b1',2,2,1,1,'t')")
    # 批次 2：一条更正（1.0 -> 2.0），旧库却错记成新增
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('b2',1,1,0,1,'t')")
    # 批次 3：一条同值重报（2.0 -> 2.0），正确统计应为全 0，旧库错记为更正
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('b3',1,1,1,0,'t')")
    # 批次 4：统计本来就正确（一条新增）
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('b4',1,1,0,1,'t')")

    hist = [
        ("S", 1, 1.0, None, 1), ("S", 2, 0.0, None, 1),       # b1 新增 x2
        ("S", 1, 2.0, 1.0, 2),                                # b2 更正
        ("S", 1, 2.0, 2.0, 3),                                # b3 同值重报
        ("S", 3, 5.0, None, 4),                               # b4 新增
    ]
    conn.executemany(
        "INSERT INTO reading_history(station_id,hour,rain_mm,"
        "previous_rain_mm,batch_id,changed_at) VALUES(?,?,?,?,?,'t')", hist)
    conn.executemany(
        "INSERT INTO readings(station_id,hour,rain_mm,batch_id,updated_at)"
        " VALUES(?,?,?,?,'t')", [
            ("S", 1, 2.0, 3), ("S", 2, 0.0, 1), ("S", 3, 5.0, 4)])
    conn.commit()
    conn.close()


def test_repair_recomputes_batch_stats_from_history_only():
    path = tempfile.mktemp(prefix="rain_legacy_", suffix=".db", dir=_tmp)
    _make_legacy_db(path)

    diffs = find_stat_diffs(path)
    assert sorted(d.batch_id for d in diffs) == [1, 2, 3]  # 批次 4 本就正确
    by_id = {d.batch_id: d for d in diffs}
    # (item_count, inserted, corrected, accepted)
    assert by_id[1].after == (2, 2, 0, 2)
    assert by_id[2].after == (1, 0, 1, 1)
    assert by_id[3].after == (1, 0, 0, 0)

    repaired = repair_batch_stats(path)
    assert sorted(d.batch_id for d in repaired) == [1, 2, 3]

    # 修复后无差异；再跑一次（模拟中断后重跑）也没有任何批次需要写
    assert find_stat_diffs(path) == []
    assert repair_batch_stats(path) == []

    import sqlite3
    conn = sqlite3.connect(path)
    try:
        rows = {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(
            "SELECT id,item_count,inserted,corrected,accepted"
            " FROM batches ORDER BY id")}
        # 读数与历史未被修复动作改动
        n_readings = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        n_history = conn.execute(
            "SELECT COUNT(*) FROM reading_history").fetchone()[0]
    finally:
        conn.close()
    assert rows == {1: (2, 2, 0, 2), 2: (1, 0, 1, 1),
                    3: (1, 0, 0, 0), 4: (1, 1, 0, 1)}
    assert n_readings == 3 and n_history == 5


def test_repair_dry_run_writes_nothing():
    path = tempfile.mktemp(prefix="rain_legacy_dry_", suffix=".db", dir=_tmp)
    _make_legacy_db(path)
    import sqlite3
    before = sqlite3.connect(path).execute(
        "SELECT id,item_count,inserted,corrected,accepted"
        " FROM batches ORDER BY id").fetchall()
    diffs = repair_batch_stats(path, dry_run=True)
    assert len(diffs) == 3
    after = sqlite3.connect(path).execute(
        "SELECT id,item_count,inserted,corrected,accepted"
        " FROM batches ORDER BY id").fetchall()
    assert before == after


def test_repair_treats_zero_history_system_batch_as_all_zero():
    """无历史留痕的系统批次（如 case-open）应有统计全 0：
    本就为 0 时不动它；若被污染成非 0，则校正回 0。"""
    import sqlite3
    path = tempfile.mktemp(prefix="rain_sys_", suffix=".db", dir=_tmp)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE batches (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 " source TEXT, item_count INT, accepted INT DEFAULT 0,"
                 " corrected INT DEFAULT 0, inserted INT DEFAULT 0,"
                 " created_at TEXT)")
    conn.execute("CREATE TABLE reading_history (id INTEGER PRIMARY KEY,"
                 " station_id TEXT, hour INT, rain_mm REAL,"
                 " previous_rain_mm REAL, batch_id INT, changed_at TEXT)")
    # 批次 1：干净的系统批次（全 0，无历史）；批次 2：被污染的系统批次
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('case-open',0,0,0,0,'t')")
    conn.execute("INSERT INTO batches(source,item_count,accepted,corrected,"
                 "inserted,created_at) VALUES('case-open',2,2,1,1,'t')")
    conn.commit()
    conn.close()

    diffs = find_stat_diffs(path)
    assert [d.batch_id for d in diffs] == [2]
    assert diffs[0].after == (0, 0, 0, 0)

    repair_batch_stats(path)
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(
            "SELECT id,item_count,inserted,corrected,accepted"
            " FROM batches ORDER BY id").fetchall()
    finally:
        conn.close()
    assert rows == [(1, 0, 0, 0, 0), (2, 0, 0, 0, 0)]
    # 再跑无差异
    assert find_stat_diffs(path) == []


def test_repair_cli_dry_run_and_apply(capsys, monkeypatch):
    from app import repair
    path = tempfile.mktemp(prefix="rain_cli_", suffix=".db", dir=_tmp)
    _make_legacy_db(path)

    rc = repair.main(["--db", path, "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "dry-run" in out
    assert "3 个批次统计有偏差" in out

    rc = repair.main(["--db", path])
    out = capsys.readouterr().out
    assert rc == 0 and "已修复 3 个批次" in out

    rc = repair.main(["--db", path])
    out = capsys.readouterr().out
    assert rc == 0 and "无需修复" in out
