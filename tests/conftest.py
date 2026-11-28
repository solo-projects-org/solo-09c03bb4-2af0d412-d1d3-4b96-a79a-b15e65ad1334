"""测试夹具：每个用例一个全新的临时 SQLite 库。"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("WHEELSET_DB_PATH", str(db_file))
    conn = db.connect()
    db.init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def client(tmp_db):
    # lifespan 会自建连接；tmp_db 已把环境变量指到临时库。
    with TestClient(app) as c:
        yield c


LOCO = "DF4-1001"
LOCO2 = "DF4-2002"
WS = "WS-777"
WS2 = "WS-888"
POS = "L1"
POS2 = "L2"

T1 = "2026-01-01T08:00:00Z"
T2 = "2026-01-03T08:00:00Z"
T3 = "2026-01-05T08:00:00Z"
T4 = "2026-01-07T08:00:00Z"


def order_no(n: int) -> str:
    return f"MO-{n:04d}"
