"""业务逻辑：读数补录/更正、装车单整批替换与重叠校验、轮对走行公里查询。

设计要点：
- 走行公里与待核项在查询时现算，读数表只按 (机车, 时刻) 做单行 upsert，
  改一笔读数不触碰该机车任何装车单，无需重扫。
- 一次查询在同一个只读快照事务内完成，累计公里与待核项必然来自同一已提交状态。
- 装车单整批替换在一个写事务内：先删后插再全量校验，任一重叠即回滚，
  调用方失败后仍读到原台账。
"""

from __future__ import annotations

import math
import sqlite3
from fractions import Fraction

from .models import (
    AlarmInterval,
    AlarmTraceIn,
    AlarmTraceResult,
    HitWindow,
    MountRecord,
    OrderIn,
    PendingItem,
    ReadingIn,
    ReadingOut,
    ReplaceResult,
    UnverifiableSegment,
    WheelsetHistory,
    WheelsetMatch,
)
from .timeutil import canon, canon_us, now_iso, parse_utc, to_us

# 未卸车的开口区间用远期哨兵值参与重叠比较；规范 UTC 字符串字典序即时间序。
_OPEN_END = "9999-12-31T23:59:59Z"


class LedgerError(Exception):
    """台账校验未通过（区间重叠等），整笔写事务已回滚。"""

    def __init__(self, message: str, violations: list[str] | None = None) -> None:
        super().__init__(message)
        self.violations = violations or []


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='ledger_version'").fetchone()
    return int(row["value"])


def _bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key='ledger_version'"
    )
    return get_version(conn)


# ---------- 机车累计公里读数 ----------

def upsert_reading(conn: sqlite3.Connection, payload: ReadingIn) -> ReadingOut:
    """按 (机车, UTC 时刻) 补录或更正一笔读数；不存在则插，存在则改。"""
    read_at = canon(parse_utc(payload.read_at, "read_at"))
    stamp = now_iso()
    existing = conn.execute(
        "SELECT 1 FROM readings WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO readings(locomotive, read_at, km, updated_at) VALUES(?,?,?,?)",
            (payload.locomotive, read_at, payload.km, stamp),
        )
    else:
        # 只动这一行；装车单表完全不参与，O(1) 更正。
        conn.execute(
            "UPDATE readings SET km=?, updated_at=? WHERE locomotive=? AND read_at=?",
            (payload.km, stamp, payload.locomotive, read_at),
        )
    row = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    return ReadingOut(**dict(row))


def list_readings(conn: sqlite3.Connection, locomotive: str) -> list[ReadingOut]:
    rows = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? ORDER BY read_at",
        (locomotive,),
    ).fetchall()
    return [ReadingOut(**dict(r)) for r in rows]


# ---------- 装车单整批替换 ----------

def _overlap_violations(conn: sqlite3.Connection) -> list[str]:
    """全量台账重叠校验：同一轮对、或同一机车同一轮位，装车区间不得相交。

    首尾相接（一单 unloaded_at 等于另一单 loaded_at）允许，故用严格不等号。
    未卸车单按开口区间（终点取远期哨兵值）参与判断。
    """
    rows = conn.execute(
        """
        SELECT a.order_no AS a_no, b.order_no AS b_no,
               a.wheelset_id AS a_ws, b.wheelset_id AS b_ws,
               a.locomotive AS loco, a.wheel_pos AS pos,
               a.loaded_at AS a_loaded,
               COALESCE(a.unloaded_at, :open_end) AS a_end,
               b.loaded_at AS b_loaded,
               COALESCE(b.unloaded_at, :open_end) AS b_end
        FROM orders a
        JOIN orders b
          ON a.order_no < b.order_no
         AND (
               a.wheelset_id = b.wheelset_id
            OR (a.locomotive = b.locomotive AND a.wheel_pos = b.wheel_pos)
         )
        WHERE a_end > b_loaded
          AND b_end > a_loaded
        ORDER BY a_no, b_no
        """,
        {"open_end": _OPEN_END},
    ).fetchall()

    violations: list[str] = []
    for r in rows:
        if r["a_ws"] == r["b_ws"]:
            violations.append(
                f"轮对 {r['a_ws']} 的装车区间重叠: 单号 {r['a_no']} "
                f"[{r['a_loaded']}, {r['a_end']}) 与 {r['b_no']} "
                f"[{r['b_loaded']}, {r['b_end']})"
            )
        else:
            violations.append(
                f"机车 {r['loco']} 轮位 {r['pos']} 的装车区间重叠: "
                f"单号 {r['a_no']} [{r['a_loaded']}, {r['a_end']}) 与 "
                f"{r['b_no']} [{r['b_loaded']}, {r['b_end']})"
            )
    return violations


