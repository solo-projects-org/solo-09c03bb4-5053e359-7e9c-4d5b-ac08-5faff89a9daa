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
- **无效报送整批退回**：批内重复 `(站, 小时)`、负雨量、非整点、重判夹带别站
  数据等，均在单事务内回滚，不写任何数据；
- **任一端点改成零（或缺报）即无法复判**：重判返回 `409`，不产生判定记录；
  若通过批量报送把端点更正为零，报送成功但响应带 `anchor_zero_warnings`；
- 重判支持两种方式：`persist=true` 先入库再以库内最新读数重判并留痕；
  `persist=false` 只用提交数据试判，不改库、不留判定记录；
- 判定确定（same/split）后单据自动关闭，历次判定可按单查询。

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
可执行脚本见 [`examples/demo_requests.py`](examples/demo_requests.py)。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
python examples/demo_requests.py          # 本机直跑（仅用标准库）
```

SQLite 数据文件位于容器内 `/data/rain.db`，通过命名卷 `rain-data` 持久化，
可用环境变量 `RAIN_DB_PATH` 覆盖路径。

## 本地开发与测试（无 Docker 时）

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
RAIN_DB_PATH=/tmp/rain.db uvicorn app.main:app --reload
pytest            # 39 项测试，含判定规则穷举证明与 10 万小时断档压力测试
```

## 目录结构

```
app/
  intervals.py   # 闭区间集合运算（不逐小时展开）
  judge.py       # 同场/分场/补查清单核心判定
  times.py       # UTC 整点 <-> 小时序号
  models.py      # Pydantic 模型
  db.py          # SQLite 表结构、事务、历史留痕
  main.py        # FastAPI 路由
tests/           # 逻辑穷举测试、API 端到端测试、长断档压力测试
examples/        # curl 清单与可执行 demo 脚本
```

## 未完成/约束说明

- 本环境未安装 Docker，Compose 文件已按标准语法编写但未在本机实际构建，
  仅以 uvicorn 直接启动完成了全量接口冒烟；
- 未做鉴权/多租户与分页，定位为内网作业服务；
- “连续 6 小时零雨”阈值集中在 `app/judge.py` 的 `ZERO_RUN_HOURS`，
  目前未做成按单可配置项。
