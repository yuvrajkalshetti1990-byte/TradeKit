"""Single price resolver for manual/QTP trade current/exit price (MTM-FIX-1).

Mirror of manual_trade_routes._resolve_trade_current_price, lifted into the
strategy layer so both the MTM evaluation loop (strategy_runner) and the
/mtm/summary route (mtm_routes) can price manual rows the SAME way the manual
trade routes do — without importing the routes module (circular import).

Price ownership:
    SINGLE_LEG CE → strike.ce_close
    SINGLE_LEG PE → strike.pe_close
    STRADDLE / legacy / missing instrument_type → strike.close (combined)

Fail-closed: returns None when the strike is missing, the leg is invalid, or
the relevant price is missing/<=0. NEVER falls back to the combined strike.close
for a SINGLE_LEG trade.
"""

from __future__ import annotations

from typing import Any

from app.strategy.types import StrikeLabel

_VALID_LEGS = {"CE", "PE"}


def resolve_manual_ltp(runner: Any, trade: dict[str, Any]) -> float | None:
    """Resolve the current LTP for a manual trade row.

    runner: strategy runner instance (must expose .strikes mapping).
    trade:  manual trade dict with keys label, instrument_type, leg.

    Returns the leg LTP for SINGLE_LEG, combined close for STRADDLE/legacy, or
    None (fail-closed) when the price is unavailable.
    """
    label_str = trade.get("label")
    if not label_str:
        return None

    try:
        sl = StrikeLabel(label_str)
        strike = runner.strikes.get(sl)
    except (ValueError, AttributeError):
        return None
    if strike is None:
        return None

    instrument_type = (trade.get("instrument_type") or "STRADDLE").upper()

    if instrument_type == "SINGLE_LEG":
        leg = (trade.get("leg") or "").upper()
        if leg not in _VALID_LEGS:
            return None
        leg_price = strike.ce_close if leg == "CE" else strike.pe_close
        if leg_price and leg_price > 0:
            return float(leg_price)
        return None

    # STRADDLE / legacy / None → combined close
    if strike.close and strike.close > 0:
        return float(strike.close)
    return None
