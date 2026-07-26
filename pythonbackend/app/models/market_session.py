"""
Read-only Market Session State model (MC1).

Computes a richer market-phase model than the existing binary marketOpen flag,
for auto-strike / reference-window observability. PURE + READ-ONLY:

  - Does NOT change market_model.py, is_market_open_at(), is_trading_session(),
    StrategyRunner._is_market_hours(), entry_engine.is_in_session(), or any
    trading/Ignore-Logic/OPEN-anchor gate.
  - Does NOT become a trading gate. The `capabilities` here are SESSION-LEVEL
    eligibility only — real trading still needs marketDataArmed, warmup, MTM/risk
    and tick gates downstream.

Reuses the existing NSE holiday helper read-only. BSE (SENSEX) has no holiday
calendar yet, so its weekday holiday status is reported as UNKNOWN (null) with a
warning — never faked from NSE.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import app.models.exchange_holidays as eh

IST = ZoneInfo("Asia/Kolkata")

# Index → exchange mapping is centralized in exchange_holidays (MC2).
SUPPORTED_INDICES: tuple[str, ...] = eh.SUPPORTED_INDICES

# Session window boundaries (IST time-of-day).
_PRE_OPEN_START = time(9, 0, 0)
_REFERENCE_START = time(9, 8, 0)
_NORMAL_OPEN_START = time(9, 15, 0)
_NORMAL_CLOSE = time(15, 30, 0)

WINDOWS = {
    "preOpenCollection": "09:00-09:08",
    "preOpenReference": "09:08-09:15",
    "normalOpen": "09:15-15:30",
}


def exchange_for_index(index: str) -> str | None:
    return eh.get_exchange_for_index(index)


def _time_state(t: time) -> str:
    if t < _PRE_OPEN_START:
        return "CLOSED"
    if t < _REFERENCE_START:
        return "PRE_OPEN_COLLECTION"
    if t < _NORMAL_OPEN_START:
        return "PRE_OPEN_REFERENCE"
    if t <= _NORMAL_CLOSE:
        return "NORMAL_OPEN"
    return "POST_CLOSE"


# capabilities + reasons per state (session-level only).
_CAPS: dict[str, dict[str, Any]] = {
    "HOLIDAY": {
        "caps": (False, False, False),
        "reasons": ("EXCHANGE_HOLIDAY", "EXCHANGE_HOLIDAY", "EXCHANGE_HOLIDAY"),
    },
    "CLOSED": {
        "caps": (False, False, False),
        "reasons": ("MARKET_CLOSED", "MARKET_CLOSED", "MARKET_CLOSED"),
    },
    "PRE_OPEN_COLLECTION": {
        "caps": (False, False, False),
        "reasons": ("WAITING_FOR_REFERENCE_WINDOW", "WAITING_FOR_NORMAL_OPEN", "WAITING_FOR_0915"),
    },
    "PRE_OPEN_REFERENCE": {
        "caps": (True, False, False),
        "reasons": ("PRE_OPEN_REFERENCE_WINDOW", "WAITING_FOR_NORMAL_OPEN", "WAITING_FOR_0915"),
    },
    "NORMAL_OPEN": {
        "caps": (True, True, True),
        "reasons": ("NORMAL_OPEN", "SESSION_OPEN", "NORMAL_OPEN_TICK_PATH"),
    },
    "POST_CLOSE": {
        "caps": (False, False, False),
        "reasons": ("MARKET_POST_CLOSE", "MARKET_POST_CLOSE", "MARKET_POST_CLOSE"),
    },
}


def compute_session_state(index: str, at_dt: datetime | None = None) -> dict[str, Any]:
    """Compute the read-only session state for an index at a given (or current) time.

    `at_dt` may be tz-aware or naive (naive treated as IST). Returns the full
    response `data` dict. Raises ValueError for an unsupported index.
    """
    idx = (index or "").strip().upper()
    exchange = exchange_for_index(idx)
    if exchange is None:
        raise ValueError(f"UNSUPPORTED_INDEX:{index}")

    now = at_dt or datetime.now(IST)
    at_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)

    warnings: list[str] = []
    holiday = eh.is_exchange_holiday(exchange, at_ist)  # MC2 abstraction
    warnings.extend(holiday.warnings)

    is_weekend = at_ist.weekday() >= 5  # 5=Sat, 6=Sun
    is_exchange_holiday = holiday.isHoliday is True

    # Determine state. Weekend / known exchange holiday → HOLIDAY (overrides time).
    if is_weekend or is_exchange_holiday:
        state = "HOLIDAY"
    else:
        state = _time_state(at_ist.time())

    spec = _CAPS[state]
    auto_cap, entry_cap, anchor_cap = spec["caps"]
    auto_reason, entry_reason, anchor_reason = spec["reasons"]

    # Reason refinement for HOLIDAY (weekend vs declared holiday vs unknown-BSE).
    if state == "HOLIDAY":
        if is_weekend:
            auto_reason = entry_reason = anchor_reason = "WEEKEND"
        else:
            auto_reason = entry_reason = anchor_reason = "EXCHANGE_HOLIDAY"

    return {
        "index": idx,
        "exchange": exchange,
        "timezone": "Asia/Kolkata",
        "nowIst": at_ist.isoformat(),
        "isWeekend": is_weekend,
        "weekday": at_ist.strftime("%A"),
        "sessionState": state,
        "isHoliday": holiday.isHoliday,
        "holidayName": holiday.holidayName,
        "holidaySource": holiday.source,
        "holidaySourceStatus": holiday.sourceStatus,
        "windows": WINDOWS,
        "capabilities": {
            "autoStrikeReferenceAllowed": auto_cap,
            "strategyEntryAllowed": entry_cap,
            "openAnchorAllowed": anchor_cap,
        },
        "reasons": {
            "autoStrikeReference": auto_reason,
            "strategyEntry": entry_reason,
            "openAnchor": anchor_reason,
        },
        # Honesty note: capabilities are session-level eligibility only — NOT a
        # trading gate. Downstream still requires marketDataArmed/warmup/risk/tick.
        "note": "session-level capabilities only; not a trading gate (MC1 is read-only)",
        "warnings": warnings,
    }


def is_market_day(index: str, now: datetime) -> bool:
    """True on non-holiday weekdays. Uses the session model (weekend + declared
    holiday → HOLIDAY). Fail-open to weekday-only if the model errors.

    Moved verbatim from app.services.auto_schedule._is_market_day (Phase 3) so
    the calendar rule lives in the models layer; auto_schedule keeps a
    delegating alias for compatibility.
    """
    try:
        state = compute_session_state(index, now).get("sessionState")
        if state == "HOLIDAY":
            return False
        return True
    except Exception:
        return now.weekday() < 5  # at minimum, skip weekends