def replace_orders(conn: sqlite3.Connection, batch: list[OrderIn]) -> ReplaceResult:
    """按批整体替换台账：替换后全量校验，不通过则回滚并抛 LedgerError。"""
    stamp = now_iso()
    normalized = [
        (
            o.order_no,
            o.locomotive,
            o.wheel_pos,
            o.wheelset_id,
            canon(parse_utc(o.loaded_at, "loaded_at")),
            canon(parse_utc(o.unloaded_at, "unloaded_at"))
            if o.unloaded_at is not None
            else None,
            stamp,
        )
        for o in batch
    ]
    conn.execute("DELETE FROM orders")
    conn.executemany(
        "INSERT INTO orders(order_no, locomotive, wheel_pos, wheelset_id, "
        "loaded_at, unloaded_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        normalized,
    )
    violations = _overlap_violations(conn)
    if violations:
        # 抛出后由 write_tx 回滚：DELETE+INSERT 全部撤销，原台账继续供数。
        raise LedgerError(
            f"台账校验未通过，发现 {len(violations)} 处区间重叠，已整批回滚",
            violations,
        )
    version = _bump_version(conn)
    return ReplaceResult(
        replaced_orders=len(normalized), ledger_version=version, violations=[]
    )


# ---------- 轮对历次装车走行公里与待核 ----------

def _reading_km(
    conn: sqlite3.Connection, locomotive: str, read_at: str
) -> float | None:
    row = conn.execute(
        "SELECT km FROM readings WHERE locomotive=? AND read_at=?",
        (locomotive, read_at),
    ).fetchone()
    return None if row is None else float(row["km"])


def wheelset_history(conn: sqlite3.Connection, wheelset_id: str) -> WheelsetHistory:
    """同一快照内汇总某轮对历次装车：走行公里现算，待核项逐条列出。"""
    version = get_version(conn)
    rows = conn.execute(
        "SELECT order_no, locomotive, wheel_pos, wheelset_id, loaded_at, unloaded_at "
        "FROM orders WHERE wheelset_id=? ORDER BY loaded_at, order_no",
        (wheelset_id,),
    ).fetchall()

    records: list[MountRecord] = []
    pending_items: list[PendingItem] = []
    confirmed_total = 0.0

    for r in rows:
        loaded_km = _reading_km(conn, r["locomotive"], r["loaded_at"])
        unloaded_km = (
            _reading_km(conn, r["locomotive"], r["unloaded_at"])
            if r["unloaded_at"] is not None
            else None
        )

        pending: list[str] = []
        if loaded_km is None:
            reason = "missing_loaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺装车时刻 {r['loaded_at']} 的机车累计公里读数",
                )
            )
        if r["unloaded_at"] is None:
            # 还在装车中：没有卸车端读数是正常状态，不列为待核，也不计走行公里。
            pass
        elif unloaded_km is None:
            reason = "missing_unloaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺卸车时刻 {r['unloaded_at']} 的机车累计公里读数",
                )
            )

        km: float | None = None
        if loaded_km is not None and unloaded_km is not None:
            km = unloaded_km - loaded_km
            if km < 0:
                reason = "km_regression"
                pending.append(reason)
                pending_items.append(
                    PendingItem(
                        order_no=r["order_no"],
                        locomotive=r["locomotive"],
                        wheel_pos=r["wheel_pos"],
                        reason=reason,
                        detail=(
                            f"读数倒退: 装车 {loaded_km} -> 卸车 {unloaded_km}，"
                            f"差值 {km}；公里数仍按差值计入，待人工核"
                        ),
                    )
                )
            # 核得的公里照常计入（含倒退单）。
            confirmed_total += km

        records.append(
            MountRecord(
                order_no=r["order_no"],
                locomotive=r["locomotive"],
                wheel_pos=r["wheel_pos"],
                loaded_at=r["loaded_at"],
                unloaded_at=r["unloaded_at"],
                loaded_km=loaded_km,
                unloaded_km=unloaded_km,
                km=km,
                pending=pending,
            )
        )

    return WheelsetHistory(
        wheelset_id=wheelset_id,
        ledger_version=version,
        record_count=len(records),
        confirmed_km_total=round(confirmed_total, 6),
        pending_count=len(pending_items),
        pending_items=pending_items,
        records=records,
    )


