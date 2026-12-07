# 降雨同场复核服务

排水组复核两次降雨是否属于同一场降雨的 FastAPI 服务。各测站按 UTC 整点
上报小时雨量，服务存入 SQLite，支持成批补报/更正，并对“同站两个有雨小时”
开复盘单，判定同场、分场，或在读数不足时给出**最少补查小时清单**。

## 判定规则

设同站两个有雨小时为 `h1 < h2`（雨量均 > 0）：

1. 两小时之间（不含端点）出现**连续 6 小时零雨** → **分场** `split`；
2. 否则 → **同场** `same`；
3. 现有读数不足以判定 → **待补查** `undetermined`，返回最少需要补查的小时
   （以连续时段表示）。查回这些读数后，**无论补到零还是有雨，都能得到
   同场或分场的确定结论**。

### 为什么补查清单是“最少且充分”的（区间法，不逐小时展开）

- 已知有雨小时把 `(h1, h2)` 切成若干个“无已知有雨”的连续段；
- **短段（长度 < 6 小时）**：物理上容纳不下 6 小时窗口，段内缺报永不参与
  判定，无需补查；
- **长段（长度 ≥ 6）且已含连续 6 个已知零雨**：已可直接判定分场；
- **其余长段**：段内每一个缺报小时都必须补查。必要性证明：若漏掉某个缺报
  小时 `x`，把其余补查点全部报为有雨、`x` 保持缺报，则该段内任何潜在的
  全零 6 小时窗口要么被有雨点击穿、要么仍含缺报 `x`，结果仍是不可判定。
  因此该段缺报全集是唯一的最小解；各长段相互独立，取并集即为全局最小解。
- 充分性：全部补查后，每个长段要么出现连续 6 零（分场），要么被补回的有雨
  打断（同场），结论必然确定。

所有运算（合并、相交、相减、连续段识别）都在 `[起, 止]` 整数闭区间上进行，
10 万小时断档也只产生单个区间对象（见 `tests/test_large_gap.py`）。

## 数据与接口要点

- 时间一律使用带时区的 UTC 整点（如 `2026-06-01T08:00:00Z`），内部以
  unix 小时序号（整点时间戳 // 3600）存储；
- 读数按 `(station_id, hour)` 唯一，补报为插入、重复报送为更正，每次变更
  都写 `reading_history` 留痕；
- 每个写事务以 `BEGIN IMMEDIATE` 立即取得写锁，并发报送同一 `(站, 小时)`
  时在锁上排队：**先入账为新增、后入账为更正**，回执逐条动作与写入前原值、
  批次台账的新增/更正数全部以同一事务内的实际 upsert 结果为准，不再做
  “先预判后写入”；同值重报记 `unchanged`，照常留历史但新增/更正均不计数。
  回执与批次表的 `accepted` 统一为实际写入变化数（`inserted + corrected`，
  同值重报不计入），每条报送（含同值重报）仍在 `items` 中逐条返回；
- **无效报送整批退回**：批内重复 `(站, 小时)`、负雨量、非整点、重判夹带别站
  数据等，均在单事务内回滚，不写任何数据（含批次行）；
- **任一端点改成零（或缺报）即无法复判**：重判返回 `409`，不产生判定记录；
  若通过批量报送把端点更正为零，报送成功但响应带 `anchor_zero_warnings`；
- 重判支持两种方式：`persist=true` 先入库再以库内最新读数重判并留痕，其入库
  路径与 `/readings/batch` 完全一致（实际写入计数、同样留历史）；
  `persist=false` 只用提交数据试判，不改库、不留判定记录；
- 判定确定（same/split）后单据自动关闭，历次判定可按单查询。

### 旧库批次统计修复（`app/repair.py`）

旧版本在并发或预判偏差下可能把 `batches` 表的新增/更正数记错，但读数与
`reading_history` 始终正确。修复工具按历史留痕重算每批应有统计
（`previous_rain_mm` 为空=新增；非空且新旧值不同=更正；新旧值相同=同值重报，
不计数），**只更新 `batches`，不碰读数、历史、复盘单与判定记录**；每个有差异
的批次一条独立事务、仅在有偏差时写库，因此中断后可直接重跑、天然幂等。

```bash
python -m app.repair --dry-run        # 只核对、打印差异，不写库
python -m app.repair                  # 正式修复
python -m app.repair --db /x/y.db     # 指定库文件（默认取 RAIN_DB_PATH）
```

### 端点一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/readings/batch` | 成批补报/更正（整批事务） |
| GET | `/readings?station_id=&start=&end=` | 查区间读数 |
| GET | `/readings/history?station_id=&hour=` | 单小时更正历史 |
| POST | `/cases` | 对两个有雨小时开复盘单并判定 |
| GET | `/cases/{id}` | 按单号查原判及原补查清单 |
| POST | `/cases/{id}/rejudge` | 用现行已提交雨量重判/试判 |
| GET | `/cases/{id}/judgments` | 该单历次判定 |

交互式文档：服务启动后访问 `/docs`。完整可试请求见
[`examples/api-requests.md`](examples/api-requests.md)，
可执行脚本见 [`examples/demo_requests.py`](examples/demo_requests.py)，
并发报送演示见 [`examples/concurrent_requests.py`](examples/concurrent_requests.py)。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
python examples/demo_requests.py          # 本机直跑（仅用标准库）
python examples/concurrent_requests.py    # 并发报送同一小时的对账演示
# 旧库修复（容器内执行，先 --dry-run 核对）
docker compose exec rain-review python -m app.repair --dry-run
docker compose exec rain-review python -m app.repair
```

SQLite 数据文件位于容器内 `/data/rain.db`，通过命名卷 `rain-data` 持久化，
可用环境变量 `RAIN_DB_PATH` 覆盖路径。

## 本地开发与测试（无 Docker 时）

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
RAIN_DB_PATH=/tmp/rain.db uvicorn app.main:app --reload
pytest            # 44 项测试：判定穷举、10 万小时断档、API 端到端、
                  # 真实 HTTP 并发报送对账、持久化重判台账、旧库修复与幂等
```

## 目录结构

```
app/
  intervals.py   # 闭区间集合运算（不逐小时展开）
  judge.py       # 同场/分场/补查清单核心判定
  times.py       # UTC 整点 <-> 小时序号
  models.py      # Pydantic 模型
  db.py          # SQLite 表结构、写锁事务、按实际 upsert 计数与历史留痕
  repair.py      # 旧库批次统计修复（只改 batches，可中断重跑，含 CLI）
  main.py        # FastAPI 路由
tests/           # 逻辑穷举、API 端到端、长断档压力、并发与修复测试
examples/        # curl 清单、可执行 demo 与并发报送脚本
```

## 未完成/约束说明

- 本环境未安装 Docker 守护进程，Compose 文件沿用标准语法、未在本机实际构建；
  已用本机 uvicorn 完整跑通接口冒烟、并发对账与修复 CLI，容器内命令与
  `docker compose exec` 用法按相同入口给出；
- 未做鉴权/多租户与分页，定位为内网作业服务；
- “连续 6 小时零雨”阈值集中在 `app/judge.py` 的 `ZERO_RUN_HOURS`，
  目前未做成按单可配置项；
- 写事务通过 `BEGIN IMMEDIATE` 串行化，高并发写同一热点小时会在 SQLite
  写锁上排队（连接超时 30s），对内网批量报送场景足够；如未来写吞吐上升，
  可再考虑 WAL 调优或更换数据库。
