"""告警反查 API 端到端测试。"""

from __future__ import annotations

from .conftest import LOCO, POS, WS

BASE = "2026-03-01T00:00:00Z"
END = "2026-03-03T00:00:00Z"


def _seed(client):
    # 48 小时走 960 km，平均 20 km/h，限速 100 km/h。
    for ts, km in (
        ("2026-03-01T00:00:00Z", 1000.0),
        ("2026-03-02T00:00:00Z", 1480.0),
        ("2026-03-03T00:00:00Z", 1960.0),
    ):
        assert client.put(
            "/readings", json={"locomotive": LOCO, "read_at": ts, "km": km}
        ).status_code == 200
    orders = {
        "orders": [
            {
                # 覆盖 03-01 00:00 之后到 03-02 00:00（含起点、不含终点）
                "order_no": "MO-3001",
                "locomotive": LOCO,
                "wheel_pos": POS,
                "wheelset_id": WS,
                "loaded_at": "2026-03-01T00:00:00Z",
                "unloaded_at": "2026-03-02T00:00:00Z",
            },
            {
                # WS-777 的第二单首尾相接，覆盖 03-02 00:00 起
                "order_no": "MO-3002",
                "locomotive": LOCO,
                "wheel_pos": POS,
                "wheelset_id": WS,
                "loaded_at": "2026-03-02T00:00:00Z",
                "unloaded_at": "2026-03-03T00:00:00Z",
            },
        ]
    }
    assert client.put("/orders/batch", json=orders).status_code == 200


def test_trace_endpoint_returns_intervals_and_matches(client):
    _seed(client)
    # A=1240：第一区段 [1000,1480]；最早 240/100h=2h24m，最晚 24h-2h24m=21h36m。
    r = client.post(
        "/alarms/trace",
        json={
            "locomotive": LOCO,
            "alarm_km": 1240.0,
            "max_speed_kmh": 100.0,
            "from_read_at": BASE,
            "to_read_at": END,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["locomotive"] == LOCO
    assert body["reading_count"] == 3
    assert body["unverifiable_segments"] == []
    # 第一区段 [1000,1480] 命中；第二区段 [1480,1960] 不含 1240。
    assert body["candidate_intervals"] == [
        {"start": "2026-03-01T02:24:00Z", "end": "2026-03-01T21:36:00Z"}
    ]
    assert [m["wheelset_id"] for m in body["wheelset_matches"]] == [WS]
    m = body["wheelset_matches"][0]
    assert m["status"] == "must_check"
    assert m["order_nos"] == ["MO-3001"]
    assert m["hit_windows"] == [
        {
            "order_no": "MO-3001",
            "start": "2026-03-01T02:24:00Z",
            "end": "2026-03-01T21:36:00Z",
            "end_exclusive": False,
        }
    ]


def test_trace_matches_other_wheelset_only_if_loaded(client):
    _seed(client)
    # A=1700 落在第二区段，命中 WS-777 的 MO-3002 起点之后。
    r = client.post(
        "/alarms/trace",
        json={
            "locomotive": LOCO,
            "alarm_km": 1700.0,
            "max_speed_kmh": 100.0,
            "from_read_at": BASE,
            "to_read_at": END,
        },
    )
    assert r.status_code == 200
    m = r.json()["wheelset_matches"][0]
    assert m["order_nos"] == ["MO-3002"]
    assert m["status"] == "must_check"


def test_trace_unverifiable_segment_appears_in_response(client):
    for ts, km in (
        ("2026-03-01T00:00:00Z", 0.0),
        ("2026-03-01T01:00:00Z", 500.0),  # 1 小时 500km，限速 100 -> 超速
    ):
        client.put("/readings", json={"locomotive": LOCO, "read_at": ts, "km": km})
    r = client.post(
        "/alarms/trace",
        json={
            "locomotive": LOCO,
            "alarm_km": 500.0,
            "max_speed_kmh": 100.0,
            "from_read_at": "2026-03-01T00:00:00Z",
            "to_read_at": "2026-03-01T01:00:00Z",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["unverifiable_segments"][0]["reason"] == "speed_exceeded"
    assert body["candidate_intervals"] == [
        {"start": "2026-03-01T01:00:00Z", "end": "2026-03-01T01:00:00Z"}
    ]


def test_trace_422_when_window_endpoint_is_not_a_reading(client):
    _seed(client)
    r = client.post(
        "/alarms/trace",
        json={
            "locomotive": LOCO,
            "alarm_km": 1240.0,
            "max_speed_kmh": 100.0,
            "from_read_at": BASE,
            "to_read_at": "2026-03-02T12:00:00Z",
        },
    )
    assert r.status_code == 422
    assert "已有读数" in r.json()["detail"]


def test_trace_422_validation(client):
    cases = [
        # 缺时区
        {
            "locomotive": LOCO,
            "alarm_km": 1.0,
            "max_speed_kmh": 100.0,
            "from_read_at": "2026-03-01T00:00:00",
            "to_read_at": END,
        },
        # 限速 <= 0
        {
            "locomotive": LOCO,
            "alarm_km": 1.0,
            "max_speed_kmh": 0,
            "from_read_at": BASE,
            "to_read_at": END,
        },
        # 时间顺序颠倒
        {
            "locomotive": LOCO,
            "alarm_km": 1.0,
            "max_speed_kmh": 100.0,
            "from_read_at": END,
            "to_read_at": BASE,
        },
    ]
    for body in cases:
        assert client.post("/alarms/trace", json=body).status_code == 422, body


def test_trace_snapshot_ledger_version(client):
    _seed(client)
    r = client.post(
        "/alarms/trace",
        json={
            "locomotive": LOCO,
            "alarm_km": 1240.0,
            "max_speed_kmh": 100.0,
            "from_read_at": BASE,
            "to_read_at": END,
        },
    )
    # 台账版本与 /health 一致（同一已提交状态）。
    assert r.json()["ledger_version"] == client.get("/health").json()["ledger_version"]
