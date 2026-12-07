"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class ReadingIn(BaseModel):
    station_id: str = Field(..., min_length=1, max_length=64)
    hour: datetime
    rain_mm: float = Field(..., ge=0)


class BatchSubmit(BaseModel):
    source: str = Field(default="manual", max_length=64, description="报送来源/批次说明")
    readings: List[ReadingIn] = Field(..., min_length=1)


class BatchItemResult(BaseModel):
    station_id: str
    hour: str
    rain_mm: float
    action: str  # inserted | corrected | unchanged
    previous_rain_mm: Optional[float] = None  # inserted 时为 None；其余为写入前原值


class BatchResponse(BaseModel):
    batch_id: int
    accepted: int  # 实际产生写入变化的条数 = inserted + corrected（同值重报不计）
    corrected: int
    inserted: int
    anchor_zero_warnings: List[str] = Field(default_factory=list)
    items: List[BatchItemResult]


class CaseCreate(BaseModel):
    station_id: str = Field(..., min_length=1, max_length=64)
    first_hour: datetime
    second_hour: datetime


class HourRange(BaseModel):
    start: str
    end: str
    hours: int


class CaseResponse(BaseModel):
    case_id: int
    station_id: str
    first_hour: str
    second_hour: str
    status: str  # open | closed
    verdict: str  # same | split | undetermined
    reason: str
    split_window: Optional[HourRange] = None
    needed_hours: List[HourRange] = Field(default_factory=list)
    needed_count: int
    batch_id: Optional[int] = Field(
        description="产生当前判定的批次；非持久化试判时为 null")


class RejudgeSubmit(BaseModel):
    readings: List[ReadingIn] = Field(..., min_length=1)
    persist: bool = Field(
        default=False,
        description="true=先把本批报送入库再重判；false=只用提交数据试判，不改库",
    )
    source: str = Field(default="rejudge", max_length=64)


class RejudgeResponse(BaseModel):
    case_id: int
    verdict: str
    reason: str
    split_window: Optional[HourRange] = None
    needed_hours: List[HourRange] = Field(default_factory=list)
    needed_count: int
    persisted_batch_id: Optional[int] = None


class ReadingOut(BaseModel):
    station_id: str
    hour: str
    rain_mm: float


class HistoryEntry(BaseModel):
    batch_id: int
    changed_at: str
    rain_mm: float
    previous_rain_mm: Optional[float]
