"""UTC 时刻解析与规范化。

库内统一存规范 UTC 字符串（秒或微秒精度、Z 结尾），
等宽前缀结构保证按字符串字典序比较与时间先后一致，
SQL 里可直接做区间重叠判断。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class TimeError(ValueError):
    """时刻字段不合法（缺时区等）。"""


def parse_utc(value: datetime | str, field: str) -> datetime:
    """把入参解析为带时区的 datetime，并换算到 UTC。

    只接受带时区信息的时刻；裸时间（naive）一律拒绝，
    避免调用方误以为本地时间已按 UTC 处理。
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            raise TimeError(f"{field} 不能为空")
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise TimeError(f"{field} 不是合法 ISO-8601 时刻: {text!r}") from exc
    if dt.tzinfo is None:
        raise TimeError(f"{field} 必须带时区偏移（UTC 时刻请用 Z 或 +00:00）")
    return dt.astimezone(timezone.utc)


def canon(dt: datetime) -> str:
    """规范 UTC 字符串：2026-01-01T08:00:00Z 或带微秒。"""
    dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return canon(datetime.now(tz=timezone.utc))


def to_us(dt: datetime) -> int:
    """UTC 时刻 → 自 Unix 纪元起的整数微秒（可为负）。

    推算全用整数微秒，避免浮点累积误差；库内规范字符串与之一一对应。
    """
    dt = dt.astimezone(timezone.utc)
    delta = dt - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def from_us(us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=us)


def canon_us(us: int) -> str:
    return canon(from_us(us))
