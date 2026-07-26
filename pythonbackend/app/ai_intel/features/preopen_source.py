"""Pre-open indicative-open source (PR-9 / M2) — design §4.2.

Explicit non-goal (design §4.2): predicting the opening price. This module
only CONSUMES an already-published indicative value.

Fallback chain (design §4.2, §10-R3 — NSE fragility is an accepted risk):
  1. NSE pre-open indicative value (cookie-authenticated, reusing
     `market_model.get_nse_cookies`/`nse_fetch`).
  2. Fyers pre-market quote (`fyers_model.fetch_quotes`) — a more reliable
     source already proven elsewhere in this codebase.
  3. Neither available -> the caller (phases.py) re-arms Phase 1 to run at
     09:15:30 in `late_open_mode`, using the first real session tick instead
     (a different acquisition path phases.py owns; this module only reports
     "unavailable").

HONESTY NOTE (per CLAUDE.md — no undocumented network behavior): no existing
code in this repository calls an NSE pre-open/indicative-value endpoint —
`fetch_nifty_chain` (option chain) and `fetch_market_index_data` (live
equity indices) are the only prior NSE reuse, and neither is documented as
covering this specific value. The URL below is implemented from general
public knowledge of NSE's API surface, NOT verified against this codebase's
own history, and design itself acknowledges this ("new endpoint wrapper
needed", §2.2 reuse table). This is exactly why the fallback chain exists:
if this endpoint is wrong or NSE changes shape, step 2 (Fyers, proven
reliable elsewhere in this codebase) and step 3 (late_open_mode, which
cannot fail — it waits for a real tick) both still work. Nothing here ever
fabricates a price; every step either returns a real value or None.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

NSE_PREOPEN_URL = "https://www.nseindia.com/api/market-data-pre-open?key=NIFTY"
NSE_PREOPEN_REFERER = "https://www.nseindia.com/market-data/pre-open-market-cm-and-emerge-market"

_FYERS_INDEX_SYMBOLS = {"NIFTY": "NSE:NIFTY50-INDEX"}


async def fetch_nse_indicative_open(index_name: str) -> dict[str, Any] | None:
    """Best-effort NSE pre-open indicative value. Returns
    {"price": float, "source": "NSE_PREOPEN"} or None on any failure/absence
    — never raises."""
    if index_name != "NIFTY":
        logger.info("AI_PREOPEN_NSE_UNSUPPORTED_INDEX | index=%s", index_name)
        return None

    from app.models.market_model import nse_fetch
    try:
        response = await nse_fetch(NSE_PREOPEN_URL, NSE_PREOPEN_REFERER)
        data = response.json()
    except Exception as exc:
        logger.warning("AI_PREOPEN_NSE_FETCH_FAILED | error=%s", exc)
        return None

    price = _extract_nse_index_price(data, index_name)
    if price is None:
        logger.warning("AI_PREOPEN_NSE_NO_INDEX_ROW | index=%s", index_name)
        return None
    return {"price": price, "source": "NSE_PREOPEN"}


def _extract_nse_index_price(data: Any, index_name: str) -> float | None:
    """Defensive extraction — the pre-open payload's exact shape for an
    index-level (as opposed to per-stock) row is the specific piece this
    module is least certain about (see module docstring). Tries a few
    plausible shapes; returns None rather than guessing if none match."""
    if not isinstance(data, dict):
        return None
    rows = data.get("data")
    if not isinstance(rows, list):
        return None
    target_symbols = {"NIFTY 50", "NIFTY"} if index_name == "NIFTY" else set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else row
        symbol = meta.get("symbol")
        if symbol in target_symbols:
            price = meta.get("lastPrice") or meta.get("iep")  # iep = indicative equilibrium price
            if isinstance(price, (int, float)) and price > 0:
                return float(price)
    return None


async def fetch_fyers_premarket_quote(index_name: str) -> dict[str, Any] | None:
    """Fallback #2: Fyers quote for the index symbol. Fyers typically serves
    the previous close or a live pre-market tick via the same quotes
    endpoint used everywhere else in this codebase (`fetch_quotes`, already
    proven reliable) — reused here rather than a new call pattern."""
    symbol = _FYERS_INDEX_SYMBOLS.get(index_name)
    if symbol is None:
        logger.info("AI_PREOPEN_FYERS_UNSUPPORTED_INDEX | index=%s", index_name)
        return None

    import asyncio
    from app.models.fyers_model import fetch_quotes
    try:
        response = await asyncio.to_thread(fetch_quotes, [symbol], False)
    except Exception as exc:
        logger.warning("AI_PREOPEN_FYERS_FETCH_FAILED | error=%s", exc)
        return None

    if not response or response.get("s") != "ok":
        return None
    rows = response.get("d")
    if not isinstance(rows, list) or not rows:
        return None
    quote = rows[0].get("v") if isinstance(rows[0], dict) else None
    if not isinstance(quote, dict):
        return None
    price = quote.get("lp")
    if not isinstance(price, (int, float)) or price <= 0:
        return None
    return {"price": float(price), "source": "FYERS_PREMARKET"}


async def fetch_indicative_open(index_name: str) -> dict[str, Any] | None:
    """The full fallback chain: NSE -> Fyers -> None (caller re-arms to
    late_open_mode). Never raises."""
    result = await fetch_nse_indicative_open(index_name)
    if result is not None:
        return result
    result = await fetch_fyers_premarket_quote(index_name)
    if result is not None:
        return result
    logger.warning("AI_PREOPEN_ALL_SOURCES_FAILED | index=%s", index_name)
    return None
