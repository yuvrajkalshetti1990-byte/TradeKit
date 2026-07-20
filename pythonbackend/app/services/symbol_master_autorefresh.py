"""SM-AUTO — self-healing Symbol Master freshness.

Root cause this fixes PERMANENTLY: the active FYERS master
(``data/sm-extract/CompactScrip.csv``) is a static snapshot. Once every weekly
contract in it has expired (each weekly roll), expiry resolution degrades to
monthly-only — the Auto Strike preview / config popup then shows wrong expiry
details. The production server heals via its ops refresh; a local/dev machine
never did, so the same regression kept returning after every roll. The earlier
fix (STALE_MASTER_SUSPECTED warning, exp-roll follow-up) only *surfaced* the
staleness — nothing repaired it.

This service makes every deployment self-healing:

  * ``detect_weekly_staleness()`` — an index that historically HAS weekly
    contracts in the master but has NO weekly >= today (while future rows
    still exist) is a stale snapshot. Exactly the STALE_MASTER_SUSPECTED rule;
    structurally monthly-only indices (e.g. BANKNIFTY) can never read stale.
    A missing/unloadable master is also treated as needing refresh.
  * ``maybe_auto_refresh()`` — guarded + throttled wrapper around the EXISTING
    ``scripts/refresh_fyers_symbol_master.run_refresh(replace_active=True)``
    (download from public FYERS URLs → transform → validation + replacement
    gate → backup → atomic replace → sidecar meta), then
    ``symbol_master.reload()`` so NO backend restart is needed.

Triggers (both funnel through the same guard/throttle):
  * backend startup (main.py lifespan step — fire-and-forget)
  * ``GET /api/v1/broker/expiries`` when it computes STALE_MASTER_SUSPECTED,
    so a long-running backend heals the moment the config popup is opened.

Safety (fail-closed, never silent):
  * HARD SKIP while any engine is running — the master is never swapped under
    a live session.
  * Throttled to one attempt per ``_MIN_ATTEMPT_INTERVAL`` per process, and
    never concurrent.
  * Any failure keeps the old master untouched (run_refresh only replaces
    after its validation + replacement gate PASS) and the loud
    STALE_MASTER_SUSPECTED warning stays. No fabricated expiries, no silent
    fallback (Architecture Law #4: this is a documented, loud data refresh —
    not a trading fallback).
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

# At most one refresh attempt per process per interval — the public FYERS CSVs
# update daily; anything more frequent is pointless load.
_MIN_ATTEMPT_INTERVAL = timedelta(hours=6)

_state_lock = threading.Lock()
_last_attempt_at: datetime | None = None
_last_result: dict[str, Any] | None = None
_refresh_in_progress = False


def _skip(reason: str, trigger: str) -> dict[str, Any]:
    logger.info("SM_AUTO_REFRESH_SKIPPED | trigger=%s | reason=%s", trigger, reason)
    return {"refreshed": False, "skipped": True, "reason": reason}


def detect_weekly_staleness() -> dict[str, Any]:
    """Staleness verdict over the loaded master. Never raises.

    stale=True when (a) the master cannot be loaded at all, or (b) a weekly-
    trading index has future rows but NO weekly contract >= today — i.e. the
    snapshot outlived its weeklies. This is BY CONSTRUCTION the same rule as
    the beca06b STALE_MASTER_SUSPECTED warning in broker_expiries: same
    classification (_classify_expiries), same monthly-only exemption
    (_MONTHLY_ONLY_INDICES) — one staleness authority, imported not duplicated.
    """
    try:
        import app.models.symbol_master as sm
        from app.services.expiry_classification import (
            _classify_expiries, _MONTHLY_ONLY_INDICES, _SUPPORTED_INDICES,
        )

        ok, err = sm.ensure_loaded()
        if not ok:
            return {"stale": True, "reason": f"MASTER_NOT_LOADED:{err}", "staleIndices": []}

        today = datetime.now(IST).date()
        stale_indices: list[str] = []
        for idx in sorted(_SUPPORTED_INDICES):
            if idx in _MONTHLY_ONLY_INDICES:
                continue  # structurally monthly-only — expected, never staleness
            all_exp = sm.list_expiry_dates(idx)
            if not all_exp:
                continue
            weeklies, _monthlies = _classify_expiries(all_exp)
            future = [d for d in all_exp if d >= today]
            future_weeklies = [d for d in weeklies if d >= today]
            if future and not future_weeklies:
                stale_indices.append(idx)
        return {
            "stale": bool(stale_indices),
            "reason": ("NO_FUTURE_WEEKLY:" + ",".join(stale_indices)) if stale_indices else "FRESH",
            "staleIndices": stale_indices,
        }
    except Exception as exc:  # noqa: BLE001 — detection must never break a caller
        logger.warning("SM_AUTO_REFRESH_DETECT_ERROR | %s: %s", type(exc).__name__, exc)
        return {"stale": False, "reason": f"DETECT_ERROR:{type(exc).__name__}", "staleIndices": []}


def _any_engine_running() -> list[str]:
    try:
        from app.strategy.strategy_runner import get_all_runners
        return [name for name, r in get_all_runners().items()
                if getattr(getattr(r, "state", None), "engine_running", False)]
    except Exception:  # noqa: BLE001 — unknown engine state → fail-closed (treat as running)
        return ["UNKNOWN"]


async def maybe_auto_refresh(trigger: str) -> dict[str, Any]:
    """Refresh the master iff stale, guarded and throttled. Never raises.

    Returns a small result dict (also kept in module state for observability).
    """
    global _last_attempt_at, _refresh_in_progress, _last_result
    try:
        staleness = detect_weekly_staleness()
        if not staleness["stale"]:
            return {"refreshed": False, "reason": staleness["reason"]}

        running = _any_engine_running()
        if running:
            return _skip(f"ENGINE_RUNNING:{','.join(running)}", trigger)

        with _state_lock:
            now = datetime.now(IST)
            if _refresh_in_progress:
                return _skip("ALREADY_IN_PROGRESS", trigger)
            if _last_attempt_at is not None and now - _last_attempt_at < _MIN_ATTEMPT_INTERVAL:
                return _skip("THROTTLED", trigger)
            _last_attempt_at = now
            _refresh_in_progress = True

        try:
            logger.warning("SM_AUTO_REFRESH_TRIGGERED | trigger=%s | %s",
                           trigger, staleness["reason"])
            from scripts.refresh_fyers_symbol_master import run_refresh
            report = await asyncio.to_thread(run_refresh, replace_active=True)

            if report.get("activeFileReplaced"):
                import app.models.symbol_master as sm
                ok, err = sm.reload()
                verdict = detect_weekly_staleness()
                result = {
                    "refreshed": True, "reloadOk": ok, "reloadError": err,
                    "rowCount": sm.master_info().get("rowCount"),
                    "postRefreshStale": verdict["stale"],
                }
                logger.warning(
                    "SM_AUTO_REFRESH_OK | trigger=%s | rows=%s | reload_ok=%s | post_stale=%s",
                    trigger, result["rowCount"], ok, verdict["stale"])
            else:
                blocked = (report.get("replacementBlocked")
                           or (report.get("validation") or {}).get("errors")
                           or report.get("message") or "UNKNOWN")
                result = {"refreshed": False, "reason": f"REFRESH_BLOCKED:{blocked}"}
                logger.error("SM_AUTO_REFRESH_FAILED | trigger=%s | blocked=%s", trigger, blocked)
            with _state_lock:
                _last_result = dict(result)
            return result
        finally:
            with _state_lock:
                _refresh_in_progress = False
    except Exception as exc:  # noqa: BLE001 — auto-heal must never take anything down
        logger.error("SM_AUTO_REFRESH_ERROR | trigger=%s | %s: %s",
                     trigger, type(exc).__name__, exc)
        return {"refreshed": False, "reason": f"ERROR:{type(exc).__name__}"}


def kick_background_refresh(trigger: str) -> None:
    """Fire-and-forget refresh from sync/route contexts. Guard/throttle inside."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(maybe_auto_refresh(trigger))
    except RuntimeError:
        pass  # no running loop (unit-test/sync context) — caller can await directly


def last_state() -> dict[str, Any]:
    """Read-only observability snapshot."""
    with _state_lock:
        return {
            "lastAttemptAt": _last_attempt_at.isoformat() if _last_attempt_at else None,
            "inProgress": _refresh_in_progress,
            "lastResult": dict(_last_result) if _last_result else None,
        }
