"""SQLite 连接与建表。

并发模型：WAL + busy_timeout，每请求独立连接。
- 读：BEGIN 快照事务 + PRAGMA query_only 禁止升级为写，整段读到同一已提交状态；
  WAL 下读不阻塞写，更正读数期间查询照常返回最近一次已提交状态。
- 写：BEGIN IMMEDIATE 取写锁（应用层另有写锁串行化），校验失败即 ROLLBACK，
  原台账不动。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

DEFAULT_DB_PATH = "/data/wheelset.db"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _us_of(text: str | None) -> int | None:
    """规范 UTC 字符串 → 自 Unix 纪元的整数微秒（SQL 函数 us_of）。

    规范字符串在秒/微秒两种精度混存时字典序不等价于时间序，
    需要按时刻区间筛选时用本函数换算后比较。
    """
    if text is None:
        return None
    dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    delta = dt - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    locomotive TEXT NOT NULL,
    read_at     TEXT NOT NULL,
    km          REAL NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (locomotive, read_at)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,
    locomotive  TEXT NOT NULL,
    wheel_pos   TEXT NOT NULL,
    wheelset_id TEXT NOT NULL,
    loaded_at   TEXT NOT NULL,
    unloaded_at TEXT,
    updated_at  TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_orders_wheelset ON orders(wheelset_id, loaded_at);
CREATE INDEX IF NOT EXISTS idx_orders_loco_pos ON orders(locomotive, wheel_pos, loaded_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    # 调用时再读环境变量，方便测试按用例切换独立库文件。
    path = db_path or os.environ.get("WHEELSET_DB_PATH", DEFAULT_DB_PATH)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    # FastAPI 线程池/测试门户可能在不同线程复用连接；SQLite 自身有互斥，
    # 事务边界由本模块显式管理，故关闭同线程检查。
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function("us_of", 1, _us_of, deterministic=True)
    conn.execute(f"PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('ledger_version', '0')"
    )


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """只读快照事务：整段返回的数据都来自同一个已提交状态。

    query_only 在连接级禁止任何写操作，保证快照事务不会被意外升级为写事务；
    WAL 下读不阻塞写、写不阻塞读，读数更正期间查询照常返回旧已提交状态。
    """
    conn.execute("PRAGMA query_only = ON")
    conn.execute("BEGIN")
    try:
        conn.execute("SELECT 1 FROM meta LIMIT 1")  # 取得读快照
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA query_only = OFF")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """串行写事务：异常即回滚，保证失败台账维持原状。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