def health_stats(conn: sqlite3.Connection) -> dict:
    reading_count = conn.execute("SELECT COUNT(*) AS c FROM readings").fetchone()["c"]
    order_count = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
    return {
        "status": "ok",
        "ledger_version": get_version(conn),
        "reading_count": reading_count,
        "order_count": order_count,
    }


# ---------- 告警反查：候选时段推算 + 轮对覆盖判定 ----------
#
# 不做逐秒试算，只用相邻读数对解析地推出"表值恰好等于告警值"的全部时刻：
#
# 1. 只在请求给定的两笔已有读数时刻之间（含两端）取该机车读数，排序后
#    逐对相邻读数 (t0, k0) -> (t1, k1) 推算。
# 2. 按"里程表单调不降、允许停车、最高车速 v"：区段内任一时刻的表值必然
#    落在 [k0, k1]。要在时刻 t 恰好读到告警值 A，需同时满足
#        t >= t0 + (A - k0) / v      （最高车速内先赶到 A）
#        t <= t1 - (k1 - A) / v      （再从 A 按最高车速赶到后一笔读数）
#    两式之间（含端点）就是该区段内 A 可能出现的全部时刻；停车等待对应
#    区间内部的时刻。A == k0 时左端就是 t0，A == k1 时右端就是 t1；
#    A == k0 == k1 时整段 [t0, t1] 都可能。
#    计算全程用 Fraction 精确有理数，最后向外取整到整数微秒落格，
#    保证不因舍入丢掉候选时刻（单点也就落成 start == end）。
# 3. 读数倒退（k1 < k0）或按最高车速也走不完（(k1-k0)/v > t1-t0）的
#    区段无法可信推算，单列 unverifiable_segments 待核；但区段两端的
#    实测值仍照常参与命中（端点值正好等于 A 就是单点候选）。
# 4. 所有候选时刻合并成闭区间，单点保留。
# 5. 按装车半开区间 [loaded_at, unloaded_at) 查本机车装车单：
#    装车含起点、卸车不含终点。候选时段是闭区间，端点命中仍算。
# 6. 同一轮对的多张单取并集覆盖全部候选时刻；本次查询没有任何待核区段
#    且覆盖完整才标 must_check，其余标 possible。单号与相交时段一并返回。

_US_PER_SEC = 1_000_000
_HOUR_US = 3_600 * _US_PER_SEC


class TraceWindowError(ValueError):
    """查询范围端点不是该机车在库的已有读数时刻。"""


def _reading_exists(conn: sqlite3.Connection, locomotive: str, read_at: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM readings WHERE locomotive=? AND read_at=?",
        (locomotive, read_at),
    ).fetchone()
    return row is not None


