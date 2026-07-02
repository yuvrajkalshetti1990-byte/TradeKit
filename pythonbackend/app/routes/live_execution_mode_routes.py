"""LIVE-13 — Execution Mode (the SINGLE operator execution control).

POST /api/v1/live/execution-mode  {mode: PAPER|LIVE, reason?, updatedBy?, index?}
GET  /api/v1/live/execution-mode  → full orchestrator state
POST /api/v1/live/emergency-stop  {engaged: bool, reason?, updatedBy?}

This route is the ONLY selected-mode entry point. It does NOT itself juggle
capability / arm / registry — it simply records the operator's SELECTED mode in the
single source of truth (``execution_orchestrator``). The orchestrator then computes
the EFFECTIVE mode, auto-prepares, auto-recovers, and drives the retained enforcement
services. Switching to LIVE begins automatic preparation immediately; switching to
PAPER stands LIVE down at once.

No capability button, no arm button, no authorization button, no confirmation phrase.
The retained Emergency Stop is the single manual safety brake (an abort, not an enable).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/v1/live", tags=["live-execution-mode"])


@router.post("/execution-mode")
async def set_execution_mode(body: dict[str, Any]) -> Any:
    mode = str(body.get("mode", "")).strip().upper()
    if mode not in ("PAPER", "LIVE"):
        raise HTTPException(status_code=400, detail="mode must be PAPER or LIVE")
    operator = str(body.get("updatedBy") or "OPERATOR").strip() or "OPERATOR"
    reason = str(body.get("reason") or "").strip() or None
    index = str(body.get("index") or "").strip() or None

    from app.services import execution_orchestrator as orch

    # Guarded entry — enforces the LIVE→PAPER routing invariant. A switch to PAPER while
    # unresolved LIVE exposure exists is REJECTED with an explicit reason (409), never
    # queued or silently accepted.
    try:
        await orch.request_selected_mode(mode, index=index, reason=reason, updated_by=operator)
    except orch.ModeSwitchRejected as exc:
        return JSONResponse(status_code=409, content={
            "status": "rejected", "code": exc.code, "message": str(exc),
            "reasons": exc.reasons, "evidence": exc.evidence, "data": orch.get_state(),
        })
    # Compute effective (readiness status) immediately so the response reflects the new
    # state without waiting for the next scheduler tick.
    try:
        await orch.evaluate(index)
    except Exception:
        pass  # evaluate is internally fail-safe; state still returned below

    return {"status": "success", "data": orch.get_state()}


@router.get("/execution-mode")
async def get_execution_mode() -> dict[str, Any]:
    from app.services import execution_orchestrator as orch
    return {"status": "success", "data": orch.get_state()}


@router.post("/emergency-stop")
async def emergency_stop(body: dict[str, Any]) -> dict[str, Any]:
    engaged = body.get("engaged")
    if not isinstance(engaged, bool):
        raise HTTPException(status_code=400, detail="engaged must be a boolean")
    operator = str(body.get("updatedBy") or "OPERATOR").strip() or "OPERATOR"
    reason = str(body.get("reason") or "").strip() or None

    from app.services import execution_orchestrator as orch
    orch.set_emergency_stop(engaged, reason=reason, updated_by=operator)
    # Clearing emergency stop → re-evaluate so LIVE can auto-restore if healthy.
    if not engaged:
        try:
            await orch.evaluate()
        except Exception:
            pass
    return {"status": "success", "data": orch.get_state()}
