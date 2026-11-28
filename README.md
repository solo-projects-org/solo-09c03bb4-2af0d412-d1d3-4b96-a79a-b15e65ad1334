# 轮对装车台账与机车累计公里服务

检修组拿到轮对号，可查该轮对历次装车区间、每段走行公里（只取装卸两刻机车累计公里
读数之差）以及待核项（缺读数、读数倒退）。服务用 FastAPI + SQLite（WAL）实现。

## 1. 领域约定

- **机车累计公里读数**：按 `(locomotive, read_at)` 唯一。同一机车同一 UTC 时刻
  再次提交即**更正**，不存在则**补录**；只更新 `readings` 一行，不触碰任何装车单，
  无需重扫该机车全部装车单。
- **装车单**：单号 `order_no` 唯一，记机车、轮位、轮对、装车时刻、卸车时刻
  （未卸车可省略 `unloaded_at`，按开口区间处理）。
- **整批替换**：`PUT /orders/batch` 在一个写事务内清空旧台账并写入新批次，
  随后做**全量**重叠校验；任一冲突即回滚，改单失败时原台账继续供数。
- **重叠规则**：同一轮对、或同一机车同一轮位的任意两单，半开区间
  `[loaded_at, unloaded_at)` 不得相交；**首尾相接允许**（一单卸车时刻等于另一单
  装车时刻不算重叠）。未卸车单以开口区间参与校验。
- **走行公里**：`卸车读数 - 装车读数`，只认同一机车、时刻精确匹配的读数。
  - 缺装车端读数 → 待核 `missing_loaded_reading`；
  - 缺卸车端读数 → 待核 `missing_unloaded_reading`（**缺哪端列哪端**）；
  - 两读数都在但差值为负（表值倒退）→ 待核 `km_regression`，**公里照常计入**；
  - 未卸车单没有卸车端属正常状态，不列为待核、也不计公里。
- **快照一致性**：查询在单个只读事务（WAL 快照、`PRAGMA query_only`）内完成，
  一次响应里的累计公里、待核项、台账版本号必然来自同一已提交状态；更正读数期间
  查询不被阻塞，读到的是最近一次已提交状态。
- 所有时刻必须带时区（如 `Z`、`+08:00`），服务端统一换算为规范 UTC 字符串存储，
  字典序即时间序，SQL 可直接做区间比较。

## 2. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/readings` | 补录/更正一笔读数，请求体见 `examples/reading-upsert.json` |
| GET | `/locomotives/{locomotive}/readings` | 某机车全部读数（按时刻排序） |
| PUT | `/orders/batch` | 装车单整批替换；重叠返回 409 并附 `violations`，原台账不动 |
| GET | `/wheelsets/{wheelset_id}/history` | 轮对历次装车、走行公里合计与待核项（同一快照） |
| GET | `/health` | 健康检查、台账版本号与表行数 |

交互文档：服务启动后访问 `http://localhost:8000/docs`。

### 试跑请求（curl）

```bash
# 补读数（同一 (机车, 时刻) 再发一次即为更正）
curl -sS -X PUT localhost:8000/readings \
  -H 'Content-Type: application/json' \
  -d @examples/reading-upsert.json

# 装车单整批替换
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-batch.json

# 故意制造区间重叠（返回 409，violations 说明冲突的单号与区间）
curl -sS -X PUT localhost:8000/orders/batch \
  -H 'Content-Type: application/json' \
  -d @examples/orders-overlap.json

# 查轮对台账（累计公里 + 待核项来自同一快照）
curl -sS localhost:8000/wheelsets/WS-777/history
```

完整端到端演示脚本：`BASE=http://localhost:8000 bash scripts/demo.sh`
（覆盖补读数、首尾相接、更正、缺端待核、倒退待核、重叠回滚、原台账继续供数）。

## 3. Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f wheelset-api      # Ctrl-C 退出日志
BASE=http://localhost:8000 bash scripts/demo.sh
docker compose down                      # 保留数据卷 wheelset-data
docker compose down -v                   # 连数据卷一并清除
```

- 镜像：`python:3.11-slim` + `uvicorn`（单 worker，容器内 8000 端口）。
- 数据库：容器内 `/data/wheelset.db`，由命名卷 `wheelset-data` 持久化，
  可用环境变量 `WHEELSET_DB_PATH` 覆盖路径。

## 4. 本地开发与自测（无需 Docker）

```bash
python3 -m pytest -q                      # 20 个用例
uvicorn app.main:app --reload --port 8000
```

## 5. 关键实现说明

- `app/db.py`：WAL、`busy_timeout`、每请求独立连接；`read_tx` 用
  `PRAGMA query_only=ON` 保证快照事务不会升级为写事务；`write_tx` 用
  `BEGIN IMMEDIATE`，异常即回滚。
- `app/service.py`：
  - `upsert_reading` 为单行 upsert，复杂度 O(1)；
  - `_overlap_violations` 用一条自连接 SQL 做全量区间重叠检查
    （严格不等号，首尾相接放行；`unloaded_at` 为空用远期哨兵值）；
  - `wheelset_history` 在同一快照内逐单现算公里与待核，未缓存任何派生物，
    读数更正即时反映、无需回填。
- `app/main.py`：进程内写锁串行化写事务，避免同进程多线程写竞争；
  读请求不加锁，WAL 下与写并发。
- 台账版本号 `ledger_version` 仅在装车单成功替换后递增，随每次查询返回，
  便于调用方核对所见状态。

## 6. 边界与未完成项

- 只保留最新已提交状态，`GET .../history?at_version=` 历史版本查询返回 501，
  未做版本快照表。
- 读数按时刻精确匹配，不做时刻容差或区间插值。
- 未提供装车单/读数的单条删除接口（需求只要求整批替换与读数 upsert）。
- Compose 默认单 worker；水平扩容为多容器时需改用共享存储或把写操作收敛到单实例。
