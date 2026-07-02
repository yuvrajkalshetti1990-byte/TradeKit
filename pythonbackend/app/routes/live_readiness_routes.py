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
    from app.services.live_readiness import (
        evaluate_live_readiness, collect_runtime_readiness_facts,
    )
    from app.adapters.live_kill_switch import is_engaged, is_broker_mutation_allowed
    from app.adapters.zerodha_live_adapter import is_live_execution_available
    from app.services.live_execution_arm import is_execution_armed

    # LIVE-15 — the UI derives static-IP readiness from the SAME managed M2 proof the
    # submit path reads. ensure_fresh() is the single owner of proof freshness/refresh
    # (network refresh allowed here — this is NOT the submit path); the collector then
    # reads that managed proof. No independent egress/readiness implementation remains.
    from app.services import m2_proof
    await m2_proof.ensure_fresh()
    facts = collect_runtime_readiness_facts()
    verdict = await evaluate_live_readiness(
        market_data_fresh=facts["market_data_fresh"],
        day_open_ok=facts["day_open_ok"],
        static_ipv4_ok=facts["static_ipv4_ok"],
    )
    _egress = facts["evidence"].get("egressIp")
    if _egress is not None:
        verdict["evidence"]["egressIp"] = _egress  # current IP, expected, allowlist, match
    mutation_allowed, ks_reason = is_broker_mutation_allowed()

    # Top-level convenience flags for the read-only UI panel (also in evidence).
    verdict["killSwitchEngaged"] = is_engaged()
    verdict["killSwitchReason"] = ks_reason
    verdict["capabilityImplemented"] = is_live_execution_available()
    # executionArmed is the persisted server arm state (LIVE-12). liveEnvEnabled is
    # kept as a back-compat alias (now means "armed") for existing UI consumers.
    _armed = is_execution_armed()
    verdict["executionArmed"] = _armed
    verdict["liveEnvEnabled"] = _armed
    # LIVE-11B — operator capability record (read-only display for the UI panel).
    from app.services.live_capability import load_capability
    cap = load_capability()
    verdict["operatorCapabilityEnabled"] = cap["enabled"]
    verdict["operatorCapability"] = cap
    # Execution mode is owned per-runner (/strategy/status); LIVE is gate-blocked.
    verdict["executionMode"] = "PAPER"
    return {"status": "success", "data": verdict}


@router.get("/risk-config")
async def risk_config() -> dict[str, Any]:
    """LIVE-10A P2 — the SINGLE risk authority. Returns the exact values from
    live_risk_config (env) that BOTH the runtime risk gate (LIVE-9A
    evaluate_runtime_risk) enforces AND readiness reports — no second source. The UI
    must display these (not a hardcoded default). Read-only.

    `configured` mirrors readiness `riskLimitsConfigured`; `enforced` is source-
    verified (the gate is wired into the submit boundary)."""
    from app.services.live_risk_config import get_risk_config
    rc = get_risk_config()
    enforced = False
    try:
        import app.services.live_risk_enforcement  # noqa: F401
        from pathlib import Path
        _src = (Path(__file__).resolve().parents[1]
                / "services" / "live_execution_service.py").read_text()
        enforced = "evaluate_runtime_risk" in _src
    except Exception:
        enforced = False
    return {"status": "success", "data": {
        "authority": "live_risk_config",
        "configured": rc.get("riskLimitsConfigured"),
        "enforced": enforced,
        "fields": {k: rc.get(k) for k in (
            "dailyMtmLimitConfigured", "dailyLossLimitConfigured",
            "maxLotsPerOrderConfigured", "maxOpenLiveOrdersConfigured")},
        "values": rc.get("values"),
    }}


@router.get("/session-status")
async def session_status() -> dict[str, Any]:
    """LIVE-8C P2 — read-only persisted session truth for the strategyExecution
    ZERODHA account (output of the last real broker validation). No network call.
    To REFRESH it, call the existing real-validation endpoint
    POST /api/v1/broker/accounts/{account_id}/validate (broker_account_routes)."""
    from app.services.broker_registry import get_strategy_execution_session_status
    return {"status": "success", "data": get_strategy_execution_session_status()}
