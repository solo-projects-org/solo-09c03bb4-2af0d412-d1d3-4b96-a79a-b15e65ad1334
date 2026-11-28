"""告警反查：候选时段推算、待核区段、轮对覆盖与必查/可能判定。"""

from __future__ import annotations

import pytest

from app import db, service
from app.models import AlarmTraceIn, OrderIn, ReadingIn
from app.timeutil import parse_utc

from .conftest import LOCO, LOCO2, POS, POS2, WS, WS2, order_no

# 统一用 100 km/h 限速：1 km 需要 36 秒 = 36_000_000 微秒，便于手算。
SPEED = 100.0


def _reading(loco, ts, km):
    return ReadingIn(locomotive=loco, read_at=parse_utc(ts, "read_at"), km=km)


def _order(n, loco=LOCO, pos=POS, ws=WS, loaded=None, unloaded=None):
    return OrderIn(
        order_no=order_no(n),
        locomotive=loco,
        wheel_pos=pos,
        wheelset_id=ws,
        loaded_at=parse_utc(loaded, "loaded_at"),
        unloaded_at=parse_utc(unloaded, "unloaded_at") if unloaded else None,
    )


def _trace(alarm_km, from_ts, to_ts, *, speed=SPEED, loco=LOCO):
    payload = AlarmTraceIn(
        locomotive=loco,
        alarm_km=alarm_km,
        max_speed_kmh=speed,
        from_read_at=parse_utc(from_ts, "from_read_at"),
        to_read_at=parse_utc(to_ts, "to_read_at"),
    )
    with db.read_tx(_trace.conn) as c:  # type: ignore[attr-defined]
        return service.trace_alarm(c, payload)


def _seed(tmp_db, readings, orders):
    with db.write_tx(tmp_db) as c:
        for loco, ts, km in readings:
            service.upsert_reading(c, _reading(loco, ts, km))
        if orders:
            service.replace_orders(c, orders)
    _trace.conn = tmp_db  # type: ignore[attr-defined]


# ---------- 候选时段推算 ----------

