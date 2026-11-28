"""FastAPI 入口：读数、装车单、轮对台账查询。

连接模型：每个请求取独立 SQLite 连接（WAL 支持并发读）；
写事务由进程内写锁串行化，配合 BEGIN IMMEDIATE 避免写冲突。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query
from sqlite3 import Connection

from . import db, service
from .models import (
    AlarmTraceIn,
    AlarmTraceResult,
    Health,
    OrderBatchIn,
    ReadingIn,
    ReadingOut,
    ReplaceResult,
    WheelsetHistory,
)
from .timeutil import TimeError

# 同进程内串行化写事务（uvicorn 单 worker；多 worker 时由 SQLite 写锁兜底）。
_write_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI) -> None:
    # 启动时建表，之后请求各自开连接。
    boot = db.connect()
    db.init_db(boot)
    boot.close()
    yield


app = FastAPI(
    title="轮对装车台账与机车累计公里服务",
    version="1.0.0",
    description=(
        "机车累计公里读数按 (机车, UTC 时刻) 补录/更正；装车单整批替换并做"
        "区间重叠校验；按轮对查询历次装车走行公里与待核区间，单次响应来自同一快照。"
    ),
    lifespan=lifespan,
)


def get_conn() -> Iterator[Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/health", response_model=Health, tags=["meta"])
def health(conn: Connection = Depends(get_conn)) -> Health:
    with db.read_tx(conn) as c:
        return Health(**service.health_stats(c))


@app.put(
    "/readings",
    response_model=ReadingOut,
    status_code=200,
    tags=["readings"],
    summary="按 (机车, UTC 时刻) 补录或更正一笔累计公里读数",
)
def put_reading(
    payload: ReadingIn, conn: Connection = Depends(get_conn)
) -> ReadingOut:
    try:
        with _write_lock, db.write_tx(conn) as w:
            return service.upsert_reading(w, payload)
    except TimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get(
    "/locomotives/{locomotive}/readings",
    response_model=list[ReadingOut],
    tags=["readings"],
    summary="查某台机车的全部累计公里读数",
)
def get_readings(
    locomotive: str, conn: Connection = Depends(get_conn)
) -> list[ReadingOut]:
    with db.read_tx(conn) as c:
        return service.list_readings(c, locomotive)


@app.put(
    "/orders/batch",
    response_model=ReplaceResult,
    tags=["orders"],
    summary="装车单整批替换（替换后全量校验，重叠即回滚）",
)
def put_order_batch(
    payload: OrderBatchIn, conn: Connection = Depends(get_conn)
) -> ReplaceResult:
    try:
        with _write_lock, db.write_tx(conn) as w:
            return service.replace_orders(w, payload.orders)
    except TimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except service.LedgerError as exc:
        # 写事务已回滚，原台账完好，照常用原台账供数。
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "violations": exc.violations},
        ) from exc


@app.post(
    "/alarms/trace",
    response_model=AlarmTraceResult,
    tags=["alarms"],
    summary="按告警表值反查可能的告警时段与当时可能装着的本车轮对（同一快照）",
)
def post_alarm_trace(
    payload: AlarmTraceIn, conn: Connection = Depends(get_conn)
) -> AlarmTraceResult:
    try:
        with db.read_tx(conn) as c:
            return service.trace_alarm(c, payload)
    except TimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except service.TraceWindowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get(
    "/wheelsets/{wheelset_id}/history",
    response_model=WheelsetHistory,
    tags=["wheelsets"],
    summary="轮对历次装车走行公里与待核区间（同一已提交快照）",
)
def get_wheelset_history(
    wheelset_id: str,
    at_version: int | None = Query(default=None, description="预留：按台账版本号查询"),
    conn: Connection = Depends(get_conn),
) -> WheelsetHistory:
    if at_version is not None:
        # 当前实现只保留最新已提交状态；快照版本号留待后续扩展。
        raise HTTPException(
            status_code=501,
            detail="按历史版本查询暂未实现，请省略 at_version 查询最新已提交状态",
        )
    with db.read_tx(conn) as c:
        return service.wheelset_history(c, wheelset_id)
