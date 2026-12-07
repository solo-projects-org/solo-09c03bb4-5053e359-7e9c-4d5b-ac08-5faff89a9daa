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

## 9. 并发报送同一（站, 小时）

服务端对每个写事务立即上写锁（`BEGIN IMMEDIATE`），并发报送同一缺报小时时
两批在锁上排队：先入账的一批为 `inserted`（`previous_rain_mm=null`），后入账
的一批自动成为 `corrected`，且 `previous_rain_mm` 是先入账写入的原值；批次台账
的 `inserted`/`corrected` 与回执逐条动作严格一致。下面两个请求**同时**发出
（各自独立进程，互不等待）：

```bash
# 终端 A：补报雨量 1.0
curl -s -X POST http://127.0.0.1:8000/readings/batch \
  -H 'Content-Type: application/json' \
  -d '{"source":"report-A","readings":[
    {"station_id":"ST-CONC","hour":"2026-06-03T10:00:00Z","rain_mm":1.0}]}' &

# 终端 B：几乎同时补报同一小时、不同雨量 2.0
curl -s -X POST http://127.0.0.1:8000/readings/batch \
  -H 'Content-Type: application/json' \
  -d '{"source":"report-B","readings":[
    {"station_id":"ST-CONC","hour":"2026-06-03T10:00:00Z","rain_mm":2.0}]}' &
wait
```

可能的一种结果（哪个先拿到锁，哪个就是 `inserted`，与启动顺序无关）：

```json
// 先入账
{"batch_id":10,"accepted":1,"corrected":0,"inserted":1,
 "items":[{"station_id":"ST-CONC","hour":"2026-06-03T10:00:00Z",
           "rain_mm":1.0,"action":"inserted","previous_rain_mm":null}]}
// 后入账：动作 corrected、原值 1.0 不为空，台账 corrected=1
{"batch_id":11,"accepted":1,"corrected":1,"inserted":0,
 "items":[{"station_id":"ST-CONC","hour":"2026-06-03T10:00:00Z",
           "rain_mm":2.0,"action":"corrected","previous_rain_mm":1.0}]}
```

同值重报（新值与现值相同）始终是 `action=unchanged`，历史照常留一条，
但 `inserted`、`corrected` 与 `accepted` 都不增加（该条仍在 `items` 中返回，
`previous_rain_mm` 为写入前原值）。

## 10. 旧库批次统计修复（只改 batches，可中断重跑）

历史版本可能把批次的新增/更正数记错，但 `readings` 与 `reading_history`
始终正确。修复工具按 `reading_history` 重算每个批次的应有统计
（`previous_rain_mm` 为空=新增；非空且新旧值不同=更正；新旧值相同=同值重报，
不计数），只更新 `batches` 表，读数、历史、复盘单、判定记录一律不动。

```bash
# 1) 修复前核对：只打印差异、不写库（建议先备份数据库文件）
cp /var/lib/rain/rain.db /var/lib/rain/rain.db.bak
docker compose exec rain-review python -m app.repair --dry-run
#    或本机：RAIN_DB_PATH=/path/to/rain.db python -m app.repair --dry-run

# 2) 正式修复：每个有差异的批次一条独立事务，已正确的批次不写
docker compose exec rain-review python -m app.repair

# 3) 修复后核对 / 中断后重跑：无差异时输出“无需修复”，可任意重复执行
docker compose exec rain-review python -m app.repair --dry-run
```

修复前后的核对办法（不依赖 sqlite3 CLI，容器内自带 Python）：

```bash
# 修复前：按历史重算的应有统计 vs batches 现值，逐批比对
docker compose exec rain-review python - <<'PY'
import os, sqlite3
conn = sqlite3.connect(os.environ["RAIN_DB_PATH"])
conn.row_factory = sqlite3.Row
expected = {r["batch_id"]: r for r in conn.execute("""
  SELECT batch_id, COUNT(*) item_count,
         SUM(previous_rain_mm IS NULL) inserted,
         SUM(previous_rain_mm IS NOT NULL AND rain_mm != previous_rain_mm) corrected
  FROM reading_history GROUP BY batch_id""")}
for b in conn.execute("SELECT * FROM batches ORDER BY id"):
    e = expected.get(b["id"])
    want = (0, 0, 0) if e is None else (
        e["item_count"], e["inserted"], e["corrected"])
    actual = (b["item_count"], b["inserted"], b["corrected"])
    flag = "OK " if actual == want else "DIFF"
    print(flag, "batch", b["id"], "actual", actual, "expected", want)
conn.close()
PY
```

修复后该脚本对每个批次都应打印 `OK`；读数与历史的行数、内容在修复前后
保持不变（修复只 `UPDATE batches`）。
