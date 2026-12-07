# 可试的 API 请求（curl）

启动：

```bash
docker compose up --build -d
# 健康检查
curl -s http://127.0.0.1:8000/health
# 交互式文档
# http://127.0.0.1:8000/docs
```

## 1. 成批补报/更正（单事务，无效整批退回）

```bash
curl -s -X POST http://127.0.0.1:8000/readings/batch \
  -H 'Content-Type: application/json' \
  -d '{
    "source": "station-upload-20260601",
    "readings": [
      {"station_id": "ST-A01", "hour": "2026-06-01T00:00:00Z", "rain_mm": 1.2},
      {"station_id": "ST-A01", "hour": "2026-06-01T02:00:00Z", "rain_mm": 0.0},
      {"station_id": "ST-A01", "hour": "2026-06-01T03:00:00Z", "rain_mm": 0.0},
      {"station_id": "ST-A01", "hour": "2026-06-01T04:00:00Z", "rain_mm": 0.0},
      {"station_id": "ST-A01", "hour": "2026-06-01T05:00:00Z", "rain_mm": 0.0},
      {"station_id": "ST-A01", "hour": "2026-06-01T06:00:00Z", "rain_mm": 0.0},
      {"station_id": "ST-A01", "hour": "2026-06-01T07:00:00Z", "rain_mm": 2.4}
    ]
  }'
```

## 2. 开复盘单（两个同站有雨小时）

```bash
curl -s -X POST http://127.0.0.1:8000/cases \
  -H 'Content-Type: application/json' \
  -d '{
    "station_id": "ST-A01",
    "first_hour":  "2026-06-01T00:00:00Z",
    "second_hour": "2026-06-01T07:00:00Z"
  }'
# 01 时缺报 → verdict=undetermined，needed_hours 给出最少补查小时（连续时段表示）
```

## 3. 按单号查原判及原清单

```bash
curl -s http://127.0.0.1:8000/cases/1
```

## 4. 补报后重判（persist=true：先入库再重判）

```bash
# 补回的小时为零雨 → 连续 6 小时零雨 → 分场
curl -s -X POST http://127.0.0.1:8000/cases/1/rejudge \
  -H 'Content-Type: application/json' \
  -d '{
    "persist": true,
    "source": "backfill",
    "readings": [
      {"station_id": "ST-A01", "hour": "2026-06-01T01:00:00Z", "rain_mm": 0.0}
    ]
  }'

# 同一小时更正为有雨 → 不再存在连续 6 零雨 → 同场
curl -s -X POST http://127.0.0.1:8000/cases/1/rejudge \
  -H 'Content-Type: application/json' \
  -d '{
    "persist": true,
    "source": "correction",
    "readings": [
      {"station_id": "ST-A01", "hour": "2026-06-01T01:00:00Z", "rain_mm": 3.1}
    ]
  }'
```

## 5. 用一份现行雨量试判（persist=false，不改库、不留判定记录）

```bash
curl -s -X POST http://127.0.0.1:8000/cases/1/rejudge \
  -H 'Content-Type: application/json' \
  -d '{
    "persist": false,
    "readings": [
      {"station_id": "ST-A01", "hour": "2026-06-01T01:00:00Z", "rain_mm": 0.0}
    ]
  }'
```

## 6. 端点改成零 → 无法复判（HTTP 409）

```bash
# 先把端点小时更正为零（报送本身成功，响应含 anchor_zero_warnings）
curl -s -X POST http://127.0.0.1:8000/readings/batch \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"station_id":"ST-A01","hour":"2026-06-01T00:00:00Z","rain_mm":0.0}]}'

# 再重判 → 409，提示无法复判，可另开新单
curl -s -X POST http://127.0.0.1:8000/cases/1/rejudge \
  -H 'Content-Type: application/json' \
  -d '{"readings":[{"station_id":"ST-A01","hour":"2026-06-01T02:00:00Z","rain_mm":0.0}]}'
```

## 7. 无效报送整批退回（HTTP 422，库中不写任何数据）

```bash
# 批内同一 (站, 小时) 重复
curl -s -X POST http://127.0.0.1:8000/readings/batch \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
    {"station_id":"ST-A01","hour":"2026-06-02T00:00:00Z","rain_mm":1.0},
    {"station_id":"ST-A01","hour":"2026-06-02T00:00:00Z","rain_mm":2.0}
  ]}'

# 负雨量 / 非整点时间同样 422
```

## 8. 读数查询、更正历史、历次判定

```bash
curl -s 'http://127.0.0.1:8000/readings?station_id=ST-A01&start=2026-06-01T00:00:00Z&end=2026-06-01T07:00:00Z'
curl -s 'http://127.0.0.1:8000/readings/history?station_id=ST-A01&hour=2026-06-01T01:00:00Z'
curl -s http://127.0.0.1:8000/cases/1/judgments
```
