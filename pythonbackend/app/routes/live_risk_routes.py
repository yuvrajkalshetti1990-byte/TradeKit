"""LIVE-10B — Risk configuration UPDATE API (single persisted authority).

GET lives in live_readiness_routes (read-only). The mutation (PUT) lives HERE so the
read-only readiness route stays GET-only. Both read/write the SAME authority
(live_risk_config store) that the LIVE-9A runtime gate and readiness consume — one
authority, no duplication. Persisting values does NOT enable LIVE (capability FALSE,
kill switch engaged). Validation + audit timestamp are enforced by the store.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/live", tags=["live-risk"])


@router.put("/risk-config")
async def update_risk_config(body: dict[str, Any]) -> dict[str, Any]:
    """Validate + atomically persist the risk config (the single authority).
    Accepts ``{"values": {...}}`` or a flat ``{...}`` with the four fields. Returns
    the stored payload (with audit timestamp) + the recomputed authority view.
    400 on invalid/missing fields (fail-closed — nothing written)."""
    from app.services.live_risk_config import save_risk_config_store, get_risk_config
    vals = body.get("values") if isinstance(body.get("values"), dict) else body
    try:
        saved = save_risk_config_store(
            {
                "dailyMtmLimit": vals.get("dailyMtmLimit"),
                "dailyLossLimit": vals.get("dailyLossLimit"),
                "maxLotsPerOrder": vals.get("maxLotsPerOrder"),
                "maxOpenLiveOrders": vals.get("maxOpenLiveOrders"),
            },
            updated_by=str(body.get("updatedBy") or "UI"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "success", "data": {"saved": saved, "config": get_risk_config()}}
