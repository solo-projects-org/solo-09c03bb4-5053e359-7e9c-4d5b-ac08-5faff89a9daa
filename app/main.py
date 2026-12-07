"""排水组降雨同场复核服务。"""
from __future__ import annotations

import json
from typing import Dict, List, Optional, Tuple

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import db, times
from .judge import Assessment, assess
from .models import (
    BatchItemResult,
    BatchResponse,
    BatchSubmit,
    CaseCreate,
    CaseResponse,
    HourRange,
    ReadingOut,
    RejudgeResponse,
    RejudgeSubmit,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="降雨同场复核服务",
    description="接收各测站 UTC 小时雨量，判定同站两个有雨小时属于同场降雨还是分场。",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------- helpers

def _ranges_to_out(pairs: List[Tuple[int, int]]) -> List[HourRange]:
    return [
        HourRange(start=times.hour_to_iso(s), end=times.hour_to_iso(e), hours=e - s + 1)
        for s, e in pairs
    ]


def _assessment_to_payload(case_id: int, asm: Assessment,
                           persisted_batch_id: Optional[int] = None) -> dict:
    return {
        "case_id": case_id,
        "verdict": asm.verdict,
        "reason": asm.reason,
        "split_window": (
            HourRange(
                start=times.hour_to_iso(asm.split_window[0]),
                end=times.hour_to_iso(asm.split_window[1]),
                hours=asm.split_window[1] - asm.split_window[0] + 1,
            ).model_dump()
            if asm.split_window
            else None
        ),
        "needed_hours": [r.model_dump() for r in _ranges_to_out(asm.needed_hours)],
        "needed_count": asm.needed_count,
        "persisted_batch_id": persisted_batch_id,
    }


def _parse_batch(batch: BatchSubmit) -> List[Tuple[str, int, float]]:
    """校验并转换批量报送；批内重复 (站, 小时) 直接判无效。"""
    parsed: List[Tuple[str, int, float]] = []
    seen: set[Tuple[str, int]] = set()
    for item in batch.readings:
        try:
            hour = times.dt_to_hour(item.hour)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        key = (item.station_id, hour)
        if key in seen:
            raise HTTPException(
                status_code=422,
                detail=f"批次内存在重复报送：station_id={item.station_id} "
                       f"hour={times.hour_to_iso(hour)}，整批退回",
            )
        seen.add(key)
        parsed.append((item.station_id, hour, float(item.rain_mm)))
    return parsed


# ---------------------------------------------------------------- endpoints

@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/readings/batch", response_model=BatchResponse, status_code=201)
def submit_batch(batch: BatchSubmit) -> BatchResponse:
    """成批补报/更正。无效报送（含批内重复键）整批退回，不写任何数据。"""
    parsed = _parse_batch(batch)
    anchor_warnings: List[str] = []
    try:
        with db.connect() as conn:
            # 先探测哪些会变成更正、是否涉及复盘单端点被改成零，供整批成功后提示
            preview: List[Tuple[str, int, float, str, Optional[float]]] = []
            for station_id, hour, rain_mm in parsed:
                row = conn.execute(
                    "SELECT rain_mm FROM readings WHERE station_id=? AND hour=?",
                    (station_id, hour),
                ).fetchone()
                previous = None if row is None else float(row["rain_mm"])
                # 同值重复报送记为 unchanged，不计入插入/更正
                action = "inserted" if row is None else (
                    "corrected" if previous != rain_mm else "unchanged")
                preview.append((station_id, hour, rain_mm, action, previous))
            inserted = sum(1 for *_, action, _ in preview if action == "inserted")
            corrected = sum(1 for *_, action, _ in preview if action == "corrected")

            batch_id = db.create_batch(conn, batch.source, len(parsed),
                                       inserted, corrected)
            results: List[BatchItemResult] = []
            for station_id, hour, rain_mm, action, previous in preview:
                actual = db.upsert_reading(conn, station_id, hour, rain_mm, batch_id)
                if actual == "inserted":
                    results.append(BatchItemResult(
                        station_id=station_id, hour=times.hour_to_iso(hour),
                        rain_mm=rain_mm, action="inserted"))
                elif actual == "corrected":
                    results.append(BatchItemResult(
                        station_id=station_id, hour=times.hour_to_iso(hour),
                        rain_mm=rain_mm, action="corrected",
                        previous_rain_mm=previous))
                    if rain_mm == 0:
                        linked = conn.execute(
                            "SELECT id, status FROM cases WHERE station_id=?"
                            " AND (first_hour=? OR second_hour=?)",
                            (station_id, hour, hour),
                        ).fetchall()
                        for c in linked:
                            anchor_warnings.append(
                                f"复盘单 #{c['id']}（{c['status']}）的端点小时 "
                                f"{times.hour_to_iso(hour)} 被更正为零雨，"
                                f"该单无法复判（可重开新单）"
                            )
                else:  # unchanged：值相同的重复报送
                    results.append(BatchItemResult(
                        station_id=station_id, hour=times.hour_to_iso(hour),
                        rain_mm=rain_mm, action="unchanged",
                        previous_rain_mm=previous))
        return BatchResponse(
            batch_id=batch_id, accepted=len(parsed), corrected=corrected,
            inserted=inserted, anchor_zero_warnings=anchor_warnings, items=results)
    except HTTPException:
        raise
    except Exception as exc:  # 任何存储异常都整批回滚
        raise HTTPException(status_code=400, detail=f"报送无效，整批退回：{exc}")


@app.get("/readings", response_model=List[ReadingOut])
def query_readings(
    station_id: str = Query(..., min_length=1),
    start: str = Query(..., description="ISO8601 UTC，含端点"),
    end: str = Query(..., description="ISO8601 UTC，含端点"),
) -> List[ReadingOut]:
    try:
        start_hour = times.dt_to_hour(_parse_iso(start))
        end_hour = times.dt_to_hour(_parse_iso(end))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if end_hour < start_hour:
        raise HTTPException(status_code=422, detail="end 不得早于 start")
    with db.connect() as conn:
        data = db.get_readings(conn, station_id, start_hour, end_hour)
    return [
        ReadingOut(station_id=station_id, hour=times.hour_to_iso(h), rain_mm=v)
        for h, v in sorted(data.items())
    ]


@app.get("/readings/history")
def query_history(station_id: str, hour: str) -> dict:
    try:
        h = times.dt_to_hour(_parse_iso(hour))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    with db.connect() as conn:
        rows = db.get_history(conn, station_id, h)
    return {
        "station_id": station_id,
        "hour": times.hour_to_iso(h),
        "history": [
            {
                "batch_id": r["batch_id"],
                "changed_at": r["changed_at"],
                "rain_mm": r["rain_mm"],
                "previous_rain_mm": r["previous_rain_mm"],
            }
            for r in rows
        ],
    }


@app.post("/cases", response_model=CaseResponse, status_code=201)
def open_case(payload: CaseCreate) -> CaseResponse:
    """对同站两个有雨小时开复盘单并立即给出判定/最少补查清单。"""
    try:
        h1 = times.dt_to_hour(payload.first_hour)
        h2 = times.dt_to_hour(payload.second_hour)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if h1 == h2:
        raise HTTPException(status_code=422, detail="两个小时必须不同")
    if h1 > h2:
        h1, h2 = h2, h1

    with db.connect() as conn:
        readings = db.get_readings(conn, payload.station_id, h1, h2)
        if readings.get(h1, 0) <= 0 or readings.get(h2, 0) <= 0:
            raise HTTPException(
                status_code=422,
                detail="开单的两个小时在库中都必须是有雨读数（rain_mm > 0）",
            )
        try:
            asm = assess(h1, h2, readings)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        # 用一个系统批次承载开单动作，保证外键完整
        sys_batch_id = db.create_batch(conn, "case-open", 0, 0, 0)
        case_id = db.create_case(conn, payload.station_id, h1, h2, sys_batch_id)
        db.save_judgment(
            conn, case_id, sys_batch_id, asm.verdict, asm.reason,
            asm.split_window, json.dumps(asm.needed_hours), asm.needed_count)
        if asm.verdict in ("same", "split"):
            db.close_case(conn, case_id)
            status = "closed"
        else:
            status = "open"
        case_row = db.get_case(conn, case_id)
        judgment = db.get_latest_judgment(conn, case_id)

    return _case_response(case_row, judgment, status)


@app.get("/cases/{case_id}", response_model=CaseResponse)
def get_case_detail(case_id: int) -> CaseResponse:
    """按单号查原判及原清单。"""
    with db.connect() as conn:
        case_row = db.get_case(conn, case_id)
        if case_row is None:
            raise HTTPException(status_code=404, detail=f"复盘单 #{case_id} 不存在")
        judgment = db.get_latest_judgment(conn, case_id)
    return _case_response(case_row, judgment, case_row["status"])


@app.post("/cases/{case_id}/rejudge", response_model=RejudgeResponse)
def rejudge_case(case_id: int, payload: RejudgeSubmit) -> RejudgeResponse:
    """用一份现行已提交雨量重判。

    persist=true 时先按批量报送入库（同样整批事务、整批退回），再以
    库中最新读数重判；persist=false 时仅用提交数据试判，不改库。
    任一端点在所用读数中为零或缺报 → 无法复判。
    """
    parsed: List[Tuple[str, int, float]] = []
    seen: set[Tuple[str, int]] = set()
    for item in payload.readings:
        try:
            hour = times.dt_to_hour(item.hour)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        key = (item.station_id, hour)
        if key in seen:
            raise HTTPException(
                status_code=422,
                detail=f"批次内存在重复报送：station_id={item.station_id} "
                       f"hour={times.hour_to_iso(hour)}，整批退回",
            )
        seen.add(key)
        parsed.append((item.station_id, hour, float(item.rain_mm)))

    persisted_batch_id: Optional[int] = None
    with db.connect() as conn:
        case_row = db.get_case(conn, case_id)
        if case_row is None:
            raise HTTPException(status_code=404, detail=f"复盘单 #{case_id} 不存在")
        station_id = case_row["station_id"]
        h1, h2 = int(case_row["first_hour"]), int(case_row["second_hour"])

        if any(s != station_id for s, _, _ in parsed):
            raise HTTPException(
                status_code=422,
                detail=f"重判数据只允许包含本单测站 {station_id} 的读数，整批退回",
            )

        if payload.persist:
            try:
                inserted = corrected = 0
                for s, hour, rain_mm in parsed:
                    row = conn.execute(
                        "SELECT rain_mm FROM readings WHERE station_id=? AND hour=?",
                        (s, hour),
                    ).fetchone()
                    if row is None:
                        inserted += 1
                    elif float(row["rain_mm"]) != rain_mm:
                        corrected += 1
                persisted_batch_id = db.create_batch(
                    conn, payload.source, len(parsed), inserted, corrected)
                for s, hour, rain_mm in parsed:
                    db.upsert_reading(conn, s, hour, rain_mm, persisted_batch_id)
            except Exception as exc:
                raise HTTPException(status_code=400,
                                    detail=f"报送无效，整批退回：{exc}")
            readings = db.get_readings(conn, station_id, h1, h2)
        else:
            readings = db.get_readings(conn, station_id, h1, h2)
            for s, hour, rain_mm in parsed:
                if h1 <= hour <= h2:
                    readings[hour] = rain_mm

        # 任一端点改成零（或缺报）→ 无法复判
        endpoint_issue = _check_endpoints(h1, h2, readings)
        if endpoint_issue is not None:
            raise HTTPException(
                status_code=409,
                detail=f"无法复判：{endpoint_issue}。端点有雨小时是复盘单的前提，"
                       f"可另开新单；本次未产生判定记录",
            )
        try:
            asm = assess(h1, h2, readings)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        if payload.persist:
            # 只有正式入库的重判才写入判定历史；试判不落任何痕迹
            db.save_judgment(
                conn, case_id, persisted_batch_id, asm.verdict, asm.reason,
                asm.split_window, json.dumps(asm.needed_hours), asm.needed_count)
            if asm.verdict in ("same", "split"):
                db.close_case(conn, case_id)

    payload_out = _assessment_to_payload(case_id, asm, persisted_batch_id)
    return RejudgeResponse(**payload_out)


@app.get("/cases/{case_id}/judgments")
def list_judgments(case_id: int) -> dict:
    """列出该单历次判定（原判 + 各次重判）。"""
    with db.connect() as conn:
        if db.get_case(conn, case_id) is None:
            raise HTTPException(status_code=404, detail=f"复盘单 #{case_id} 不存在")
        rows = conn.execute(
            "SELECT * FROM case_judgments WHERE case_id=? ORDER BY id",
            (case_id,),
        ).fetchall()
    items = []
    for r in rows:
        needed = json.loads(r["needed_hours"])
        items.append({
            "judgment_id": r["id"],
            "batch_id": r["batch_id"],
            "verdict": r["verdict"],
            "reason": r["reason"],
            "split_window": (
                {"start": times.hour_to_iso(r["split_window_start"]),
                 "end": times.hour_to_iso(r["split_window_end"]), "hours": 6}
                if r["split_window_start"] is not None else None
            ),
            "needed_hours": _ranges_to_out([(int(a), int(b)) for a, b in needed]),
            "needed_count": r["needed_count"],
            "created_at": r["created_at"],
        })
    return {"case_id": case_id, "judgments": [
        {**it, "needed_hours": [x.model_dump() for x in it["needed_hours"]]}
        for it in items
    ]}


# ---------------------------------------------------------------- small utils

def _parse_iso(value: str):
    from datetime import datetime
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"时间格式无效：{value}（示例 2026-06-01T08:00:00Z）") from exc


