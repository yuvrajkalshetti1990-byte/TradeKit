"""Opening Move Strike — HTTP surface (advisory-only, read + one manual re-run).

/scorecard is the method-comparison artifact: per ranking method, the daily
winner's ACTUAL 1-minute results. The decision between MAX MOVEMENT and
RISK-ADJUSTED is made from this data by the operator — never encoded in code.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.services import opening_move_model as omm
from db.opening_move_models import (
    count_outcome_sessions,
    get_all_outcomes,
    get_all_predictions,
    get_outcomes,
    get_prediction,
    get_predictions_page,
)

router = APIRouter(prefix="/api/v1/opening-move", tags=["opening-move"])

_IST = ZoneInfo("Asia/Kolkata")

_last_manual_run: dict[str, float] = {}
_RATE_LIMIT_SECONDS = 60.0


def _today() -> str:
    return datetime.now(_IST).strftime("%Y-%m-%d")


@router.get("/today")
async def get_today(index: str = "NIFTY") -> dict[str, Any]:
    index = (index or "NIFTY").strip().upper()
    trading_date = _today()
    prediction = await get_prediction(trading_date, index)
    outcomes = await get_outcomes(trading_date, index)
    sessions = await count_outcome_sessions(index)
    params = omm.load_params()
    return {"status": "success", "data": {
        "tradingDate": trading_date,
        "index": index,
        "prediction": prediction,
        "outcomes": outcomes,
        "outcomeSessions": sessions,
        "observationSessions": int(params["observationSessions"]),
        "observationMode": sessions < int(params["observationSessions"]),
    }}


@router.get("/history")
async def get_history(index: str = "NIFTY", page: int = 1, pageSize: int = 20) -> dict[str, Any]:
    index = (index or "NIFTY").strip().upper()
    data = await get_predictions_page(index, page, pageSize)
    return {"status": "success", "data": data}


@router.get("/scorecard")
async def get_scorecard(index: str = "NIFTY") -> dict[str, Any]:
    """Per-method actual 1-minute performance + predicted-vs-realized hit-rate
    calibration. Presents both methods symmetrically — no winner wording."""
    index = (index or "NIFTY").strip().upper()
    outcomes = await get_all_outcomes(index)
    # Only the primary 60s horizon scores, and only SAMPLER_1S rows: the two
    # capture paths do not define a "hit" the same way (discrete samples vs
    # bar-high touch), so mixing them would bias hit10Rate by capture method —
    # the one variable this endpoint exists to hold constant.
    one_min = {(o["tradingDate"], o["label"], o["optionType"]): o
               for o in outcomes
               if o["horizonS"] == 60 and o["captureSource"] == "SAMPLER_1S"}
    excluded_fallback = len({o["tradingDate"] for o in outcomes
                             if o["horizonS"] == 60
                             and o["captureSource"] == "CANDLES_FALLBACK"})

    history = {"rows": await get_all_predictions(index)}
    methods: dict[str, dict[str, Any]] = {
        "MAX_MOVEMENT": {"winnerKey": "maxMoveWinner"},
        "RISK_ADJUSTED": {"winnerKey": "riskAdjWinner"},
    }
    result = []
    for method, cfg in methods.items():
        rows = []
        p10_pred, p15_pred = [], []
        for pred in history["rows"]:
            label = pred.get(cfg["winnerKey"])
            side = pred.get("optionSide")
            if not label or not side:
                continue
            o = one_min.get((pred.get("tradingDate"), label, side))
            if not o:
                continue
            rows.append(o)
            cand = next((c for c in pred.get("candidates", [])
                         if c.get("label") == label), None)
            if cand and cand.get("p10") is not None:
                p10_pred.append(cand["p10"])
            if cand and cand.get("p15") is not None:
                p15_pred.append(cand["p15"])
        n = len(rows)
        hit10 = sum(1 for o in rows if o["hit10"])
        hit15 = sum(1 for o in rows if o["hit15"])
        result.append({
            "method": method,
            "sessions": n,
            "hit10Count": hit10,
            "hit15Count": hit15,
            "hit10Rate": round(hit10 / n, 4) if n else None,
            "hit15Rate": round(hit15 / n, 4) if n else None,
            "avgMovePts": round(sum(o["movePts"] for o in rows) / n, 2) if n else None,
            "avgMfePts": round(sum(o["mfePts"] for o in rows) / n, 2) if n else None,
            "avgMaePts": round(sum(o["maePts"] for o in rows) / n, 2) if n else None,
            "avgPredictedP10": round(sum(p10_pred) / len(p10_pred), 4) if p10_pred else None,
            "avgPredictedP15": round(sum(p15_pred) / len(p15_pred), 4) if p15_pred else None,
        })
    sessions = await count_outcome_sessions(index)
    params = omm.load_params()
    return {"status": "success", "data": {
        "index": index,
        "methods": result,
        "outcomeSessions": sessions,
        "observationSessions": int(params["observationSessions"]),
        "observationMode": sessions < int(params["observationSessions"]),
        "probabilityBasis": "MODEL_UNCALIBRATED",
        "scoredCaptureSource": "SAMPLER_1S",
        "excludedFallbackSessions": excluded_fallback,
    }}


@router.post("/run")
async def post_run(index: str = "NIFTY") -> Any:
    """Manual re-run. Rate-limited per index (stop rapid clicking, not survive
    a bounce). Past the 09:13 deadline the row still computes but is flagged
    LATE_RUN — honest, advisory-only."""
    index = (index or "NIFTY").strip().upper()
    now_monotonic = time.monotonic()
    last = _last_manual_run.get(index)
    if last is not None and (now_monotonic - last) < _RATE_LIMIT_SECONDS:
        wait_s = _RATE_LIMIT_SECONDS - (now_monotonic - last)
        return JSONResponse(status_code=429, content={
            "status": "error", "code": "RATE_LIMITED",
            "message": f"Manual re-run rate-limited; retry in {wait_s:.0f}s",
        })
    _last_manual_run[index] = now_monotonic

    from app.services.opening_move_scheduler import (
        PREDICT_DEADLINE_IST, _hhmmss_to_seconds, _now_seconds, _state,
    )
    from app.services.opening_move_service import run_prediction

    now = datetime.now(_IST)
    result = await run_prediction(
        index, _today(), now, trigger_type="MANUAL",
        prev_day_levels=_state.prev_day_levels,
    )
    if (result.get("status") not in ("RETRY",)
            and _now_seconds(now) > _hhmmss_to_seconds(PREDICT_DEADLINE_IST)
            and "LATE_RUN" not in result.get("flags", [])):
        result.setdefault("flags", []).append("LATE_RUN")
        from db.opening_move_models import upsert_prediction
        await upsert_prediction(result)  # persist the flag so /today shows it
    return {"status": "success", "data": result}
