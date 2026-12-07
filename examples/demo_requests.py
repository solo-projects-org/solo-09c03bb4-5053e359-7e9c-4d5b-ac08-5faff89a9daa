"""可直接运行的 API 试跑脚本（标准库 urllib，无需第三方依赖）。

用法：
  python examples/demo_requests.py            # 默认 http://127.0.0.1:8000
  BASE_URL=http://其它地址:端口 python examples/demo_requests.py

覆盖：批量报送 → 开单（undetermined + 补查清单）→ 补零重判分场 →
更正为有雨重判同场 → 端点改零提示无法复判 → 整批退回 → 历史查询。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def show(title, status, body):
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def reading(hour: str, rain: float, station="ST-A01"):
    return {"station_id": station, "hour": hour, "rain_mm": rain}


if __name__ == "__main__":
    # 1) 成批报送：端点有雨，中间缺 01 时，02..06 为零雨
    batch = {
        "source": "station-upload-20260601",
        "readings": [
            reading("2026-06-01T00:00:00Z", 1.2),
            reading("2026-06-01T02:00:00Z", 0.0),
            reading("2026-06-01T03:00:00Z", 0.0),
            reading("2026-06-01T04:00:00Z", 0.0),
            reading("2026-06-01T05:00:00Z", 0.0),
            reading("2026-06-01T06:00:00Z", 0.0),
            reading("2026-06-01T07:00:00Z", 2.4),
        ],
    }
    show("1. 批量报送", *call("POST", "/readings/batch", batch))

    # 2) 开复盘单：01 时缺报 → undetermined，补查清单只有 1 个小时
    case_payload = {
        "station_id": "ST-A01",
        "first_hour": "2026-06-01T00:00:00Z",
        "second_hour": "2026-06-01T07:00:00Z",
    }
    status, case = call("POST", "/cases", case_payload)
    show("2. 开复盘单（缺报，给最少补查清单）", status, case)
    case_id = case["case_id"]

    # 3) 按单号查原判
    show("3. 按单号查询", *call("GET", f"/cases/{case_id}"))

    # 4) 补报 01 时为零雨并持久化重判 → 连续 6 零 → 分场
    show("4. 补零后重判（分场）", *call("POST", f"/cases/{case_id}/rejudge", {
        "persist": True,
        "source": "backfill",
        "readings": [reading("2026-06-01T01:00:00Z", 0.0)],
    }))

    # 5) 把 01 时更正为有雨再重判 → 同场
    show("5. 更正为有雨后重判（同场）", *call("POST", f"/cases/{case_id}/rejudge", {
        "persist": True,
        "source": "correction",
        "readings": [reading("2026-06-01T01:00:00Z", 3.1)],
    }))

    # 6) 试判（不入库）：临时把 01 时改回零雨看结果
    show("6. 非持久化试判（不改库）", *call("POST", f"/cases/{case_id}/rejudge", {
        "persist": False,
        "readings": [reading("2026-06-01T01:00:00Z", 0.0)],
    }))
    show("6b. 试判后库里的原值仍是有雨", *call(
        "GET", "/readings?station_id=ST-A01&start=2026-06-01T01:00:00Z&end=2026-06-01T01:00:00Z"))

    # 7) 端点被更正为零：报送成功但给出无法复判警告，重判被拒
    show("7. 端点改零的报送警告", *call("POST", "/readings/batch", {
        "readings": [reading("2026-06-01T00:00:00Z", 0.0)]}))
    show("7b. 端点为零时重判被拒", *call("POST", f"/cases/{case_id}/rejudge", {
        "readings": [reading("2026-06-01T02:00:00Z", 0.0)]}))

    # 8) 无效报送（批内重复键、负雨量）整批退回
    show("8. 批内重复键整批退回", *call("POST", "/readings/batch", {
        "readings": [
            reading("2026-06-02T00:00:00Z", 1.0),
            reading("2026-06-02T00:00:00Z", 2.0),
        ]}))
    show("8b. 负雨量整批退回", *call("POST", "/readings/batch", {
        "readings": [reading("2026-06-02T00:00:00Z", -0.5)]}))

    # 9) 更正历史
    show("9. 单小时更正历史", *call(
        "GET", "/readings/history?station_id=ST-A01&hour=2026-06-01T01:00:00Z"))

    # 10) 历次判定
    show("10. 单据历次判定", *call("GET", f"/cases/{case_id}/judgments"))
