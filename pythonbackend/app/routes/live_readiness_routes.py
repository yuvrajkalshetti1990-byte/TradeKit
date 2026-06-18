"""Read-only LIVE readiness endpoint for the UI.

GET /api/v1/live/readiness — calls evaluate_live_readiness() (default NO-GO) and
returns the structured verdict plus top-level convenience flags for the UI panel.

HARD GUARANTEES:
  - READ-ONLY. No state mutation. No broker call (the readiness gate only reads
    DB + in-process code state). No order submit/cancel/modify.
  - There is NO POST/PUT/DELETE here and NO LIVE-activation route — this module
    cannot enable LIVE. The capability backstop + kill switch keep it NO-GO.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/live", tags=["live-readiness"])


@router.get("/readiness")
async def live_readiness() -> dict[str, Any]:
    """Structured LIVE readiness for display. Default NO-GO. Read-only."""
    from app.services.live_readiness import evaluate_live_readiness
    from app.adapters.live_kill_switch import is_engaged, is_broker_mutation_allowed
    from app.adapters.zerodha_live_adapter import (
        LIVE_SEND_CAPABILITY_IMPLEMENTED, _zerodha_live_execution_enabled,
    )

    verdict = await evaluate_live_readiness()
    mutation_allowed, ks_reason = is_broker_mutation_allowed()

    # Top-level convenience flags for the read-only UI panel (also in evidence).
    verdict["killSwitchEngaged"] = is_engaged()
    verdict["killSwitchReason"] = ks_reason
    verdict["capabilityImplemented"] = LIVE_SEND_CAPABILITY_IMPLEMENTED
    verdict["liveEnvEnabled"] = _zerodha_live_execution_enabled()
    # Execution mode is owned per-runner (/strategy/status); LIVE is gate-blocked.
    verdict["executionMode"] = "PAPER"
    return {"status": "success", "data": verdict}
