"""服务层测试：重叠校验、待核计算、读数更正的局部性、快照语义。"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app import db, service
from app.models import OrderIn, ReadingIn
from app.timeutil import parse_utc

from .conftest import LOCO, LOCO2, POS, POS2, T1, T2, T3, T4, WS, WS2, order_no


def _order(n, loco=LOCO, pos=POS, ws=WS, loaded=T1, unloaded=T2):
    return OrderIn(
        order_no=order_no(n),
        locomotive=loco,
        wheel_pos=pos,
        wheelset_id=ws,
        loaded_at=parse_utc(loaded, "loaded_at"),
        unloaded_at=parse_utc(unloaded, "unloaded_at") if unloaded else None,
    )


def _reading(loco, ts, km):
    return ReadingIn(
        locomotive=loco, read_at=parse_utc(ts, "read_at"), km=km
    )


# ---------- 基本走行公里与待核 ----------

def test_happy_path_km_is_endpoint_difference(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1520.5))
        result = service.replace_orders(c, [_order(1)])
        assert result.replaced_orders == 1
        assert result.ledger_version == 1

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.record_count == 1
    assert hist.confirmed_km_total == pytest.approx(520.5)
    assert hist.pending_count == 0
    rec = hist.records[0]
    assert rec.km == pytest.approx(520.5)
    assert rec.pending == []


def test_missing_each_end_listed_separately(tmp_db):
    # 只给装车端，缺卸车端
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.replace_orders(c, [_order(1)])
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.pending_count == 1
    assert hist.pending_items[0].reason == "missing_unloaded_reading"
    assert hist.records[0].km is None
    assert hist.confirmed_km_total == 0.0

    # 换成只有卸车端（缺装车端）
    with db.write_tx(tmp_db) as c:
        c.execute("DELETE FROM readings")
        service.upsert_reading(c, _reading(LOCO, T2, 2000.0))
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    reasons = {p.reason for p in hist.pending_items}
    assert reasons == {"missing_loaded_reading"}
    assert hist.records[0].km is None


def test_regression_km_still_counted_and_flagged(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 2000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1980.0))  # 倒退 20
        service.replace_orders(c, [_order(1), _order(2, ws=WS, loaded=T3, unloaded=T4)])
        service.upsert_reading(c, _reading(LOCO, T3, 1980.0))
        service.upsert_reading(c, _reading(LOCO, T4, 2080.0))  # 正常 +100

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.pending_count == 1
    assert hist.pending_items[0].reason == "km_regression"
    # 倒退单 -20 照常计入：-20 + 100 = 80
    assert hist.confirmed_km_total == pytest.approx(80.0)
    by_no = {r.order_no: r for r in hist.records}
    assert by_no[order_no(1)].km == pytest.approx(-20.0)
    assert by_no[order_no(1)].pending == ["km_regression"]
    assert by_no[order_no(2)].pending == []


def test_open_order_unloaded_end_not_pending(tmp_db):
    # 未卸车：只查装车端读数，不把缺卸车端当待核，也不计公里
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 500.0))
        service.replace_orders(c, [_order(1, unloaded=None)])
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.records[0].unloaded_at is None
    assert hist.pending_count == 0
    assert hist.confirmed_km_total == 0.0

    # 未卸车且连装车端读数也没有 -> 仍要列缺装车端
    with db.write_tx(tmp_db) as c:
        c.execute("DELETE FROM readings")
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert [p.reason for p in hist.pending_items] == ["missing_loaded_reading"]


# ---------- 重叠校验 ----------

def test_touching_intervals_allowed(tmp_db):
    # 首尾相接：单1 [T1,T2)，单2 [T2,T3)
    with db.write_tx(tmp_db) as c:
        result = service.replace_orders(
            c,
            [_order(1, loaded=T1, unloaded=T2), _order(2, loaded=T2, unloaded=T3)],
        )
    assert result.replaced_orders == 2


def test_touching_on_both_dims_and_three_chain(tmp_db):
    # 同一轮对三连单首尾相接；同时同机车同轮位也相接，均应放行
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, loaded=T1, unloaded=T2),
                _order(2, loaded=T2, unloaded=T3),
                _order(3, loaded=T3, unloaded=T4),
            ],
        )
    # 越过相接点一秒即重叠：单1 卸车晚于单2 装车 -> 拒绝
    bad = [
        _order(1, loaded=T1, unloaded="2026-01-03T08:00:01Z"),
        _order(2, loaded=T2, unloaded=T3),
    ]
    with pytest.raises(service.LedgerError):
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)


def test_wheelset_overlap_rejected_and_rolled_back(tmp_db):
    # 先落一份合法台账
    with db.write_tx(tmp_db) as c:
        service.replace_orders(c, [_order(1, loaded=T1, unloaded=T2)])

    bad = [_order(1, loaded=T1, unloaded=T2), _order(2, loaded=T1, unloaded=T3)]
    with pytest.raises(service.LedgerError) as ei:
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)
    assert len(ei.value.violations) == 1
    assert "轮对" in ei.value.violations[0]

    # 回滚后原台账仍在
    with db.read_tx(tmp_db) as c:
        n = c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        assert n == 1
        hist = service.wheelset_history(c, WS)
    assert [r.order_no for r in hist.records] == [order_no(1)]
    assert service.get_version(c) == 1


def test_same_loco_same_position_overlap_rejected(tmp_db):
    # 不同轮对但同一机车同一轮位重叠
    bad = [
        _order(1, ws=WS, loaded=T1, unloaded=T3),
        _order(2, ws=WS2, loaded=T2, unloaded=T4),
    ]
    with pytest.raises(service.LedgerError) as ei:
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)
    assert any("轮位" in v for v in ei.value.violations)
    with db.read_tx(tmp_db) as c:
        assert c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"] == 0


def test_different_positions_do_not_conflict(tmp_db):
    # 同机车不同轮位可重叠
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, pos=POS, ws=WS, loaded=T1, unloaded=T3),
                _order(2, pos=POS2, ws=WS2, loaded=T2, unloaded=T4),
            ],
        )


def test_open_interval_overlaps_with_next_mount(tmp_db):
    # 开口区间（未卸车）与后续装车冲突
    bad = [
        _order(1, loaded=T1, unloaded=None),
        _order(2, loaded=T2, unloaded=T3),
    ]
    with pytest.raises(service.LedgerError):
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)


# ---------- 读数更正的局部性 ----------

def test_correct_reading_touches_only_reading_row(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1500.0))
        service.replace_orders(c, [_order(1)])

    before = dict(
        tmp_db.execute("SELECT * FROM orders WHERE order_no=?", (order_no(1),)).fetchone()
    )

    # 更正装车时刻读数（只改 readings 一行）
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1100.0))

    after = dict(
        tmp_db.execute("SELECT * FROM orders WHERE order_no=?", (order_no(1),)).fetchone()
    )
    assert after == before, "装车单行不应因读数更正而变化"

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.records[0].loaded_km == 1100.0
    assert hist.records[0].km == pytest.approx(400.0)

    # 再补一笔其它时刻读数，仍不影响装车单表行数
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T3, 1600.0))
    with db.read_tx(tmp_db) as c:
        assert c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"] == 1


def test_upsert_same_key_updates_in_place(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T1, 1234.0))
        rows = c.execute(
            "SELECT km FROM readings WHERE locomotive=? AND read_at=?",
            (LOCO, "2026-01-01T08:00:00Z"),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["km"] == 1234.0


def test_non_utc_input_normalized(tmp_db):
    # 带 +08:00 偏移的时刻应换算成同一 UTC 键
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(
            c,
            ReadingIn(
                locomotive=LOCO,
                read_at=parse_utc("2026-01-01T16:00:00+08:00", "read_at"),
                km=10.0,
            ),
        )
        row = c.execute(
            "SELECT read_at FROM readings WHERE locomotive=?", (LOCO,)
        ).fetchone()
    assert row["read_at"] == "2026-01-01T08:00:00Z"


# ---------- 快照与并发 ----------

def test_read_not_blocked_by_open_write_transaction(tmp_db):
    # 写事务开启未提交期间，读仍返回旧的已提交状态
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.replace_orders(c, [_order(1)])

    tmp_db.execute("BEGIN IMMEDIATE")
    try:
        tmp_db.execute(
            "INSERT INTO readings(locomotive, read_at, km, updated_at) "
            "VALUES(?,?,?,?)",
            (LOCO2, T1, 9.0, "stamp"),
        )
        # 另开连接做只读查询，应看到提交前状态且不被阻塞
        ro = db.connect(tmp_db.execute("PRAGMA database_list").fetchone()["file"])
        with db.read_tx(ro) as rc:
            stats = service.health_stats(rc)
            # 未提交的第 2 笔读数不可见，仍只看到已提交的 1 笔
            assert stats["reading_count"] == 1
            assert stats["order_count"] == 1
        ro.close()
    finally:
        tmp_db.execute("ROLLBACK")


def test_history_snapshot_consistent_under_concurrent_correction(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1500.0))
        service.replace_orders(c, [_order(1)])

    errors: list[Exception] = []
    seen: list[tuple[int, float]] = []

    def reader() -> None:
        try:
            ro = db.connect(
                tmp_db.execute("PRAGMA database_list").fetchone()["file"]
            )
            for _ in range(20):
                with db.read_tx(ro) as rc:
                    hist = service.wheelset_history(rc, WS)
                    # 快照内：版本号与公里数必然自洽
                    # （T1 读数 1000/1100/1200 对应差值 500/400/300）
                    seen.append((hist.ledger_version, hist.confirmed_km_total))
                    assert hist.confirmed_km_total in (500.0, 400.0, 300.0)
            ro.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    for km in (1100.0, 1200.0, 1000.0):
        with db.write_tx(tmp_db) as c:
            service.upsert_reading(c, _reading(LOCO, T1, km))
    t.join()
    assert not errors
    assert seen
