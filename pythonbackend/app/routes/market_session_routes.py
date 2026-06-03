"""
Read-only Market Session State endpoint (MC1).

  GET /api/v1/market/session-state?index=NIFTY[&at=ISO8601]

Reports the market phase (CLOSED / PRE_OPEN_COLLECTION / PRE_OPEN_REFERENCE /
NORMAL_OPEN / POST_CLOSE / HOLIDAY) and session-level capability flags for
auto-strike reference, strategy entry, and the 09:15 OPEN anchor.

READ-ONLY. This endpoint is NOT a trading gate — it changes no trading
behavior. `at` is an optional ISO timestamp for dry validation only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter

import app.models.market_session as ms

router = APIRouter(tags=["market-session"])


@router.get("/api/v1/market/session-state")
async def market_session_state(index: str = "NIFTY", at: str | None = None) -> dict[str, Any]:
    at_dt: datetime | None = None
    if at:
        try:
            at_dt = datetime.fromisoformat(at)
        except ValueError:
            return {
                "status": "error",
                "errorCode": "INVALID_AT_TIMESTAMP",
                "message": f"`at` is not a valid ISO-8601 timestamp: {at}",
            }

    try:
        data = ms.compute_session_state(index, at_dt)
    except ValueError:
        return {
            "status": "error",
            "errorCode": "UNSUPPORTED_INDEX",
            "message": f"Unsupported index: {index}",
            "supported": list(ms.SUPPORTED_INDICES),
        }

    return {"status": "success", "data": data}
