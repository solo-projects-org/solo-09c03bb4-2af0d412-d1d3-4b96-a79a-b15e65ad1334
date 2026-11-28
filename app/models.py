"""请求/响应模型。所有时刻字段强制带时区，多余字段直接拒绝。"""

from __future__ import annotations

from datetime import datetime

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
