"""LIVE-11B — Operator-controlled LIVE capability API (single persisted authority).

GET  /api/v1/live/capability — read the persisted operator capability record.
PUT  /api/v1/live/capability — enable/disable operator capability (validated, atomic,
                               audit-stamped). Fail-closed on invalid input.

Both read/write the SAME authority (``live_capability`` store). Persisting capability
does NOT enable LIVE: the kill switch, the LIVE_SEND_CAPABILITY_IMPLEMENTED backstop,
readiness, runtime risk, reconciliation, rate-limit, duplicate guard, and the disabled
send adapter all remain in force. This route performs NO broker call and never touches
the kill switch, execution mode, strategy, risk, or reconciliation.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/live", tags=["live-capability"])


@router.get("/capability")
async def get_capability() -> dict[str, Any]:
    """Read-only. Returns {enabled, enabledBy, enabledAt, disabledBy, disabledAt,
    reason}. Default DISABLED when the store has never been written."""
    from app.services.live_capability import load_capability
    return {"status": "success", "data": load_capability()}


@router.put("/capability")
async def put_capability(body: dict[str, Any]) -> dict[str, Any]:
    """Enable/disable operator capability. Body: {enabled: bool, reason: str,
    updatedBy: str}. 400 on invalid/missing input (fail-closed — nothing written).
    Returns the stored record with audit metadata."""
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        raise HTTPException(status_code=400, detail="INVALID_CAPABILITY:enabled_must_be_boolean")
    from app.services.live_capability import set_capability
    try:
        data = set_capability(
            enabled=body["enabled"],
            reason=body.get("reason"),
            updated_by=body.get("updatedBy"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "success", "data": data}
