"""LIVE risk-limit configuration — env-sourced, validated, fail-closed.

Source of truth: environment variables (same convention as the other LIVE gates).
NONE of these are set in production today, so every field reports "missing" and
readiness stays NO-GO. Setting them does NOT enable LIVE — they only clear the
risk readiness blockers.

  LIVE_DAILY_MTM_LIMIT       (positive number)        — daily MTM loss limit (₹)
  LIVE_DAILY_LOSS_LIMIT      (positive number)        — daily realized loss limit (₹)
  LIVE_MAX_LOTS_PER_ORDER    (integer > 0)
  LIVE_MAX_OPEN_LIVE_ORDERS  (integer >= 1)

Per-field status is tri-state: True (configured + valid), False (present but
INVALID — blocks), None (missing — blocks). No secrets here.
"""
from __future__ import annotations

import os
from typing import Any

# Recommended first-M2 conservative values (operator sets these in the server
# .env; we do NOT hardcode them as "configured"):
#   LIVE_DAILY_MTM_LIMIT=7500  LIVE_DAILY_LOSS_LIMIT=7500
#   LIVE_MAX_LOTS_PER_ORDER=1  LIVE_MAX_OPEN_LIVE_ORDERS=1


def _pos_number(var: str) -> tuple[float | None, bool | None]:
    """Return (value, status). status: True valid, False invalid, None missing."""
    raw = os.getenv(var)
    if raw is None or raw.strip() == "":
        return None, None
    try:
        v = float(raw)
    except ValueError:
        return None, False
    return (v, True) if v > 0 else (v, False)


def _pos_int(var: str, minimum: int) -> tuple[int | None, bool | None]:
    raw = os.getenv(var)
    if raw is None or raw.strip() == "":
        return None, None
    try:
        v = int(raw)
    except ValueError:
        return None, False
    return (v, True) if v >= minimum else (v, False)


def get_risk_config() -> dict[str, Any]:
    """Read + validate risk env. Returns per-field status (tri-state) + overall.
    Values are exposed (they are limits, not secrets)."""
    mtm_v, mtm_ok = _pos_number("LIVE_DAILY_MTM_LIMIT")
    loss_v, loss_ok = _pos_number("LIVE_DAILY_LOSS_LIMIT")
    lots_v, lots_ok = _pos_int("LIVE_MAX_LOTS_PER_ORDER", 1)
    open_v, open_ok = _pos_int("LIVE_MAX_OPEN_LIVE_ORDERS", 1)
    overall = all(s is True for s in (mtm_ok, loss_ok, lots_ok, open_ok))
    return {
        "dailyMtmLimitConfigured": mtm_ok,
        "dailyLossLimitConfigured": loss_ok,
        "maxLotsPerOrderConfigured": lots_ok,
        "maxOpenLiveOrdersConfigured": open_ok,
        "riskLimitsConfigured": True if overall else (
            False if any(s is False for s in (mtm_ok, loss_ok, lots_ok, open_ok)) else None),
        # exposed values (limits, not secrets)
        "values": {"dailyMtmLimit": mtm_v, "dailyLossLimit": loss_v,
                   "maxLotsPerOrder": lots_v, "maxOpenLiveOrders": open_v},
    }