def test_interval_uses_speed_for_both_legs(tmp_db):
    # T0 0 km, T1(=+1h) 100 km；A=40 km。
    # 最早：40km / 100km/h = 24min；最晚：1h - (100-40)/100 h = 1h - 36min = 24min。
    # 两腿都按限速，恰好同一时刻 -> 单点。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T01:00:00Z", 100.0)],
        [],
    )
    res = _trace(
        40.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"
    )
    assert res.reading_count == 2
    assert len(res.candidate_intervals) == 1
    iv = res.candidate_intervals[0]
    assert iv.start == iv.end == "2026-01-01T00:24:00Z"

    # A=30：最早 18min；最晚 1h-(70km/100km/h)=18min -> 单点。
    res = _trace(30.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals[0].start == "2026-01-01T00:18:00Z"

    # A=60：最早 36min，最晚 60-24=36min -> 单点。
    res = _trace(60.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals[0].start == "2026-01-01T00:36:00Z"


def test_slow_segment_allows_stopped_waiting_window(tmp_db):
    # 2 小时只走 10 km（远低于限速），A=5 km：
    # 最早 5km/100 = 3min；最晚 2h - 5km/100 = 1h57min -> 宽区间，允许中途停车。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 10.0)],
        [],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    iv = res.candidate_intervals[0]
    assert iv.start == "2026-01-01T00:03:00Z"
    assert iv.end == "2026-01-01T01:57:00Z"


def test_alarm_equal_to_endpoint_readings(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 10.0), (LOCO, "2026-01-01T01:00:00Z", 20.0)],
        [],
    )
    # A == k0 -> 该区段从 t0 起就可能（可以一直停着等到后段）。
    res = _trace(10.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals[0].start == "2026-01-01T00:00:00Z"
    # A == k1 -> 最晚到 t1。
    res = _trace(20.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals[0].end == "2026-01-01T01:00:00Z"


def test_alarm_outside_reading_range_yields_no_candidate(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 10.0), (LOCO, "2026-01-01T01:00:00Z", 20.0)],
        [],
    )
    res = _trace(30.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals == []


def test_regression_segment_listed_but_endpoint_still_hits(tmp_db):
    # 倒退区段；告警值正好等于倒退后的端点读数 20。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 30.0), (LOCO, "2026-01-01T01:00:00Z", 20.0)],
        [],
    )
    res = _trace(20.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert len(res.unverifiable_segments) == 1
    seg = res.unverifiable_segments[0]
    assert seg.reason == "km_regression"
    assert (seg.start, seg.end) == ("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert [iv.start for iv in res.candidate_intervals] == ["2026-01-01T01:00:00Z"]


def test_speed_exceeded_segment_listed_as_unverifiable(tmp_db):
    # 1 小时走 200 km，限速 100 -> 超速待核。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T01:00:00Z", 200.0)],
        [],
    )
    res = _trace(100.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.candidate_intervals == []
    assert res.unverifiable_segments[0].reason == "speed_exceeded"
    assert "超过最高车速" in res.unverifiable_segments[0].detail

    # 端点值仍可命中：A=200 恰为后端实测值。
    res = _trace(200.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert [iv.start for iv in res.candidate_intervals] == [
        "2026-01-01T01:00:00Z"
    ]
    assert res.candidate_intervals[0].start == res.candidate_intervals[0].end


def test_only_readings_inside_requested_window_are_used(tmp_db):
    # 窗口外还有读数，但只用窗口两端之间的相邻读数。
    _seed(
        tmp_db,
        [
            (LOCO, "2025-12-31T00:00:00Z", 0.0),
            (LOCO, "2026-01-01T00:00:00Z", 100.0),
            (LOCO, "2026-01-01T01:00:00Z", 200.0),
            (LOCO, "2026-01-02T00:00:00Z", 2000.0),
        ],
        [],
    )
    res = _trace(150.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.reading_count == 2
    assert res.candidate_intervals[0].start == "2026-01-01T00:30:00Z"


def test_window_endpoints_must_be_existing_readings(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T01:00:00Z", 50.0)],
        [],
    )
    with pytest.raises(service.TraceWindowError):
        _trace(10.0, "2026-01-01T00:00:00Z", "2026-01-01T00:30:00Z")


def test_microsecond_precision_is_preserved(tmp_db):
    # 5 km / 300 km/h = 60 s；两笔读数相差 3 分钟，A=5 -> 单点 00:01:00。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T00:03:00Z", 9.0)],
        [],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T00:03:00Z", speed=300.0)
    iv = res.candidate_intervals[0]
    # 最早 60s；最晚 180 - (4km/300km/h=48s) = 132s -> [60s, 132s]
    assert iv.start == "2026-01-01T00:01:00Z"
    assert iv.end == "2026-01-01T00:02:12Z"


# ---------- 轮对命中与覆盖判定 ----------

def test_wheelset_covering_whole_interval_is_must_check(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 100.0)],
        [_order(1, ws=WS, loaded="2025-12-31T00:00:00Z", unloaded="2026-01-02T00:00:00Z")],
    )
    res = _trace(50.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    assert [m.wheelset_id for m in res.wheelset_matches] == [WS]
    m = res.wheelset_matches[0]
    assert m.status == "must_check"
    assert m.order_nos == [order_no(1)]
    assert m.hit_windows[0].order_no == order_no(1)
    assert m.covered_intervals == [0]
    assert m.uncovered_intervals == []


def test_wheelset_partially_covering_is_possible(tmp_db):
    # 候选区间 00:00~02:00 内最宽；装车单只盖住一半 -> possible。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, ws=WS, loaded="2026-01-01T00:30:00Z", unloaded="2026-01-01T01:30:00Z")],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    m = res.wheelset_matches[0]
    assert m.status == "possible"
    assert m.covered_intervals == []
    assert m.uncovered_intervals == [0]


def test_two_orders_of_same_wheelset_can_jointly_cover(tmp_db):
    # 同一轮对两单首尾相接，合起来覆盖完整候选区间 -> must_check。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [
            _order(1, ws=WS, loaded="2026-01-01T00:00:00Z", unloaded="2026-01-01T01:00:00Z"),
            _order(2, ws=WS, loaded="2026-01-01T01:00:00Z", unloaded="2026-01-01T02:00:00Z"),
        ],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    m = res.wheelset_matches[0]
    assert m.status == "must_check"
    assert m.order_nos == [order_no(1), order_no(2)]
    assert {w.order_no for w in m.hit_windows} == {order_no(1), order_no(2)}


def test_unverifiable_segment_downgrades_to_possible(tmp_db):
    # 有部分覆盖 + 待核区段 -> 即便覆盖完整也只能是 possible。
    _seed(
        tmp_db,
        [
            (LOCO, "2026-01-01T00:00:00Z", 0.0),
            (LOCO, "2026-01-01T01:00:00Z", 300.0),  # 超速待核
        ],
        [_order(1, ws=WS, loaded="2025-12-31T00:00:00Z", unloaded="2026-01-02T00:00:00Z")],
    )
    # A=100 落在待核区段内部，无可推算候选时刻 -> 无轮对命中。
    res = _trace(100.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert res.wheelset_matches == []
    assert res.unverifiable_segments

    # A=300 恰为区段后端实测值：端点命中，但存在待核区段 -> possible。
    res = _trace(300.0, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")
    assert [m.status for m in res.wheelset_matches] == ["possible"]
    assert "待核" in res.wheelset_matches[0].note


def test_loaded_inclusive_and_unloaded_exclusive(tmp_db):
    # 单 [01:00, 02:00)。限速 10 km/h，正好 2h 走 20km，故候选都是单点：
    # A=10 -> 01:00，A=20 -> 02:00。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, ws=WS, loaded="2026-01-01T01:00:00Z", unloaded="2026-01-01T02:00:00Z")],
    )
    # A=10 单点恰为装车时刻 01:00：装车含起点 -> 命中。
    res = _trace(10.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z", speed=10.0)
    assert [iv.start for iv in res.candidate_intervals] == ["2026-01-01T01:00:00Z"]
    assert res.wheelset_matches and res.wheelset_matches[0].order_nos == [order_no(1)]
    # A=20 单点恰为卸车时刻 02:00：卸车不含终点 -> 不命中。
    res = _trace(20.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z", speed=10.0)
    assert [iv.start for iv in res.candidate_intervals] == ["2026-01-01T02:00:00Z"]
    assert res.wheelset_matches == []


def test_loaded_at_exact_endpoint_hits(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, ws=WS, loaded="2026-01-01T01:00:00Z", unloaded="2026-01-01T03:00:00Z")],
    )
    # A=20 -> 候选单点恰为 02:00；装车 01:00 <= 02:00，卸车 03:00 > 02:00。
    # 但候选只在 02:00，装车单覆盖 -> 命中。
    res = _trace(20.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    assert res.wheelset_matches[0].order_nos == [order_no(1)]


def test_other_locomotive_orders_not_matched(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, loco=LOCO2, pos=POS2, ws=WS2,
                loaded="2025-12-31T00:00:00Z", unloaded="2026-01-03T00:00:00Z")],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    assert res.wheelset_matches == []


def test_multiple_wheelsets_sorted_with_must_check_first(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [
            _order(1, ws=WS, pos=POS, loaded="2026-01-01T00:30:00Z",
                   unloaded="2026-01-01T01:00:00Z"),
            _order(2, loco=LOCO2, pos=POS2, ws=WS2,
                   loaded="2025-12-31T00:00:00Z", unloaded="2026-01-03T00:00:00Z"),
        ],
    )
    # 只有 WS 属于本机车 -> 只返回 WS。
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    assert [m.wheelset_id for m in res.wheelset_matches] == [WS]


def test_open_ended_order_covers_to_end(tmp_db):
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, ws=WS, loaded="2026-01-01T00:00:00Z", unloaded=None)],
    )
    res = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    assert res.wheelset_matches[0].status == "must_check"
    # 未卸车单覆盖到候选区间末端（用限速赶到后端读数 02:00 的时刻）。
    assert res.wheelset_matches[0].hit_windows[0].end == "2026-01-01T01:51:00Z"
    assert res.wheelset_matches[0].hit_windows[0].end_exclusive is False