def _check_endpoints(h1: int, h2: int,
                     readings: Dict[int, float]) -> Optional[str]:
    for label, h in (("首个", h1), ("第二个", h2)):
        if h not in readings:
            return f"{label}端点小时 {times.hour_to_iso(h)} 缺少读数"
        if readings[h] <= 0:
            return f"{label}端点小时 {times.hour_to_iso(h)} 为零雨"
    return None


def _case_response(case_row, judgment_row, status: str) -> CaseResponse:
    needed_raw = json.loads(judgment_row["needed_hours"])
    split_window = None
    if judgment_row["split_window_start"] is not None:
        s, e = int(judgment_row["split_window_start"]), int(judgment_row["split_window_end"])
        split_window = HourRange(
            start=times.hour_to_iso(s), end=times.hour_to_iso(e), hours=e - s + 1)
    return CaseResponse(
        case_id=case_row["id"],
        station_id=case_row["station_id"],
        first_hour=times.hour_to_iso(int(case_row["first_hour"])),
        second_hour=times.hour_to_iso(int(case_row["second_hour"])),
        status=status,
        verdict=judgment_row["verdict"],
        reason=judgment_row["reason"],
        split_window=split_window,
        needed_hours=_ranges_to_out([(int(a), int(b)) for a, b in needed_raw]),
        needed_count=int(judgment_row["needed_count"]),
        batch_id=(None if judgment_row["batch_id"] is None
                  else int(judgment_row["batch_id"])),
    )
