"""UTC 时间与“小时序号”互转。小时序号 = 该 UTC 小时起点的 unix 时间戳 // 3600。"""
from __future__ import annotations

from datetime import datetime, timezone


def dt_to_hour(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError("时间必须带时区（请使用 UTC，例如 2026-06-01T08:00:00Z）")
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc.minute != 0 or dt_utc.second != 0 or dt_utc.microsecond != 0:
        raise ValueError("只接受整点小时（UTC）")
    return int(dt_utc.timestamp()) // 3600


def hour_to_dt(hour: int) -> datetime:
    return datetime.fromtimestamp(hour * 3600, tz=timezone.utc)


def hour_to_iso(hour: int) -> str:
    return hour_to_dt(hour).strftime("%Y-%m-%dT%H:00:00Z")
