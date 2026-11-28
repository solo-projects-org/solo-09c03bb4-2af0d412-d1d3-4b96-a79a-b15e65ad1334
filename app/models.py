"""请求/响应模型。所有时刻字段强制带时区，多余字段直接拒绝。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .timeutil import parse_utc


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadingIn(StrictModel):
    locomotive: str = Field(min_length=1, max_length=64)
    read_at: datetime
    km: float = Field(ge=0)

    @field_validator("locomotive")
    @classmethod
    def _strip_loco(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("locomotive 不能为空")
        return v

    @field_validator("read_at")
    @classmethod
    def _tz_required(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("read_at 必须带时区偏移（UTC 请用 Z 或 +00:00）")
        return v


class ReadingOut(StrictModel):
    locomotive: str
    read_at: str
    km: float
    updated_at: str


class OrderIn(StrictModel):
    order_no: str = Field(min_length=1, max_length=64)
    locomotive: str = Field(min_length=1, max_length=64)
    wheel_pos: str = Field(min_length=1, max_length=32)
    wheelset_id: str = Field(min_length=1, max_length=64)
    loaded_at: datetime
    unloaded_at: datetime | None = None

    @field_validator("order_no", "locomotive", "wheel_pos", "wheelset_id")
    @classmethod
    def _strip_text(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("字段不能为空")
        return v

    @field_validator("loaded_at", "unloaded_at")
    @classmethod
    def _tz_required(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("时刻字段必须带时区偏移（UTC 请用 Z 或 +00:00）")
        return v

    @model_validator(mode="after")
    def _check_interval(self) -> "OrderIn":
        if self.unloaded_at is not None:
            if parse_utc(self.unloaded_at, "unloaded_at") < parse_utc(
                self.loaded_at, "loaded_at"
            ):
                raise ValueError("unloaded_at 不能早于 loaded_at")
        return self


class OrderBatchIn(StrictModel):
    orders: list[OrderIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _no_duplicate_no(self) -> "OrderBatchIn":
        seen: set[str] = set()
        dup: list[str] = []
        for o in self.orders:
            if o.order_no in seen:
                dup.append(o.order_no)
            seen.add(o.order_no)
        if dup:
            raise ValueError(f"批次内单号重复: {sorted(set(dup))}")
        return self


class PendingItem(StrictModel):
    order_no: str
    locomotive: str
    wheel_pos: str
    reason: str
    detail: str


class MountRecord(StrictModel):
    order_no: str
    locomotive: str
    wheel_pos: str
    loaded_at: str
    unloaded_at: str | None
    loaded_km: float | None
    unloaded_km: float | None
    km: float | None
    pending: list[str]


class WheelsetHistory(StrictModel):
    wheelset_id: str
    ledger_version: int
    record_count: int
    confirmed_km_total: float
    pending_count: int
    pending_items: list[PendingItem]
    records: list[MountRecord]


class ReplaceResult(StrictModel):
    replaced_orders: int
    ledger_version: int
    violations: list[str]


class Health(StrictModel):
    status: str
    ledger_version: int
    reading_count: int
    order_count: int


# ---------- 告警反查：按里程表值圈定可能的告警时段，再查本车装过的轮对 ----------

class AlarmTraceIn(StrictModel):
    """告警反查入参。

    ``from_read_at`` / ``to_read_at`` 是限定检索范围的两笔已有读数时刻（UTC），
    服务只在这两笔读数之间（含两端）取相邻读数对做推算，不做逐秒试算。
    """

    locomotive: str = Field(min_length=1, max_length=64)
    alarm_km: float = Field(ge=0, description="告警时的机车累计公里表值")
    max_speed_kmh: float = Field(gt=0, description="最高车速（公里/小时）")
    from_read_at: datetime
    to_read_at: datetime

    @field_validator("locomotive")
    @classmethod
    def _strip_loco(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("locomotive 不能为空")
        return v

    @field_validator("from_read_at", "to_read_at")
    @classmethod
    def _tz_required(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("时刻字段必须带时区偏移（UTC 请用 Z 或 +00:00）")
        return v

    @model_validator(mode="after")
    def _check_range(self) -> "AlarmTraceIn":
        if parse_utc(self.to_read_at, "to_read_at") <= parse_utc(
            self.from_read_at, "from_read_at"
        ):
            raise ValueError("to_read_at 必须晚于 from_read_at")
        return self


class AlarmInterval(StrictModel):
    """一个候选告警时段，闭区间 [start, end]；start == end 表示单点时刻。"""

    start: str
    end: str


class UnverifiableSegment(StrictModel):
    """读数倒退或超出限速的相邻读数区段：区段内时刻无法判定，单列待核。

    区段两端的实测值仍照常参与告警表值命中判断。
    """

    start: str
    end: str
    start_km: float
    end_km: float
    reason: Literal["km_regression", "speed_exceeded"]
    detail: str


class HitWindow(StrictModel):
    """轮对某张装车单与候选时段的相交片段，附单号。

    ``end_exclusive`` 为真表示片段终点被该单的卸车时刻截断，
    即片段实际是 [start, end)；否则为闭区间 [start, end]。
    """

    order_no: str
    start: str
    end: str
    end_exclusive: bool


class WheelsetMatch(StrictModel):
    """一台轮对与全部候选时段的覆盖关系。"""

    wheelset_id: str
    status: Literal["must_check", "possible"]
    order_nos: list[str]
    hit_windows: list[HitWindow]
    covered_intervals: list[int]
    uncovered_intervals: list[int]
    note: str


class AlarmTraceResult(StrictModel):
    locomotive: str
    ledger_version: int
    alarm_km: float
    max_speed_kmh: float
    window_start: str
    window_end: str
    reading_count: int
    candidate_intervals: list[AlarmInterval]
    unverifiable_segments: list[UnverifiableSegment]
    wheelset_matches: list[WheelsetMatch]
