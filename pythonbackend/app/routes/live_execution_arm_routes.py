"""LIVE-12 — server-side LIVE execution ARM state API (single persisted authority).

GET  /api/v1/live/execution-arm — read the persisted arm record.
PUT  /api/v1/live/execution-arm — arm/disarm this host (validated, atomic, audited).

Arming does NOT enable LIVE on its own: it is ONE half of live_send_allowed()
(the other is runtime technical capability), and every other gate (operator
authorization, kill switch, readiness, broker session, risk, reconciliation,
execution mode == LIVE) still applies. Fail-closed on invalid input.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/live", tags=["live-execution-arm"])


@router.get("/execution-arm")
async def get_execution_arm() -> dict[str, Any]:
    from app.services.live_execution_arm import load_arm_state
    return {"status": "success", "data": load_arm_state()}


@router.put("/execution-arm")
async def put_execution_arm(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or not isinstance(body.get("armed"), bool):
        raise HTTPException(status_code=400, detail="INVALID_ARM:armed_must_be_boolean")
    from app.services.live_execution_arm import set_arm_state
    try:
        data = set_arm_state(
            armed=body["armed"],
            reason=body.get("reason"),
            updated_by=body.get("updatedBy"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "success", "data": data}
