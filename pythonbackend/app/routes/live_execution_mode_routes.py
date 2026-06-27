"""LIVE-12 (revision) — Execution Mode orchestrator (the single operator control).

POST /api/v1/live/execution-mode  body {mode: PAPER|LIVE, reason, updatedBy}

Switching to LIVE automatically performs every SOFTWARE-controlled enablement step
(operator authorization ON, host ARMED, persist), then runs the existing readiness
evaluation and returns the verdict. Mode becomes LIVE regardless of readiness — it is
NEVER silently reverted; blocking reasons are returned for the operator to fix.

Switching to PAPER automatically disables authorization + disarms the host and sets
the mode to PAPER.

This ONLY orchestrates the existing services (live_capability, live_execution_arm,
broker_registry) — it duplicates no state and weakens no runtime gate. Runtime
prerequisites that are NOT software-controlled (broker session, IP, market data, day
open, risk, reconciliation, kill switch) are surfaced as readiness blockers, not
auto-satisfied.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/live", tags=["live-execution-mode"])


@router.post("/execution-mode")
async def set_execution_mode(body: dict[str, Any]) -> dict[str, Any]:
    mode = str(body.get("mode", "")).strip().upper()
    if mode not in ("PAPER", "LIVE"):
        raise HTTPException(status_code=400, detail="mode must be PAPER or LIVE")
    operator = str(body.get("updatedBy") or "").strip()
    if not operator:
        raise HTTPException(status_code=400, detail="updatedBy (operator identity) required")
    reason = str(body.get("reason") or "").strip() or f"Execution mode → {mode}"

    from app.services.live_capability import set_capability
    from app.services.live_execution_arm import set_arm_state
    from app.services.broker_registry import set_strategy_execution_mode

    enable = (mode == "LIVE")
    steps: list[dict[str, Any]] = []

    def _step(name: str, fn) -> None:
        try:
            fn()
            steps.append({"step": name, "ok": True})
        except Exception as exc:  # never abort the orchestration on one step
            steps.append({"step": name, "ok": False, "error": f"{type(exc).__name__}:{exc}"})

    # Software-controlled enablement steps (auto-synchronized).
    _step("operatorAuthorization",
          lambda: set_capability(enabled=enable, reason=reason, updated_by=operator))
    _step("executionArm",
          lambda: set_arm_state(armed=enable, reason=reason, updated_by=operator))
    _step("executionMode",
          lambda: set_strategy_execution_mode(mode))

    # Diagnostic: run the EXISTING readiness evaluation (never reverts the mode).
    from app.routes.live_readiness_routes import live_readiness
    readiness = (await live_readiness()).get("data", {})

    return {"status": "success", "data": {
        "mode": mode,
        "syncSteps": steps,
        "syncOk": all(s["ok"] for s in steps),
        "readiness": readiness,
    }}
