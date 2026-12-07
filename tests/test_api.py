"""API 端到端测试：每用例独立临时 SQLite。"""
from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.mkdtemp(prefix="rain_test_")
os.environ["RAIN_DB_PATH"] = os.path.join(_tmp, "test.db")

from app import db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    path = tempfile.mktemp(prefix="rain_case_", suffix=".db", dir=_tmp)
    old = db.DB_PATH
    db.DB_PATH = path
    db.init_db(path)
    with TestClient(app) as c:
        yield c
    db.DB_PATH = old
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def iso(hour: int) -> str:
    return f"2026-06-01T{hour:02d}:00:00Z"


def reading(station: str, hour: int, rain: float):
    return {"station_id": station, "hour": iso(hour), "rain_mm": rain}


# ------------------------------------------------------------- batch / 存储

def test_batch_insert_and_correction_history(client):
    r = client.post("/readings/batch", json={
        "source": "test",
        "readings": [reading("S1", 0, 1.0), reading("S1", 1, 0.0), reading("S1", 2, 2.0)],
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["inserted"] == 3 and body["corrected"] == 0

    r = client.post("/readings/batch", json={
        "source": "fix", "readings": [reading("S1", 1, 0.5)]
    })
    assert r.status_code == 201
    body = r.json()
    assert body["corrected"] == 1 and body["items"][0]["previous_rain_mm"] == 0.0

    r = client.get("/readings/history", params={"station_id": "S1", "hour": iso(1)})
    hist = r.json()["history"]
    assert [h["rain_mm"] for h in hist] == [0.0, 0.5]
    assert hist[1]["previous_rain_mm"] == 0.0


def test_batch_duplicate_key_whole_batch_rejected(client):
    r = client.post("/readings/batch", json={
        "readings": [reading("S1", 0, 1.0), reading("S1", 0, 2.0)]
    })
    assert r.status_code == 422
    r = client.get("/readings", params={"station_id": "S1",
                                        "start": iso(0), "end": iso(5)})
    assert r.json() == []  # 整批退回，库中无数据


def test_batch_same_value_resubmit_is_unchanged(client):
    client.post("/readings/batch", json={"readings": [reading("S1", 0, 1.0)]})
    r = client.post("/readings/batch", json={"readings": [reading("S1", 0, 1.0)]})
    assert r.status_code == 201
    body = r.json()
    # 同值重报不产生写入变化：新增/更正/accepted 均为 0，但条目仍逐条返回
    assert body["inserted"] == 0 and body["corrected"] == 0
    assert body["accepted"] == 0
    assert body["items"][0]["action"] == "unchanged"
    # 历史仍留痕（两条），读数不变
    hist = client.get("/readings/history",
                      params={"station_id": "S1", "hour": iso(0)}).json()["history"]
    assert len(hist) == 2


def test_batch_invalid_rain_negative_rejected(client):
    r = client.post("/readings/batch", json={
        "readings": [reading("S1", 0, -1.0)]
    })
    assert r.status_code == 422


def test_other_station_data_does_not_interfere(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        *[reading("S1", h, 0.0) for h in range(1, 7)],
        reading("S2", 3, 9.9),  # 别的站在同一时段有雨，不应影响 S1
    ]})
    r = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    })
    assert r.json()["verdict"] == "split"


# ------------------------------------------------------------- 开单/判定

def test_open_case_split_and_closes(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        *[reading("S1", h, 0.0) for h in range(1, 7)],
    ]})
    r = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    })
    assert r.status_code == 201
    body = r.json()
    assert body["verdict"] == "split" and body["status"] == "closed"
    assert body["split_window"] == {"start": iso(1), "end": iso(6), "hours": 6}

    r = client.get(f"/cases/{body['case_id']}")
    assert r.json()["verdict"] == "split"  # 按单号查原判


def test_open_case_undetermined_and_needed_ranges(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 14, 1.0),
        reading("S1", 2, 0.0), reading("S1", 3, 0.0),
    ]})
    r = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(14)
    })
    body = r.json()
    assert body["verdict"] == "undetermined" and body["status"] == "open"
    # 长段 1..13，已知零雨 2,3；缺 1,4..13 → 连续时段 [1,1] 与 [4,13]
    assert body["needed_hours"] == [
        {"start": iso(1), "end": iso(1), "hours": 1},
        {"start": iso(4), "end": iso(13), "hours": 10},
    ]
    assert body["needed_count"] == 11