def _readings_in_window(
    conn: sqlite3.Connection, locomotive: str, start_us: int, end_us: int
) -> list[tuple[int, float]]:
    """只取时间窗内的读数；用整数微秒 UDF 过滤，避免规范字符串混精度的字典序问题。"""
    rows = conn.execute(
        "SELECT read_at, km FROM readings WHERE locomotive=? "
        "AND us_of(read_at) BETWEEN ? AND ?",
        (locomotive, start_us, end_us),
    ).fetchall()
    parsed = [
        (to_us(parse_utc(r["read_at"], "read_at")), float(r["km"])) for r in rows
    ]
    parsed.sort(key=lambda item: item[0])
    return parsed


def _segment_interval(
    t0: int,
    k0: Fraction,
    t1: int,
    k1: Fraction,
    alarm: Fraction,
    us_per_km: Fraction,
) -> tuple[int, int] | None:
    """可推算区段内 A 可能出现的闭区间（整数微秒）；不落在 [k0,k1] 返回 None。"""
    if alarm < k0 or alarm > k1:
        return None
    left = t0 + (alarm - k0) * us_per_km
    right = t1 - (k1 - alarm) * us_per_km
    # 时刻只精确到整数微秒。向外取整得到 [floor(left), ceil(right)]，
    # 是覆盖真实时刻集合 [left, right] 的最小微秒闭区间，保证不漏时刻
    # （区间本身无解时 —— left > right —— 才返回 None；速度可行性已在上层
    # 保证 left <= right）。
    return max(t0, math.floor(left)), min(t1, math.ceil(right))


def _endpoint_hits(
    t0: int, k0: Fraction, t1: int, k1: Fraction, alarm: Fraction
) -> list[tuple[int, int]]:
    """待核区段两端实测值正好等于 A 时，端点本身仍是单点候选。"""
    hits: list[tuple[int, int]] = []
    if k0 == alarm:
        hits.append((t0, t0))
    if k1 == alarm:
        hits.append((t1, t1))
    return hits


