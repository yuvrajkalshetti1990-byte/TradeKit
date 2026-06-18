"""Automation settings + status API (Phase A).

  GET  /api/v1/automation/settings  — current persisted automation settings
  PUT  /api/v1/automation/settings  — validate + persist automation settings
  GET  /api/v1/automation/status    — display status (placeholders in Phase A)

PAPER-only. These endpoints persist user preferences ONLY. They do NOT start the
engine, fetch quotes, select strikes, or schedule anything (Phases B/C). No
broker calls, no LIVE enablement, no engine control.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from app.services import automation_settings as au
from app.services import strike_selection_master as sm

router = APIRouter(prefix="/api/v1/automation", tags=["automation"])


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    return {"status": "success", "data": au.load_settings()}


@router.put("/settings")
async def put_settings(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        saved = au.save_settings(payload or {})
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"status": "error", "code": "INVALID_AUTOMATION_SETTINGS",
                     "message": str(exc)},
        )
    return {"status": "success", "data": saved}


@router.get("/status")
async def get_status() -> dict[str, Any]:
    """Display-only status. In Phase A the scheduler and Strike Selection Master
    do not exist yet, so run/warmup/source fields are explicit placeholders
    (wired in Phases B/C). Configured times are echoed for the UI."""
    s = au.load_settings()
    master = await sm.get_status(s["defaultIndex"])
    from app.services import auto_schedule as sch
    sched = sch.scheduler_status()
    return {
        "status": "success",
        "data": {
            "autoStartEnabled": s["autoStartPaperEngineEnabled"],
            "autoStartTimeIst": s["autoStartPaperEngineTimeIst"],
            "autoStartLastRun": sched["lastPrepareRun"],
            "warmupStatus": sched["warmupStatus"],
            "autoStrikeEnabled": s["autoStrikeSelectionEnabled"],
            "autoStrikeTimeIst": s["autoStrikeSelectionTimeIst"],
            "autoStrikeLastRun": sched["lastSelectRun"],
            "strikeSelectionSource": master["source"],   # real master status
            "quoteFreshness": master.get("freshnessAgeS"),
            "nextRunIst": sched["nextRunIst"],
            "schedulerWired": sched["schedulerWired"],
            "lastSelectResult": sched["lastSelectResult"],
            "lastStartRun": sched["lastStartRun"],
            "defaultIndex": s["defaultIndex"],
        },
    }


@router.get("/strike-master")
async def get_strike_master(index: str = "NIFTY", date: str | None = None) -> dict[str, Any]:
    """Current Strike Selection Master status + row for (index, date=today)."""
    status = await sm.get_status(index, date)
    current = await sm.get_current(index, date or sm.ist_today_str())
    return {"status": "success", "data": {"statusInfo": status, "current": current}}


@router.post("/strike-master/manual")
async def post_strike_master_manual(payload: dict[str, Any] = Body(...)) -> Any:
    """Save a MANUAL strike selection. MANUAL wins for the trading date and is
    never overwritten by AUTO. PAPER-only; no engine control, no broker call."""
    index = str(payload.get("index") or "NIFTY")
    strikes = payload.get("strikes")
    expiry = payload.get("expiry")
    if not strikes:
        return JSONResponse(
            status_code=422,
            content={"status": "error", "code": "MISSING_STRIKES",
                     "message": "Manual selection requires 'strikes'."},
        )
    date = str(payload.get("date") or sm.ist_today_str())
    result = await sm.save_manual_selection(index, date, strikes, expiry)
    return {"status": "success", "data": result}
