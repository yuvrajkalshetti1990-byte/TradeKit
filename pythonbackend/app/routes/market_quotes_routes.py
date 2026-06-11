"""
Read-only top-of-app index quotes endpoint (market summary).

  GET /api/v1/market/index-quotes[?indexes=NIFTY,BANKNIFTY,VIX]

Provides NIFTY / BankNifty / India VIX last price + change + change% for the
header/market-summary display. PURE + READ-ONLY:

  - Does NOT require the engine to be running (unlike /strategy/table-snapshot,
    which early-returns engine_down and never populates BN/VIX when stopped).
  - Does NOT start the engine, touch StrategyRunner, config, WS, P&L, MTM,
    Manual/QTP, the 09:15 OPEN anchor, or any trading gate.
  - Does NOT gate on the 09:15 NORMAL_OPEN boundary — it attempts a read-only
    FYERS quote refresh from pre-open (09:00) onward so the header can update
    during PRE_OPEN_COLLECTION / PRE_OPEN_REFERENCE. Strategy entries remain
    blocked elsewhere; this display is informational only.

Freshness is derived from the backend observation time of a successful FYERS
REST index quote. FYERS `tt` is preserved as providerTime but is not trusted as
a freshness source because it can remain frozen while index LTP changes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter

import app.models.market_session as ms
from app.services.index_quote_freshness import evaluate_fyers_index_quote

router = APIRouter(tags=["market-quotes"])

_IST = ZoneInfo("Asia/Kolkata")

# Display key → (FYERS symbol). VIX symbol preserved from the existing working
# table-snapshot path (NSE:INDIAVIX-INDEX); NIFTY/BANKNIFTY match _SPOT_SYMBOL
# in auto_strike_routes.py.
_INDEX_SYMBOLS: dict[str, str] = {
    "nifty": "NSE:NIFTY50-INDEX",
    "bankNifty": "NSE:NIFTYBANK-INDEX",
    "vix": "NSE:INDIAVIX-INDEX",
}

# Map a user-supplied `indexes=` token → internal display key.
_ALIAS: dict[str, str] = {
    "NIFTY": "nifty",
    "NIFTY50": "nifty",
    "BANKNIFTY": "bankNifty",
    "NIFTYBANK": "bankNifty",
    "VIX": "vix",
    "INDIAVIX": "vix",
}

# Session states in which a live market-summary refresh is expected.
_SUMMARY_ALLOWED_STATES = frozenset(
    {"PRE_OPEN_COLLECTION", "PRE_OPEN_REFERENCE", "NORMAL_OPEN"}
)

@router.get("/api/v1/market/index-quotes")
async def index_quotes(indexes: str | None = None) -> dict[str, Any]:
    """Read-only NIFTY / BankNifty / VIX market-summary quotes.

    `indexes` is an optional comma list (NIFTY,BANKNIFTY,VIX); default = all.
    Never starts the engine; degrades to null quotes + warnings when the broker
    token is absent or the quote fetch fails.
    """
    warnings: list[str] = []

    # ── Which display keys are requested ─────────────────────────────────────
    if indexes:
        keys: list[str] = []
        for tok in indexes.split(","):
            k = _ALIAS.get(tok.strip().upper())
            if k and k not in keys:
                keys.append(k)
            elif not k:
                warnings.append(f"UNKNOWN_INDEX:{tok.strip()}")
        if not keys:
            keys = list(_INDEX_SYMBOLS.keys())
    else:
        keys = list(_INDEX_SYMBOLS.keys())

    # ── Session block (NSE reference via NIFTY) — read-only, not a trade gate ─
    live_reference_allowed = False
    try:
        session = ms.compute_session_state("NIFTY")
        live_reference_allowed = bool(
            session["capabilities"]["autoStrikeReferenceAllowed"]
            and session["isHoliday"] is not True
            and session["holidaySourceStatus"] == "AVAILABLE"
        )
        session_block = {
            "sessionState": session["sessionState"],
            "nowIst": session["nowIst"],
            "marketSummaryAllowed": session["sessionState"] in _SUMMARY_ALLOWED_STATES,
        }
        warnings.extend(session.get("warnings", []))
    except Exception:  # never let session math break the quote read
        session_block = {
            "sessionState": "UNKNOWN",
            "nowIst": datetime.now(_IST).isoformat(),
            "marketSummaryAllowed": False,
        }
        warnings.append("SESSION_STATE_UNAVAILABLE")

    # ── Quote fetch (single batched REST call; no engine dependency) ─────────
    quotes: dict[str, Any] = {k: None for k in keys}
    symbols = [_INDEX_SYMBOLS[k] for k in keys]
    resp = None
    observed_at: datetime | None = None
    try:
        from app.models.fyers_model import fetch_quotes
        resp = fetch_quotes(symbols, use_cache=True)
        if resp is not None:
            observed_at = datetime.now(_IST)
    except Exception as exc:  # broker/client failure — honest degrade
        warnings.append(f"QUOTE_FETCH_FAILED:{exc}")

    if resp is None:
        warnings.append("BROKER_UNAVAILABLE_OR_NO_TOKEN")
    elif resp.get("s") != "ok" or not resp.get("d"):
        warnings.append("NO_QUOTE_DATA")
    else:
        for k in keys:
            sym = _INDEX_SYMBOLS[k]
            decision = evaluate_fyers_index_quote(
                resp,
                sym,
                observed_at,
                live_reference_allowed,
            )
            quote = decision["quote"]
            quotes[k] = quote if quote["ltp"] is not None else None
            if quote["ltp"] is None:
                warnings.append(f"QUOTE_UNAVAILABLE:{sym}")

    return {
        "status": "success",
        "data": {
            "session": session_block,
            "quotes": quotes,
            "warnings": warnings,
        },
    }