def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并有重叠的闭区间；单点区间保留，仅相邻不相交的区间不合并。"""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            if end > last_end:
                merged[-1] = (last_start, end)
        else:
            merged.append((start, end))
    return merged


def trace_alarm(conn: sqlite3.Connection, payload: AlarmTraceIn) -> AlarmTraceResult:
    """告警反查：圈出可能的告警时段，再查当时可能装着的本车轮对。"""
    version = get_version(conn)
    window_start_us = to_us(parse_utc(payload.from_read_at, "from_read_at"))
    window_end_us = to_us(parse_utc(payload.to_read_at, "to_read_at"))

    # 范围两端必须都是该机车的已有读数（"用两笔已有读数……限定查询范围"）。
    for field, stamp in (
        ("from_read_at", canon_us(window_start_us)),
        ("to_read_at", canon_us(window_end_us)),
    ):
        if not _reading_exists(conn, payload.locomotive, stamp):
            raise TraceWindowError(
                f"{field} 不是机车 {payload.locomotive} 的已有读数时刻: {stamp}"
            )

    alarm = Fraction(payload.alarm_km)
    us_per_km = Fraction(_HOUR_US, 1) / Fraction(payload.max_speed_kmh)
    readings = _readings_in_window(
        conn, payload.locomotive, window_start_us, window_end_us
    )

    intervals: list[tuple[int, int]] = []
    unverifiable: list[UnverifiableSegment] = []

    for (t0, km0), (t1, km1) in zip(readings, readings[1:]):
        k0 = Fraction(km0)
        k1 = Fraction(km1)
        duration = t1 - t0
        if k1 < k0:
            unverifiable.append(
                UnverifiableSegment(
                    start=canon_us(t0),
                    end=canon_us(t1),
                    start_km=km0,
                    end_km=km1,
                    reason="km_regression",
                    detail=f"读数倒退 {km0:g} -> {km1:g}，区段内时刻无法判定",
                )
            )
            intervals.extend(_endpoint_hits(t0, k0, t1, k1, alarm))
            continue
        if (k1 - k0) * us_per_km > duration:
            need_kmh = (
                float((k1 - k0) * _HOUR_US / duration) if duration > 0 else float("inf")
            )
            unverifiable.append(
                UnverifiableSegment(
                    start=canon_us(t0),
                    end=canon_us(t1),
                    start_km=km0,
                    end_km=km1,
                    reason="speed_exceeded",
                    detail=(
                        f"两笔读数相差 {float(k1 - k0):g} km / "
                        f"{duration / _US_PER_SEC:g} s，需 {need_kmh:.3f} km/h，"
                        f"超过最高车速 {payload.max_speed_kmh:g} km/h"
                    ),
                )
            )
            intervals.extend(_endpoint_hits(t0, k0, t1, k1, alarm))
            continue

        hit = _segment_interval(t0, k0, t1, k1, alarm, us_per_km)
        if hit is not None and hit[0] <= hit[1]:
            intervals.append(hit)

    merged = _merge(intervals)
    matches = _match_wheelsets(
        conn, payload.locomotive, merged, has_unverifiable=bool(unverifiable)
    )

    return AlarmTraceResult(
        locomotive=payload.locomotive,
        ledger_version=version,
        alarm_km=payload.alarm_km,
        max_speed_kmh=payload.max_speed_kmh,
        window_start=canon_us(window_start_us),
        window_end=canon_us(window_end_us),
        reading_count=len(readings),
        candidate_intervals=[
            AlarmInterval(start=canon_us(s), end=canon_us(e)) for s, e in merged
        ],
        unverifiable_segments=unverifiable,
        wheelset_matches=matches,
    )


def _orders_in_span(
    conn: sqlite3.Connection, locomotive: str, start_us: int, end_us: int
) -> list[tuple[str, str, int, int | None]]:
    """只取与候选时段总跨度相交的本机车装车单（装车闭、卸车开端）。

    先用微秒 UDF 在 SQL 里按跨度粗筛，再由调用方逐候选时段精确判定，
    与"只检索与候选时段相交的装车单"一致，也不受字符串混精度影响。
    """
    rows = conn.execute(
        "SELECT order_no, wheelset_id, loaded_at, unloaded_at FROM orders "
        "WHERE locomotive=? AND us_of(loaded_at) <= ? "
        "AND (unloaded_at IS NULL OR us_of(unloaded_at) > ?)",
        (locomotive, end_us, start_us),
    ).fetchall()
    out: list[tuple[str, str, int, int | None]] = []
    for r in rows:
        loaded = to_us(parse_utc(r["loaded_at"], "loaded_at"))
        unloaded = (
            to_us(parse_utc(r["unloaded_at"], "unloaded_at"))
            if r["unloaded_at"] is not None
            else None
        )
        out.append((r["order_no"], r["wheelset_id"], loaded, unloaded))
    return out


def _intersects(li: int, ri: int, loaded: int, unloaded: int | None) -> bool:
    """候选闭区间 [li, ri] 与装车半开区间 [loaded, unloaded) 是否相交。"""
    if unloaded is not None and unloaded <= loaded:
        return False  # 零长或非法装车区间不含任何时刻
    if loaded > ri:
        return False
    if unloaded is not None and unloaded <= li:
        return False
    return True


def _covers(li: int, ri: int, ranges: list[tuple[int, int | None]]) -> bool:
    """闭区间 [li, ri] 是否被若干半开区间并集完整覆盖。

    装车单覆盖候选时刻 t 当且仅当 loaded <= t < unloaded（未卸车无上界）；
    折算为整数闭区间 [loaded, unloaded-1]，首尾相接视为连续覆盖。
    """
    clipped = sorted(
        (max(li, loaded), ri if unloaded is None else min(ri, unloaded - 1))
        for loaded, unloaded in ranges
        if _intersects(li, ri, loaded, unloaded)
    )
    clipped = [(s, e) for s, e in clipped if s <= e]
    if not clipped or clipped[0][0] > li:
        return False
    cur_end = clipped[0][1]
    if cur_end >= ri:
        return True
    for start, end in clipped[1:]:
        if start > cur_end + 1:
            return False
        if end > cur_end:
            cur_end = end
        if cur_end >= ri:
            return True
    return False


def _match_wheelsets(
    conn: sqlite3.Connection,
    locomotive: str,
    intervals: list[tuple[int, int]],
    has_unverifiable: bool,
) -> list[WheelsetMatch]:
    """只取与候选时段相交的装车单，按轮对汇总命中单号、时段与覆盖结论。"""
    if not intervals:
        return []
    span_start, span_end = intervals[0][0], intervals[-1][1]
    orders = _orders_in_span(conn, locomotive, span_start, span_end)
    # 精确到候选区间：只保留至少与一个候选时段相交的单。
    hit_orders = [
        o
        for o in orders
        if any(_intersects(li, ri, o[2], o[3]) for li, ri in intervals)
    ]
    if not hit_orders:
        return []

    by_wheelset: dict[str, list[tuple[str, str, int, int | None]]] = {}
    for order in hit_orders:
        by_wheelset.setdefault(order[1], []).append(order)

    matches: list[WheelsetMatch] = []
    for wheelset_id in sorted(by_wheelset):
        ws_orders = by_wheelset[wheelset_id]
        # 命中片段：每张单与每个候选时段的交集（装车闭、卸车开端）。
        raw_windows: list[tuple[int, int, bool, str]] = []
        for order_no, _ws, loaded, unloaded in ws_orders:
            for li, ri in intervals:
                if not _intersects(li, ri, loaded, unloaded):
                    continue
                seg_start = max(li, loaded)
                if unloaded is None or unloaded > ri:
                    seg_end = ri
                    exclusive = False
                else:
                    seg_end = unloaded
                    exclusive = True
                # 半开片段 [seg_start, unloaded) 在微秒网格上的最后时刻是
                # unloaded - 1；起点至少要有 1 微秒可命中。
                if seg_end < seg_start or (exclusive and seg_end == seg_start):
                    continue
                raw_windows.append((seg_start, seg_end, exclusive, order_no))
        raw_windows.sort()
        hit_windows = [
            HitWindow(
                order_no=order_no,
                start=canon_us(s),
                end=canon_us(e),
                end_exclusive=exclusive,
            )
            for s, e, exclusive, order_no in raw_windows
        ]
        if not hit_windows:
            continue

        # 覆盖判定用该轮对的全部相交装车单的并集（同一轮对各单可合起来覆盖）。
        ranges = [(loaded, unloaded) for _no, _ws, loaded, unloaded in ws_orders]
        covered: list[int] = []
        uncovered: list[int] = []
        for idx, (li, ri) in enumerate(intervals):
            (covered if _covers(li, ri, ranges) else uncovered).append(idx)

        if not uncovered and not has_unverifiable:
            status = "must_check"
            note = "该轮对各装车单合起来覆盖全部候选时刻，且查询范围没有待核区段"
        else:
            status = "possible"
            bits: list[str] = []
            if uncovered:
                bits.append(
                    "未覆盖候选时段序号 " + ",".join(str(i) for i in uncovered)
                )
            if has_unverifiable:
                bits.append("查询范围存在待核区段，候选时刻未能穷尽")
            note = "；".join(bits)

        matches.append(
            WheelsetMatch(
                wheelset_id=wheelset_id,
                status=status,
                order_nos=sorted({w.order_no for w in hit_windows}),
                hit_windows=hit_windows,
                covered_intervals=covered,
                uncovered_intervals=uncovered,
                note=note,
            )
        )

    matches.sort(key=lambda m: (0 if m.status == "must_check" else 1, m.wheelset_id))
    return matches
