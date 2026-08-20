"""Opening Move Strike scheduler — THIRD sibling loop, advisory-only.

A deliberate SIBLING of app/services/auto_schedule.py (trading engine) and
app/ai_intel/scheduler.py (AI advisory) — never a modification of either.
Same shape: module `_state` + roll_date, `fired` set, testable
`run_tick(now=None)`, exception-proof `_loop`, start/stop, restart-safe
reconstruction from persisted rows (no run-log table needed here — the
prediction/outcome rows themselves are the record).

Daily jobs (IST, second-precision — minute-only comparisons have bitten this
codebase before):

  09:05:00            prep            prev-day H/L/C levels (tolerated failure)
  09:11:30–09:13:00   predict         run_prediction; RETRY does not consume
                                      `fired`; first tick past the deadline
                                      persists SKIPPED_LATE
  09:14:30            arm_sampler     spawn the 1Hz outcome sampler task
                                      (it sleeps to exactly 09:15:00)
  09:21:30            outcome_fallback 1-min-candle recovery when the sampler
                                      left no rows (e.g. restart at 09:16)

No kill switch of its own: with the AI master disabled there is no Phase-1 row
and the prediction lands as NO_TRADE(NO_DIRECTION); the sampler only arms when
candidates exist.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_TICK_SECONDS = 20

# ponytail: single index; extend to a list when the chain/master go multi-index.
_INDEX = "NIFTY"

PREP_TIME_IST = "09:05:00"
PREDICT_FIRE_TIME_IST = "09:11:30"
PREDICT_DEADLINE_IST = "09:13:00"
ARM_SAMPLER_TIME_IST = "09:14:30"
OUTCOME_FALLBACK_TIME_IST = "09:21:30"


class _OpeningMoveState:
    def __init__(self) -> None:
        self.date: str | None = None
        self.fired: set[str] = set()
        self.reconstructed = False
        self.prev_day_levels: dict[str, float] | None = None
        self.last_predict_result: dict[str, Any] | None = None
        self.sampler_task: asyncio.Task | None = None

    def roll_date(self, today: str) -> None:
        if self.date != today:
            self.date = today
            self.fired = set()
            self.reconstructed = False
            self.prev_day_levels = None
            self.last_predict_result = None
            self.sampler_task = None


_state = _OpeningMoveState()
_task: asyncio.Task | None = None
_running = False


def _now() -> datetime:
    return datetime.now(_IST)


def _hhmmss_to_seconds(s: str) -> int:
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def _now_seconds(now: datetime) -> int:
    return now.hour * 3600 + now.minute * 60 + now.second


def _is_market_day(now: datetime) -> bool:
    from app.models.market_session import is_market_day
    return is_market_day(_INDEX, now)


async def _reconstruct_fired(today: str) -> None:
    """Restart-safe: the persisted rows ARE the record. A prediction row means
    predict (and prep) already ran; outcome rows mean the capture jobs ran.
    A restart inside 09:15–09:20 loses the in-memory sampler — the 09:21:30
    fallback then recovers at candle resolution."""
    try:
        from db.opening_move_models import get_outcomes, get_prediction
        if await get_prediction(today, _INDEX) is not None:
            _state.fired.update({"prep", "predict"})
        if await get_outcomes(today, _INDEX):
            _state.fired.update({"arm_sampler", "outcome_fallback"})
    except Exception as exc:
        logger.warning("OPENING_MOVE_RECONSTRUCT_ERROR | %s: %s", type(exc).__name__, exc)
    _state.reconstructed = True


async def run_tick(now: datetime | None = None) -> None:
    now = now or _now()
    if not _is_market_day(now):
        return
    today = now.strftime("%Y-%m-%d")
    _state.roll_date(today)
    if not _state.reconstructed:
        await _reconstruct_fired(today)

    sec = _now_seconds(now)

    # 09:05 — prev-day levels (tolerated failure: model flags LEVELS_UNAVAILABLE).
    if "prep" not in _state.fired and sec >= _hhmmss_to_seconds(PREP_TIME_IST):
        _state.fired.add("prep")
        from app.services.opening_move_service import fetch_prev_day_levels
        _state.prev_day_levels = await fetch_prev_day_levels(_INDEX, today)
        logger.info("OPENING_MOVE_PREP | levels=%s", _state.prev_day_levels)

    # 09:11:30 → 09:13:00 — predict (RETRY does not consume `fired`).
    if "predict" not in _state.fired and sec >= _hhmmss_to_seconds(PREDICT_FIRE_TIME_IST):
        from app.services.opening_move_service import run_prediction
        if sec > _hhmmss_to_seconds(PREDICT_DEADLINE_IST):
            from db.opening_move_models import get_prediction, upsert_prediction
            _state.fired.add("predict")
            # Only stamp SKIPPED_LATE when nothing was persisted today. The
            # upsert rewrites every column, so an unconditional write would
            # destroy a real prediction (e.g. an operator's POST /run at
            # 09:14) and leave arm_sampler with no candidates to measure.
            if await get_prediction(today, _INDEX) is not None:
                logger.info("OPENING_MOVE_DEADLINE_PASSED | row already exists — kept")
            else:
                reason = (_state.last_predict_result or {}).get("reason", "DEADLINE_PASSED")
                await upsert_prediction({
                    "tradingDate": today, "index": _INDEX, "status": "SKIPPED_LATE",
                    "noTradeReason": reason, "triggerType": "SCHEDULED",
                    "probabilityBasis": "MODEL_UNCALIBRATED", "candidates": [],
                })
                logger.warning("OPENING_MOVE_SKIPPED_LATE | index=%s | lastRetry=%s",
                               _INDEX, reason)
        else:
            # Hard budget to the 09:13 deadline, mirroring the watchdog phases.py
            # already puts on its own pre-open work. Without it a stalled broker
            # call (the SDK sets no socket timeout) would block this tick, and
            # with it every later job — deadline, sampler arming, fallback — for
            # the rest of the session.
            budget = max(_hhmmss_to_seconds(PREDICT_DEADLINE_IST) - sec, 5)
            try:
                result = await asyncio.wait_for(
                    run_prediction(_INDEX, today, now,
                                   prev_day_levels=_state.prev_day_levels),
                    timeout=budget,
                )
            except asyncio.TimeoutError:
                # Deliberately NOT marked fired: the next tick is past the
                # deadline and writes SKIPPED_LATE, and 09:14:30 arming still
                # happens on schedule.
                logger.warning("OPENING_MOVE_PREDICT_WATCHDOG | budget=%.1fs", budget)
                result = {"status": "RETRY", "reason": "WATCHDOG_TIMEOUT"}
            _state.last_predict_result = result
            if result.get("status") != "RETRY":
                _state.fired.add("predict")
            else:
                logger.info("OPENING_MOVE_PREDICT_RETRY | reason=%s", result.get("reason"))

    # 09:14:30 — arm the 1Hz sampler (only when there is something to measure).
    if "arm_sampler" not in _state.fired and sec >= _hhmmss_to_seconds(ARM_SAMPLER_TIME_IST):
        _state.fired.add("arm_sampler")
        from db.opening_move_models import get_prediction
        pred = await get_prediction(today, _INDEX)
        if pred and pred.get("candidates"):
            from app.services.opening_move_service import capture_outcomes
            _state.sampler_task = asyncio.create_task(capture_outcomes(_INDEX, today))
            logger.info("OPENING_MOVE_SAMPLER_ARMED")
        else:
            logger.info("OPENING_MOVE_SAMPLER_NOT_ARMED | no candidates")

    # 09:21:30 — candle fallback when the sampler left nothing.
    if "outcome_fallback" not in _state.fired and sec >= _hhmmss_to_seconds(OUTCOME_FALLBACK_TIME_IST):
        _state.fired.add("outcome_fallback")
        from db.opening_move_models import get_outcomes, get_prediction
        pred = await get_prediction(today, _INDEX)
        if pred and pred.get("candidates"):
            existing = await get_outcomes(today, _INDEX)
            if not any(o.get("captureSource") == "SAMPLER_1S" for o in existing):
                from app.services.opening_move_service import capture_outcomes_fallback
                await capture_outcomes_fallback(_INDEX, today)


def scheduler_status() -> dict[str, Any]:
    return {
        "running": _running,
        "date": _state.date,
        "fired": sorted(_state.fired),
        "lastPredictResult": (_state.last_predict_result or {}).get("status"),
        "samplerActive": bool(_state.sampler_task and not _state.sampler_task.done()),
    }


# ── lifecycle ────────────────────────────────────────────────────────────────
async def _loop() -> None:
    logger.info("OPENING_MOVE_SCHEDULER_STARTED")
    while _running:
        try:
            await run_tick()
        except Exception as exc:  # never let the loop die
            logger.warning("OPENING_MOVE_TICK_ERROR | %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(_TICK_SECONDS)
    logger.info("OPENING_MOVE_SCHEDULER_STOPPED")


def start_scheduler() -> None:
    global _task, _running
    if _running:
        return
    _running = True
    _task = asyncio.create_task(_loop())


async def stop_scheduler() -> None:
    global _task, _running
    _running = False
    # Cancel the outcome sampler too — a shutdown inside 09:15–09:20 would
    # otherwise leave a 5-minute loop hitting the broker from a torn-down
    # process ("Task was destroyed but it is pending").
    sampler = _state.sampler_task
    if sampler is not None and not sampler.done():
        sampler.cancel()
        try:
            await sampler
        except (asyncio.CancelledError, Exception):
            pass
    _state.sampler_task = None
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
