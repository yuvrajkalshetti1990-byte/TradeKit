"""Daily Market-Open Straddle Report — generation service (advisory-only).

Computes the 09:15 ATM short-straddle actuals (gap, entry premium, 1-min & 3-min
P&L) for the tracked indices, and — for NIFTY only — snapshots the AI Decision
Engine's already-computed factors/prediction for the same day. Persists one row per
(trading_date, index) via db/straddle_report_models.

Design guarantees:
  - Advisory ONLY. No broker order path, no StrategyRunner touch, no writes to any
    existing table. Reads AI data from the `ai_*` tables (read-only) and never
    recomputes it.
  - Rate-safe: ALL historical candle fetches go through `fetch_symbol_history`
    (shared `_history_semaphore`, 429-retry, 30s cache) so the report can never
    starve the live tick loop. The single option-chain call per index is run
    off-thread. Call volume is tiny (a handful per index).
  - Fail-open: every index is wrapped so one failure can't abort the rest, and the
    scheduler swallows any exception from this module.

AI coverage: the AI engine runs NIFTY-only, so only the NIFTY row carries factors;
BANKNIFTY/SENSEX rows leave the AI fields None (rendered as `—`). Never fabricate
factors for an index the AI didn't run.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any

from app.models.fyers_model import fetch_symbol_history, get_fyers_instance
from db.ai_models import get_latest_prediction, get_prediction_outcome
from db.straddle_report_models import (
    get_straddle_report,
    upsert_straddle_report,
)

logger = logging.getLogger(__name__)

# Indices + the first F&O stock (BAJFINANCE). More stocks are a fast-follow —
# each needs its lot_size/step verified against a live Fyers option chain
# (lot sizes are periodically revised by NSE and are NOT in the local index-only
# symbol master extract, so they cannot be derived automatically here).
# BAJFINANCE verified live 2026-07-31: spot NSE:BAJFINANCE-EQ, real strikes seen
# 1080/1090 (step=10), lot_size=1250 (post 4:1 bonus + 2:1 split adjustment,
# effective 2025-06-16 — cross-checked against two independent sources).
INSTRUMENTS: dict[str, dict[str, Any]] = {
    "NIFTY": {"symbol": "NSE:NIFTY50-INDEX", "lot_size": 65, "step": 50},
    "BANKNIFTY": {"symbol": "NSE:NIFTYBANK-INDEX", "lot_size": 15, "step": 100},
    "SENSEX": {"symbol": "BSE:SENSEX-INDEX", "lot_size": 10, "step": 100},
    "BAJFINANCE": {"symbol": "NSE:BAJFINANCE-EQ", "lot_size": 1250, "step": 10},
}


# ── Fyers helpers (all rate-safe) ───────────────────────────────────────────
async def _fetch_prev_trading_day_close(symbol: str, target: date) -> float | None:
    """Last daily close strictly before target_date (last 15 calendar days)."""
    start = target - timedelta(days=15)
    candles = await fetch_symbol_history(
        symbol,
        resolution="D",
        range_from=start.strftime("%Y-%m-%d"),
        range_to=(target - timedelta(days=1)).strftime("%Y-%m-%d"),
    )
    if not candles:
        return None
    return float(candles[-1]["close"])


async def _fetch_today_1min(symbol: str, target: date) -> list[dict[str, Any]]:
    """1-min candles for the target date (list of {open,high,low,close,volume})."""
    ds = target.strftime("%Y-%m-%d")
    return await fetch_symbol_history(symbol, resolution="1", range_from=ds, range_to=ds)


async def _resolve_option_symbols(
    spot_symbol: str, atm_strike: float
) -> tuple[str | None, str | None]:
    """CE/PE Fyers symbols for the ATM strike via the live option chain.

    Uses the raw per-symbol `fyers.optionchain` (the shared
    `fetch_fyers_option_chain` wrapper is NIFTY-hardcoded and cannot resolve
    BANKNIFTY/SENSEX legs). Run off-thread so it never blocks the event loop.
    Single call per index — cheap.
    """
    fyers = get_fyers_instance()
    if not fyers:
        return None, None
    resp = await asyncio.to_thread(
        fyers.optionchain, {"symbol": spot_symbol, "strikecount": 20}
    )
    opts = (resp or {}).get("data", {}).get("optionsChain", []) or []
    ce_sym = pe_sym = None
    for o in opts:
        if o.get("strike_price") != atm_strike:
            continue
        if o.get("option_type") == "CE" and not ce_sym:
            ce_sym = o.get("symbol")
        elif o.get("option_type") == "PE" and not pe_sym:
            pe_sym = o.get("symbol")
    return ce_sym, pe_sym


# ── AI snapshot (NIFTY only, read-only) ─────────────────────────────────────
def _loads(raw: Any) -> Any:
    if raw is None or not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


async def _snapshot_ai(index_name: str, trading_date: str) -> dict[str, Any]:
    """Snapshot the latest AI prediction for the date/index. NIFTY-only in
    practice; other indices return an all-None snapshot (no AI run)."""
    empty = {
        "aiPredictionId": None, "aiDirection": None, "aiConfidence": None,
        "aiStrategyRec": None, "aiPremiumOutlook": None, "aiFactors": None,
    }
    if index_name not in ("NIFTY",):
        return empty
    # Prefer Phase 2 (candle-confirmed, ~09:18); fall back to Phase 1 (pre-open).
    pred = (await get_latest_prediction(index_name, 2, trading_date)
            or await get_latest_prediction(index_name, 1, trading_date))
    if not pred:
        return empty
    forecast = _loads(pred.get("premium_forecast_json")) or {}
    outlook = forecast.get("premiumOutlook") if isinstance(forecast, dict) else None
    return {
        "aiPredictionId": pred.get("id"),
        "aiDirection": pred.get("direction"),
        "aiConfidence": pred.get("confidence_calibrated"),
        "aiStrategyRec": pred.get("strategy_rec"),
        "aiPremiumOutlook": outlook,
        "aiFactors": _loads(pred.get("factors_json")) or [],
    }


# ── Report builder ──────────────────────────────────────────────────────────
async def build_report_for_index(
    index_name: str, target: date
) -> dict[str, Any] | None:
    """Compute the straddle actuals + AI snapshot for one index. Returns the
    compact payload dict, or None if the market-open data is unavailable."""
    inst = INSTRUMENTS.get(index_name)
    if not inst:
        return None
    spot_sym, lot, step = inst["symbol"], inst["lot_size"], inst["step"]
    trading_date = target.strftime("%Y-%m-%d")

    spot_candles = await _fetch_today_1min(spot_sym, target)
    if not spot_candles:
        return None
    spot_open = float(spot_candles[0]["open"])

    prev_close = await _fetch_prev_trading_day_close(spot_sym, target)
    gap_pts = (spot_open - prev_close) if prev_close is not None else None

    atm_strike = round(spot_open / step) * step
    ce_sym, pe_sym = await _resolve_option_symbols(spot_sym, atm_strike)
    if not ce_sym or not pe_sym:
        return None

    y_ce = await _fetch_prev_trading_day_close(ce_sym, target)
    y_pe = await _fetch_prev_trading_day_close(pe_sym, target)
    y_total = (y_ce + y_pe) if (y_ce is not None and y_pe is not None) else None

    ce_candles = await _fetch_today_1min(ce_sym, target)
    pe_candles = await _fetch_today_1min(pe_sym, target)
    if not ce_candles or not pe_candles:
        return None

    t_ce_open = float(ce_candles[0]["open"])
    t_pe_open = float(pe_candles[0]["open"])
    entry_total = t_ce_open + t_pe_open

    exit_1m = float(ce_candles[0]["close"]) + float(pe_candles[0]["close"])
    pnl_1m = (entry_total - exit_1m) * lot

    pnl_3m = None
    if len(ce_candles) >= 3 and len(pe_candles) >= 3:
        exit_3m = float(ce_candles[2]["close"]) + float(pe_candles[2]["close"])
        pnl_3m = (entry_total - exit_3m) * lot

    ai = await _snapshot_ai(index_name, trading_date)

    payload: dict[str, Any] = {
        "tradingDate": trading_date,
        "indexName": index_name,
        "lotSize": lot,
        "gapPts": round(gap_pts, 2) if gap_pts is not None else None,
        "spotOpen": round(spot_open, 2),
        "atmStrike": atm_strike,
        "yCeClose": round(y_ce, 2) if y_ce is not None else None,
        "yPeClose": round(y_pe, 2) if y_pe is not None else None,
        "yTotal": round(y_total, 2) if y_total is not None else None,
        "tCeOpen": round(t_ce_open, 2),
        "tPeOpen": round(t_pe_open, 2),
        "entryTotal": round(entry_total, 2),
        "pnl1m": round(pnl_1m, 2),
        "pnl3m": round(pnl_3m, 2) if pnl_3m is not None else None,
        "ceSymbol": ce_sym,
        "peSymbol": pe_sym,
        # AI snapshot (NIFTY only) — outcome fields filled at 15:45 enrichment.
        "directionHit": None,
        "actualOpenMovePct": None,
        **ai,
    }
    return payload


async def generate_and_persist(target: date | None = None) -> dict[str, Any]:
    """Build + persist reports for all tracked indices. Fail-open per index.
    Returns a small summary of what was written/skipped."""
    target = target or date.today()
    written: list[str] = []
    skipped: list[str] = []
    for index_name in INSTRUMENTS:
        try:
            payload = await build_report_for_index(index_name, target)
            if payload is None:
                skipped.append(index_name)
                logger.warning(
                    "STRADDLE_REPORT_SKIPPED | index=%s | date=%s | reason=no_data",
                    index_name, target,
                )
                continue
            await upsert_straddle_report(payload)
            written.append(index_name)
            logger.info(
                "STRADDLE_REPORT_WRITTEN | index=%s | date=%s | entry=%s | pnl1m=%s",
                index_name, target, payload.get("entryTotal"), payload.get("pnl1m"),
            )
        except Exception as exc:  # never abort the loop / the caller
            skipped.append(index_name)
            logger.warning(
                "STRADDLE_REPORT_ERROR | index=%s | date=%s | %s: %s",
                index_name, target, type(exc).__name__, exc,
            )
    return {"date": target.strftime("%Y-%m-%d"), "written": written, "skipped": skipped}


async def enrich_with_outcome(target: date | None = None) -> dict[str, Any]:
    """Post-close (15:45) enrichment: merge the AI's scored outcome
    (direction_hit, actual_open_move_pct) into the already-stored NIFTY row.
    DB-only + AI-table reads — no Fyers calls. Fail-open."""
    target = target or date.today()
    trading_date = target.strftime("%Y-%m-%d")
    try:
        report = await get_straddle_report(trading_date, "NIFTY")
        if not report:
            return {"date": trading_date, "enriched": False, "reason": "no_report"}
        pred_id = report.get("aiPredictionId")
        if not pred_id:
            return {"date": trading_date, "enriched": False, "reason": "no_prediction"}
        outcome = await get_prediction_outcome(pred_id)
        if not outcome:
            return {"date": trading_date, "enriched": False, "reason": "no_outcome"}
        report["directionHit"] = outcome.get("direction_hit")
        report["actualOpenMovePct"] = outcome.get("actual_open_move_pct")
        await upsert_straddle_report(report)
        logger.info(
            "STRADDLE_REPORT_ENRICHED | date=%s | direction_hit=%s",
            trading_date, outcome.get("direction_hit"),
        )
        return {"date": trading_date, "enriched": True}
    except Exception as exc:
        logger.warning(
            "STRADDLE_REPORT_ENRICH_ERROR | date=%s | %s: %s",
            trading_date, type(exc).__name__, exc,
        )
        return {"date": trading_date, "enriched": False, "reason": "error"}
