"""Strike Selection Master (Phase B) — durable, restart-safe SQLite record of the
strikes chosen for a trading date per index, with source provenance + quote
evidence.

PAPER-only. This module persists/queries selections and exposes a reusable Auto
Strike Preview core. It does NOT schedule anything, start the engine, or apply
strikes to StrategyConfig (Phase C). No broker mutation.

Source rules:
  - MANUAL save → source="MANUAL", manual_override=1. MANUAL wins for the date.
  - AUTO save  → source="AUTO_0908_LIVE_QUOTE". Fails closed on a stale/missing
    quote, and will NOT overwrite a MANUAL row unless allow_overwrite_manual.

Status (get_status): AUTO_0908_LIVE_QUOTE | MANUAL | STALE | NOT_SELECTED.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from db.database import get_db_connection

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

SOURCE_AUTO = "AUTO_0908_LIVE_QUOTE"
SOURCE_MANUAL = "MANUAL"
STATUS_STALE = "STALE"
STATUS_NOT_SELECTED = "NOT_SELECTED"


def ist_today_str() -> str:
    return datetime.now(_IST).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(_IST).isoformat()


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    try:
        d["strikes"] = json.loads(d.pop("strikes_json"))
    except Exception:
        d["strikes"] = []
        d.pop("strikes_json", None)
    d["manual_override"] = bool(d.get("manual_override"))
    d["applied_to_strategy_config"] = bool(d.get("applied_to_strategy_config"))
    return d


async def get_current(index: str, trading_date: str) -> dict[str, Any] | None:
    """Return the master row for (trading_date, index) or None."""
    idx = (index or "").strip().upper()
    async with get_db_connection() as conn:
        cur = await conn.execute(
            "SELECT * FROM strike_selection_master WHERE trading_date=? AND index_name=?",
            (trading_date, idx),
        )
        row = await cur.fetchone()
    return _row_to_dict(row) if row else None


async def get_status(index: str, trading_date: str | None = None) -> dict[str, Any]:
    """Display status for the requested (default today) date.

    - row for today + MANUAL  → MANUAL
    - row for today + AUTO     → AUTO_0908_LIVE_QUOTE
    - no row today, a prior-date row exists → STALE (yesterday's selection lingering)
    - nothing at all           → NOT_SELECTED
    """
    idx = (index or "").strip().upper()
    today = trading_date or ist_today_str()
    current = await get_current(idx, today)
    if current is not None:
        return {
            "source": current["source"],
            "tradingDate": today,
            "index": idx,
            "expiry": current.get("expiry"),
            "quoteValue": current.get("quote_value"),
            "quoteProvider": current.get("quote_provider"),
            "quoteTimestamp": current.get("quote_timestamp"),
            "freshnessAgeS": current.get("freshness_age_s"),
            "manualOverride": current["manual_override"],
            "appliedToStrategyConfig": current["applied_to_strategy_config"],
        }
    # No row today — is there a stale prior selection?
    async with get_db_connection() as conn:
        cur = await conn.execute(
            "SELECT trading_date FROM strike_selection_master WHERE index_name=? "
            "ORDER BY trading_date DESC LIMIT 1",
            (idx,),
        )
        prev = await cur.fetchone()
    if prev and prev["trading_date"] < today:
        return {"source": STATUS_STALE, "tradingDate": today, "index": idx,
                "lastSelectedDate": prev["trading_date"]}
    return {"source": STATUS_NOT_SELECTED, "tradingDate": today, "index": idx}


async def _upsert(
    *, index: str, trading_date: str, source: str, strikes: Any, expiry: str | None,
    quote_value: float | None, quote_provider: str | None, quote_timestamp: str | None,
    freshness_age_s: float | None, manual_override: bool,
) -> None:
    now = _now_iso()
    idx = (index or "").strip().upper()
    async with get_db_connection() as conn:
        await conn.execute(
            """
            INSERT INTO strike_selection_master
                (trading_date, index_name, source, strikes_json, expiry,
                 quote_value, quote_provider, quote_timestamp, freshness_age_s,
                 manual_override, applied_to_strategy_config, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)
            ON CONFLICT(trading_date, index_name) DO UPDATE SET
                source=excluded.source,
                strikes_json=excluded.strikes_json,
                expiry=excluded.expiry,
                quote_value=excluded.quote_value,
                quote_provider=excluded.quote_provider,
                quote_timestamp=excluded.quote_timestamp,
                freshness_age_s=excluded.freshness_age_s,
                manual_override=excluded.manual_override,
                updated_at=excluded.updated_at
            """,
            (trading_date, idx, source, json.dumps(strikes), expiry,
             quote_value, quote_provider, quote_timestamp, freshness_age_s,
             1 if manual_override else 0, now, now),
        )
        await conn.commit()


async def save_manual_selection(
    index: str, trading_date: str, strikes: Any, expiry: str | None = None,
    *, quote_value: float | None = None,
) -> dict[str, Any]:
    """Persist a MANUAL selection. MANUAL always wins for the trading date."""
    await _upsert(
        index=index, trading_date=trading_date, source=SOURCE_MANUAL, strikes=strikes,
        expiry=expiry, quote_value=quote_value, quote_provider="MANUAL",
        quote_timestamp=_now_iso(), freshness_age_s=None, manual_override=True,
    )
    logger.info(f"STRIKE_MASTER_MANUAL_SAVED | index={index} | date={trading_date}")
    return {"saved": True, "source": SOURCE_MANUAL}


async def save_auto_selection(
    index: str, trading_date: str, selection: dict[str, Any] | None,
    *, allow_overwrite_manual: bool = False,
) -> dict[str, Any]:
    """Persist an AUTO_0908_LIVE_QUOTE selection. Fails closed on stale/missing
    quote; never overwrites a MANUAL row unless allow_overwrite_manual."""
    if not selection or not selection.get("fresh") or not selection.get("quote_value"):
        logger.warning(
            f"AUTO_STRIKE_SELECTION_FAILED_STALE_QUOTE | index={index} | date={trading_date} "
            f"| fresh={selection.get('fresh') if selection else None}"
        )
        return {"saved": False, "reason": "STALE_QUOTE"}

    existing = await get_current(index, trading_date)
    if existing and existing["manual_override"] and not allow_overwrite_manual:
        logger.info(
            f"AUTO_STRIKE_SELECTION_SKIPPED_MANUAL_OVERRIDE | index={index} | date={trading_date}"
        )
        return {"saved": False, "reason": "MANUAL_OVERRIDE"}

    await _upsert(
        index=index, trading_date=trading_date, source=SOURCE_AUTO,
        strikes=selection.get("strikes", []), expiry=selection.get("expiry"),
        quote_value=selection.get("quote_value"),
        quote_provider=selection.get("quote_provider"),
        quote_timestamp=selection.get("quote_timestamp"),
        freshness_age_s=selection.get("freshness_age_s"), manual_override=False,
    )
    logger.info(f"AUTO_STRIKE_SELECTION_SAVED | index={index} | date={trading_date}")
    return {"saved": True, "source": SOURCE_AUTO}


async def mark_applied(index: str, trading_date: str) -> None:
    """Flag that the stored selection has been applied to StrategyConfig.
    The actual apply happens in Phase C; this only records the flag."""
    idx = (index or "").strip().upper()
    async with get_db_connection() as conn:
        await conn.execute(
            "UPDATE strike_selection_master SET applied_to_strategy_config=1, updated_at=? "
            "WHERE trading_date=? AND index_name=?",
            (_now_iso(), trading_date, idx),
        )
        await conn.commit()


def extract_selection_from_preview(preview: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    """Map an auto-strikes preview response → a master-ready selection dict.
    Returns (selection, None) on success, or (None, reason) when the preview
    failed validation or carries no usable LIVE quote. Pure; no I/O."""
    if not preview or preview.get("status") != "success":
        return None, "PREVIEW_FAILED"
    data = preview.get("data", {})
    if data.get("validation", {}).get("status") != "PASS":
        return None, "VALIDATION_FAIL"
    ref = data.get("reference", {})
    fresh = bool(ref.get("referenceFresh"))
    return {
        "strikes": data.get("resolvedStrikes", []),
        "expiry": data.get("expiry"),
        "quote_value": ref.get("price"),
        "quote_provider": ref.get("source"),
        "quote_timestamp": ref.get("quoteTime"),
        "freshness_age_s": ref.get("ageSeconds"),
        "fresh": fresh,
    }, None


async def run_auto_strike_preview(index: str = "NIFTY") -> dict[str, Any]:
    """Reusable Auto Strike Preview core (LIVE_QUOTE @ 09:08). Read-only — wraps
    the existing preview endpoint logic. NOT scheduled here (Phase C calls this).
    Reuses the existing freshness + session/holiday hard-blocks unchanged."""
    from app.routes.auto_strike_routes import auto_strikes_preview
    return await auto_strikes_preview(
        index=index, expiryMode="CURRENT_WEEKLY", referenceMode="LIVE_QUOTE",
        referenceTime="09:08",
    )
