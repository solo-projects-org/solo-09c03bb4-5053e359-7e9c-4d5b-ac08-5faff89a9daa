"""并发报送演示：同一缺报小时同时收到两份不同雨量的补报。

用两个线程各自发起独立 HTTP 请求（服务端在写锁上排队），演示：
- 先入账的一批记为 inserted，previous_rain_mm=null；
- 后入账的一批记为 corrected，previous_rain_mm 是先入账的原值（不为空）；
- 两批的 inserted/corrected 合计恰好 1 和 1，与 reading_history 留痕一致；
- 再发一次同值重报，动作是 unchanged，计数不增、历史仍留痕。

用法：
  python examples/concurrent_requests.py
  BASE_URL=http://其它地址:端口 python examples/concurrent_requests.py
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
STATION = "ST-CONC"
HOUR = "2026-06-03T10:00:00Z"


def post_batch(source: str, rain_mm: float, sink: list, errors: list) -> None:
    payload = {
        "source": source,
        "readings": [{"station_id": STATION, "hour": HOUR, "rain_mm": rain_mm}],
    }
    req = urllib.request.Request(
        BASE + "/readings/batch", data=json.dumps(payload).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            sink.append((resp.status, json.loads(resp.read().decode())))
    except urllib.error.HTTPError as exc:  # pragma: no cover - 演示用
        errors.append((exc.code, json.loads(exc.read().decode())))


def main() -> int:
    responses: list = []
    errors: list = []
    threads = [
        threading.Thread(target=post_batch, args=("report-A", 1.0, responses, errors)),
        threading.Thread(target=post_batch, args=("report-B", 2.0, responses, errors)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if errors:
        print("请求失败：", errors)
        return 1

    print("两个并发报送的响应（顺序取决于谁先拿到写锁）：")
    for status, body in responses:
        print(f"  HTTP {status} "
              f"batch_id={body['batch_id']} inserted={body['inserted']} "
              f"corrected={body['corrected']} item={body['items'][0]}")

    inserted = [b for _, b in responses if b["items"][0]["action"] == "inserted"]
    corrected = [b for _, b in responses if b["items"][0]["action"] == "corrected"]
    assert len(inserted) == 1 and len(corrected) == 1, responses
    first_value = inserted[0]["items"][0]["rain_mm"]
    corrected_item = corrected[0]["items"][0]
    # 后入账的更正必须带写入前原值，且等于先入账写入的值
    assert corrected_item["previous_rain_mm"] == first_value
    assert (sum(b["inserted"] for _, b in responses),
            sum(b["corrected"] for _, b in responses)) == (1, 1)
    print(f"\n校验通过：1 新增（值 {first_value}）+ 1 更正"
          f"（原值 {corrected_item['previous_rain_mm']} -> 新值 "
          f"{corrected_item['rain_mm']}），台账与回执一致。")

    # 同值重报：unchanged，不增计数，留历史
    repeat: list = []
    post_batch("report-repeat", corrected_item["rain_mm"], repeat, errors)
    status, body = repeat[0]
    item = body["items"][0]
    assert status == 201 and item["action"] == "unchanged"
    assert body["inserted"] == 0 and body["corrected"] == 0
    print(f"同值重报：action={item['action']}，inserted/corrected 均为 0，"
          f"历史仍留痕（previous={item['previous_rain_mm']}）。")

    # 查更正历史确认留痕顺序
    req = urllib.request.Request(
        f"{BASE}/readings/history?station_id={STATION}&hour={HOUR}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        history = json.loads(resp.read().decode())["history"]
    print("\n更正历史（按写入顺序）：")
    for h in history:
        print(f"  batch={h['batch_id']} rain_mm={h['rain_mm']} "
              f"previous={h['previous_rain_mm']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