def test_open_case_requires_rainy_endpoints(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 3, 0.0),
    ]})
    r = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(3)
    })
    assert r.status_code == 422


def test_case_not_found(client):
    assert client.get("/cases/999").status_code == 404


# ------------------------------------------------------------- 补报后重判

def test_backfill_then_rejudge_split_and_same(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        reading("S1", 2, 0.0), reading("S1", 3, 0.0),
        reading("S1", 4, 0.0), reading("S1", 5, 0.0), reading("S1", 6, 0.0),
    ]})
    case_id = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    }).json()["case_id"]

    # 补查小时 1：补零 → 连续 6 零 → 分场
    r = client.post(f"/cases/{case_id}/rejudge", json={
        "persist": True, "readings": [reading("S1", 1, 0.0)]
    })
    assert r.status_code == 200
    assert r.json()["verdict"] == "split"

    # 同一单：把小时 1 更正为有雨 → 同场（重判历史保留两次）
    r = client.post("/readings/batch", json={"readings": [reading("S1", 1, 3.2)]})
    assert r.status_code == 201
    r = client.post(f"/cases/{case_id}/rejudge", json={
        "persist": True, "readings": [reading("S1", 1, 3.2)]
    })
    assert r.json()["verdict"] == "same"

    history = client.get(f"/cases/{case_id}/judgments").json()["judgments"]
    assert [j["verdict"] for j in history] == ["undetermined", "split", "same"]


def test_rejudge_without_persist_does_not_modify_db(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        *[reading("S1", h, 0.0) for h in range(2, 7)],
    ]})
    case_id = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    }).json()["case_id"]

    r = client.post(f"/cases/{case_id}/rejudge", json={
        "persist": False, "readings": [reading("S1", 1, 0.0)]
    })
    assert r.json()["verdict"] == "split"
    # 未入库：直接查读数仍缺小时 1，原判定仍 undetermined
    readings = client.get("/readings", params={
        "station_id": "S1", "start": iso(0), "end": iso(7)}).json()
    assert all(x["hour"] != iso(1) for x in readings)
    assert client.get(f"/cases/{case_id}").json()["verdict"] == "undetermined"


def test_endpoint_corrected_to_zero_blocks_rejudge(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        *[reading("S1", h, 0.0) for h in range(1, 7)],
    ]})
    case_id = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    }).json()["case_id"]

    # 重判数据把端点改成零 → 409 无法复判
    r = client.post(f"/cases/{case_id}/rejudge", json={
        "persist": False, "readings": [reading("S1", 0, 0.0)]
    })
    assert r.status_code == 409
    assert "无法复判" in r.json()["detail"]

    # 入库方式把端点更正为零：批量报送成功但带 warning，重判同样被拒
    r = client.post("/readings/batch", json={"readings": [reading("S1", 0, 0.0)]})
    assert r.status_code == 201
    assert any("无法复判" in w for w in r.json()["anchor_zero_warnings"])
    r = client.post(
        f"/cases/{case_id}/rejudge", json={"readings": [reading("S1", 2, 0.0)]})
    assert r.status_code == 409


def test_rejudge_rejects_other_station_batch(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0),
        *[reading("S1", h, 0.0) for h in range(1, 7)],
    ]})
    case_id = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    }).json()["case_id"]
    r = client.post(f"/cases/{case_id}/rejudge", json={
        "readings": [reading("S2", 1, 0.0)]
    })
    assert r.status_code == 422


def test_rejudge_duplicate_in_submission_rejected(client):
    client.post("/readings/batch", json={"readings": [
        reading("S1", 0, 1.0), reading("S1", 7, 1.0)]})
    case_id = client.post("/cases", json={
        "station_id": "S1", "first_hour": iso(0), "second_hour": iso(7)
    }).json()["case_id"]
    r = client.post(f"/cases/{case_id}/rejudge", json={"readings": [
        reading("S1", 1, 0.0), reading("S1", 1, 1.0)]})
    assert r.status_code == 422


def test_non_integer_hour_rejected(client):
    r = client.post("/readings/batch", json={"readings": [{
        "station_id": "S1", "hour": "2026-06-01T08:30:00Z", "rain_mm": 1.0}]})
    assert r.status_code == 422
