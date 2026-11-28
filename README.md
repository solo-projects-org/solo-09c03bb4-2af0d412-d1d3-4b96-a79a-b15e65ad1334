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
| POST | `/alarms/trace` | **告警反查**：按告警表值圈出候选告警时段，再查本车当时可能装着的轮对（同一快照） |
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

# 告警反查（先跑过 scripts/demo-alarm.sh 后可直接复现）：
# 机车 + 告警表值 + 最高车速 + 两笔已有读数的 UTC 时刻
curl -sS -X POST localhost:8000/alarms/trace \
  -H 'Content-Type: application/json' \
  -d @examples/alarm-trace.json
```

完整端到端演示脚本：`BASE=http://localhost:8000 bash scripts/demo.sh`
（覆盖补读数、首尾相接、更正、缺端待核、倒退待核、重叠回滚、原台账继续供数）。

告警反查演示：`BASE=http://localhost:8000 bash scripts/demo-alarm.sh`
（覆盖告警落在换装前/换装后、候选时段横跨换装点、换装时刻单点命中、
限速压到走不完的待核区段、范围端点非已有读数 422；注意该脚本会整批替换台账）。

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
python3 -m pytest -q                      # 50 个用例
uvicorn app.main:app --reload --port 8000
```

### 告警反查（`POST /alarms/trace`）

请求（与 `examples/alarm-trace.json` 一致，数据同 `scripts/demo-alarm.sh`）：

```json
{
  "locomotive": "DF4-3003",
  "alarm_km": 20250.0,
  "max_speed_kmh": 100.0,
  "from_read_at": "2026-06-01T00:00:00Z",
  "to_read_at": "2026-06-03T00:00:00Z"
}
```

- `from_read_at` / `to_read_at` 必须都是该机车**已有读数**的时刻（否则 422），
  服务只在这两笔之间（含两端）取读数、相邻两两推算，不做逐秒试算。
- 算法不变量：表值单调不降、允许停车、速度不超过 `max_speed_kmh`。
  对相邻读数 `(t0,k0) -> (t1,k1)`，告警值 `A ∈ [k0,k1]` 可能的时刻为
  `[t0 + (A-k0)/v, t1 - (k1-A)/v]`（闭区间，含端点）；即"以限速先到 A，
  再以限速赶到后一笔读数"仍来得及的全部时刻，停车等待落在区间内部。
  `A == k0` 时左端就是 `t0`，`A == k1` 时右端就是 `t1`；`A == k0 == k1`
  时整段都可能。时间用 `Fraction` 精确计算后向外取整到整数微秒。
- 相邻读数**倒退**（`k1 < k0`）或**按限速也走不完**（`(k1-k0)/v > t1-t0`）
  的区段无法判定，列入 `unverifiable_segments`（`km_regression` /
  `speed_exceeded`）待核；但区段两端的实测值仍参与命中：端点值正好等于
  `A` 时就是单点候选。
- 候选时刻合并为闭区间 `candidate_intervals`，单点也保留（`start == end`）。
- 轮对匹配只取**本机车**且与候选时段相交的装车单：装车含起点
  (`loaded_at <= t`)、卸车不含终点 (`t < unloaded_at`)，未卸车单按开口处理。
  返回每台轮对的命中单号、命中片段（`hit_windows`，`end_exclusive` 标明
  片段终点是否被卸车时刻截断）与覆盖情况。
- 同一轮对的多张单（可首尾相接）取并集覆盖**全部**候选时刻；
  覆盖完整且本次查询没有任何待核区段才标 `must_check`，
  其余（漏覆盖或存在待核）标 `possible`，`note` 说明原因。
- 读数和装车单在同一只读快照内读取，`ledger_version` 与结果同源。

## 5. 关键实现说明

- `app/db.py`：WAL、`busy_timeout`、每请求独立连接；`read_tx` 用
  `PRAGMA query_only=ON` 保证快照事务不会升级为写事务；`write_tx` 用
  `BEGIN IMMEDIATE`，异常即回滚。注册了 SQLite 标量函数 `us_of(text)`，
  把规范 UTC 字符串换算为整数微秒，按时刻区间筛选时不受"秒/微秒"
  混精度字符串字典序不等于时间序的影响。
- `app/service.py`：
  - `upsert_reading` 为单行 upsert，复杂度 O(1)；
  - `_overlap_violations` 用一条自连接 SQL 做全量区间重叠检查
    （严格不等号，首尾相接放行；`unloaded_at` 为空用远期哨兵值）；
  - `wheelset_history` 在同一快照内逐单现算公里与待核，未缓存任何派生物，
    读数更正即时反映、无需回填；
  - `trace_alarm` 对相邻读数解析求界（每对读数一次，O(读数对数 + 装车单数)），
    候选区间用整数微秒表示与合并，再按半开区间与并集覆盖判定轮对状态。
- `app/main.py`：进程内写锁串行化写事务，避免同进程多线程写竞争；
  读请求不加锁，WAL 下与写并发。
- 台账版本号 `ledger_version` 仅在装车单成功替换后递增，随每次查询返回，
  便于调用方核对所见状态。

## 6. 边界与未完成项

- 只保留最新已提交状态，`GET .../history?at_version=` 历史版本查询返回 501，
  未做版本快照表。
- 读数按时刻精确匹配，不做时刻容差或区间插值；告警反查的相邻读数推算
  同样是解析边界，不逐秒枚举采样。
- 告警反查的待核区段内只有端点实测值能命中，区段内部时刻不给出候选
  （无可靠依据），因此带待核区段的查询不会产出 `must_check`。
- 未提供装车单/读数的单条删除接口（需求只要求整批替换与读数 upsert）。
- Compose 默认单 worker；水平扩容为多容器时需改用共享存储或把写操作收敛到单实例。