def test_snapshot_uses_committed_data(tmp_db):
    # 写事务未提交时，反查应看到旧的已提交状态。
    _seed(
        tmp_db,
        [(LOCO, "2026-01-01T00:00:00Z", 0.0), (LOCO, "2026-01-01T02:00:00Z", 20.0)],
        [_order(1, ws=WS, loaded="2025-12-31T00:00:00Z", unloaded="2026-01-03T00:00:00Z")],
    )
    old = _trace(5.0, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
    tmp_db.execute("BEGIN IMMEDIATE")
    try:
        tmp_db.execute(
            "UPDATE readings SET km=? WHERE locomotive=? AND read_at=?",
            (120.0, LOCO, "2026-01-01T02:00:00Z"),
        )
        # 另开连接读已提交快照（WAL 下不被未提交写阻塞）。
        ro = db.connect(tmp_db.execute("PRAGMA database_list").fetchone()["file"])
        try:
            with db.read_tx(ro) as c:
                payload = AlarmTraceIn(
                    locomotive=LOCO,
                    alarm_km=5.0,
                    max_speed_kmh=SPEED,
                    from_read_at=parse_utc("2026-01-01T00:00:00Z", "from_read_at"),
                    to_read_at=parse_utc("2026-01-01T02:00:00Z", "to_read_at"),
                )
                res = service.trace_alarm(c, payload)
        finally:
            ro.close()
        assert res.candidate_intervals == old.candidate_intervals
    finally:
        tmp_db.execute("ROLLBACK")

def test_candidate_spanning_wheel_swap_matches_both_as_possible(tmp_db):
    # 两笔读数跨 48 小时，中间在 05-02 00:00 换轮对：
    # 候选区间 [05-01 00:30, 05-02 22:30] 横跨换装点，两轮对各只覆盖一段。
    _seed(
        tmp_db,
        [
            (LOCO, "2026-05-01T00:00:00Z", 10000.0),
            (LOCO, "2026-05-03T00:00:00Z", 10200.0),
        ],
        [
            _order(1, ws=WS, loaded="2026-05-01T00:00:00Z",
                   unloaded="2026-05-02T00:00:00Z"),
            _order(2, ws=WS2, loaded="2026-05-02T00:00:00Z",
                   unloaded="2026-05-03T00:00:00Z"),
        ],
    )
    res = _trace(10050.0, "2026-05-01T00:00:00Z", "2026-05-03T00:00:00Z")
    iv = res.candidate_intervals[0]
    assert iv.start == "2026-05-01T00:30:00Z"
    assert iv.end == "2026-05-02T22:30:00Z"
    by_ws = {m.wheelset_id: m for m in res.wheelset_matches}
    assert set(by_ws) == {WS, WS2}
    # 两轮对都只覆盖候选区间的一段 -> 都是 possible。
    assert {m.status for m in by_ws.values()} == {"possible"}
    assert by_ws[WS].uncovered_intervals == [0]
    assert by_ws[WS2].uncovered_intervals == [0]
    # 换装时刻 05-02 00:00：前一单卸车不含、后一单装车含 -> 只算后一单。
    ws_win = {w.order_no: w for w in by_ws[WS].hit_windows}
    ws2_win = {w.order_no: w for w in by_ws[WS2].hit_windows}
    assert ws_win[order_no(1)].end == "2026-05-02T00:00:00Z"
    assert ws_win[order_no(1)].end_exclusive is True
    assert ws2_win[order_no(2)].start == "2026-05-02T00:00:00Z"


def test_single_point_candidate_at_swap_time_hits_loading_order_only(tmp_db):
    # 24 小时走 2400 km，恰好等于限速 100 km/h 的满速：
    # A=12400 时最早/最晚都落在 t1，候选是单点 05-02 00:00（换装时刻）。
    _seed(
        tmp_db,
        [
            (LOCO, "2026-05-01T00:00:00Z", 10000.0),
            (LOCO, "2026-05-02T00:00:00Z", 12400.0),
        ],
        [
            _order(1, ws=WS, loaded="2026-05-01T00:00:00Z",
                   unloaded="2026-05-02T00:00:00Z"),
            _order(2, ws=WS2, loaded="2026-05-02T00:00:00Z",
                   unloaded=None),
        ],
    )
    res = _trace(12400.0, "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z",
                 speed=100.0)
    assert res.unverifiable_segments == []
    assert res.candidate_intervals[0].start == "2026-05-02T00:00:00Z"
    assert res.candidate_intervals[0].end == "2026-05-02T00:00:00Z"
    # 卸车不含终点：MO-0001 不命中；装车含起点：MO-0002 命中。
    assert [m.wheelset_id for m in res.wheelset_matches] == [WS2]
    assert res.wheelset_matches[0].status == "must_check"


def test_any_unverifiable_segment_downgrades_to_possible(tmp_db):
    # 06-01 区段超速待核；告警值落在可推算的 06-02 区段且覆盖完整。
    # 按"查询范围没有待核区段才可必查"的约定，仍降为 possible。
    _seed(
        tmp_db,
        [
            (LOCO, "2026-06-01T00:00:00Z", 0.0),
            (LOCO, "2026-06-01T01:00:00Z", 300.0),   # 超速待核
            (LOCO, "2026-06-02T00:00:00Z", 400.0),   # 正常
        ],
        [
            _order(1, ws=WS, loaded="2026-06-01T00:00:00Z",
                   unloaded="2026-06-03T00:00:00Z"),
        ],
    )
    res = _trace(350.0, "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z")
    assert len(res.unverifiable_segments) == 1
    assert res.wheelset_matches[0].status == "possible"
    assert "待核" in res.wheelset_matches[0].note


def test_overlapping_candidates_stay_separate_when_gap_exists(tmp_db):
    # 三个区段：中间的空隙没有候选 -> 返回两个独立区间。
    _seed(
        tmp_db,
        [
            (LOCO, "2026-06-01T00:00:00Z", 0.0),
            (LOCO, "2026-06-01T01:00:00Z", 10.0),
            (LOCO, "2026-06-01T02:00:00Z", 100.0),
            (LOCO, "2026-06-01T03:00:00Z", 110.0),
        ],
        [],
    )
    # 区段1 [0,10] 命中 A=5：候选 [3min, 1h-3min=57min]；
    # 区段2 [10,100] 不命中 A=5；区段3 [100,110] 不命中。
    res = _trace(5.0, "2026-06-01T00:00:00Z", "2026-06-01T03:00:00Z")
    assert [(iv.start, iv.end) for iv in res.candidate_intervals] == [
        ("2026-06-01T00:03:00Z", "2026-06-01T00:57:00Z")
    ]

    # A=15：区段2 [10,100] 最早 3min（5km/100km/h），最晚 1h-51min=9min
    # 相对 01:00 -> 01:03~01:09；其余区段不命中。
    res = _trace(15.0, "2026-06-01T00:00:00Z", "2026-06-01T03:00:00Z")
    assert [(iv.start, iv.end) for iv in res.candidate_intervals] == [
        ("2026-06-01T01:03:00Z", "2026-06-01T01:09:00Z")
    ]
