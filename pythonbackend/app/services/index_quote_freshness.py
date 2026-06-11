"""Shared fail-closed freshness evaluation for FYERS REST index quotes."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
FYERS_REST_SOURCE = "FYERS_REST"
INDEX_QUOTE_STALE_SECONDS = 900


def _as_finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_ist(dt: datetime) -> datetime:
    return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)


def _provider_time(value: Any) -> str | None:
    provider_epoch = _as_finite_number(value)
    if provider_epoch is None or provider_epoch <= 0:
        return None
    try:
        return datetime.fromtimestamp(
            provider_epoch, tz=timezone.utc
        ).astimezone(IST).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _result(
    quote: dict[str, Any],
    *,
    ok: bool,
    error_code: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "errorCode": error_code,
        "message": message,
        "quote": quote,
    }


def evaluate_fyers_index_quote(
    response: dict[str, Any] | None,
    symbol: str,
    observed_at: datetime | None,
    session_eligible: bool,
    *,
    now: datetime | None = None,
    stale_threshold_seconds: int = INDEX_QUOTE_STALE_SECONDS,
) -> dict[str, Any]:
    """Evaluate one FYERS REST index quote without trusting provider ``tt``.

    ``observed_at`` is supplied by the caller only after ``fetch_quotes`` returns.
    For the market-summary route that response may come from FYERS' controlled
    five-second cache; Auto Strike LIVE_QUOTE bypasses that cache.
    """
    quote: dict[str, Any] = {
        "symbol": symbol,
        "ltp": None,
        "change": None,
        "changePercent": None,
        "fresh": False,
        "ageSec": None,
        "quoteTime": None,
        "quoteTimeSource": None,
        "providerTime": None,
        # FYERS REST index `tt` has been observed frozen while LTP changes.
        "providerTimeUsable": False,
        "source": FYERS_REST_SOURCE,
    }

    if not isinstance(response, dict) or response.get("s") != "ok":
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_RESPONSE_INVALID",
            message="FYERS REST quote response is missing or invalid.",
        )

    entries = response.get("d")
    if not isinstance(entries, list):
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_RESPONSE_INVALID",
            message="FYERS REST quote response has no quote list.",
        )

    entry = next(
        (
            item
            for item in entries
            if isinstance(item, dict) and item.get("n") == symbol
        ),
        None,
    )
    if entry is None:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_SYMBOL_MISSING",
            message=f"FYERS REST response did not contain {symbol}.",
        )

    values = entry.get("v")
    if not isinstance(values, dict):
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_RESPONSE_INVALID",
            message=f"FYERS REST quote for {symbol} has no value block.",
        )

    quote["providerTime"] = _provider_time(values.get("tt"))
    ltp = _as_finite_number(values.get("lp"))
    if ltp is None or ltp <= 0:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_LTP_INVALID",
            message=f"FYERS REST quote for {symbol} has no finite positive LTP.",
        )

    quote["ltp"] = ltp
    quote["change"] = _as_finite_number(values.get("ch"))
    quote["changePercent"] = _as_finite_number(values.get("chp"))

    if observed_at is None:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_OBSERVED_AT_MISSING",
            message=f"Freshness cannot be proven for {symbol}; observedAt is missing.",
        )

    if not session_eligible:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_SESSION_INELIGIBLE",
            message=f"Freshness cannot be asserted for {symbol} outside an eligible session.",
        )

    observed_ist = _as_ist(observed_at)
    now_ist = _as_ist(now or datetime.now(IST))
    age_seconds = int((now_ist - observed_ist).total_seconds())
    if age_seconds < 0:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_OBSERVATION_INVALID",
            message=f"Freshness cannot be proven for {symbol}; observedAt is in the future.",
        )

    quote["ageSec"] = age_seconds
    quote["quoteTime"] = observed_ist.isoformat()
    quote["quoteTimeSource"] = "OBSERVED_AT"

    if age_seconds > stale_threshold_seconds:
        return _result(
            quote,
            ok=False,
            error_code="QUOTE_OBSERVATION_STALE",
            message=f"Observed FYERS REST quote for {symbol} is {age_seconds}s old.",
        )

    quote["fresh"] = True
    return _result(quote, ok=True)
