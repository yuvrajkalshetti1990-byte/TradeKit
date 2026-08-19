"""C6 supervised single-leg LIVE validation — authorization API. BRANCH-ONLY.

Branch: ``c6-single-leg-live-validation``. Not present on ``main``.

    GET  /api/v1/live/c6-single-leg-validation            — read the state (read-only)
    POST /api/v1/live/c6-single-leg-validation/authorize  — grant (exact phrase required)
    POST /api/v1/live/c6-single-leg-validation/revoke     — return to BLOCKED

Authorizing does NOT send an order and does NOT relax any other gate. It only
narrows the ``SINGLE_LEG_LIVE_BLOCKED`` entry guard to the supervised window
(CE_ONLY|PE_ONLY, 1 lot, 1 strike, 1 open position). Readiness, kill switch,
capability, broker session, risk, reconciliation and execution arm all still apply
unchanged. State lives in process memory only — a restart returns it to BLOCKED.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/live", tags=["c6-single-leg-validation"])


@router.get("/c6-single-leg-validation")
async def get_c6_validation() -> dict[str, Any]:
    from app.services.c6_validation_gate import authorization_state
    return {"status": "success", "data": authorization_state()}


@router.post("/c6-single-leg-validation/authorize")
async def post_c6_authorize(body: dict[str, Any]) -> dict[str, Any]:
    from app.services.c6_validation_gate import authorize
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="INVALID_AUTHORIZATION:body")
    try:
        data = authorize(phrase=body.get("phrase"), operator=body.get("operator"),
                         reason=body.get("reason"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "success", "data": data}


@router.post("/c6-single-leg-validation/revoke")
async def post_c6_revoke(body: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.services.c6_validation_gate import revoke
    return {"status": "success",
            "data": revoke(operator=(body or {}).get("operator"))}
