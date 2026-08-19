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
    # Execution mode = the operator's Selected Mode (execution_orchestrator routing
    # authority), not a hardcode. LIVE readiness is still gated by the blockers already
    # in `verdict`; this field reports what mode is SELECTED, so a LIVE-selected session
    # no longer displays PAPER here. Read-only; fail-safe to PAPER on any read fault.
    try:
        from app.services.execution_orchestrator import get_selected_mode
        verdict["executionMode"] = "LIVE" if str(get_selected_mode()).upper() == "LIVE" else "PAPER"
    except Exception:
        verdict["executionMode"] = "PAPER"
    # BRANCH-ONLY (c6-single-leg-live-validation) — §6 visibility. BLOCKED unless an
    # operator holds a live supervised-validation authorization in this process.
    from app.services.c6_validation_gate import status as _c6_status, authorization_state
    verdict["c6SingleLegLive"] = _c6_status()
    verdict["c6SingleLegValidation"] = authorization_state()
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


@router.get("/diagnostics")
async def live_diagnostics() -> dict[str, Any]:
    """SCOPE 3+5 — Runtime diagnostics for operator verification before market open.

    Returns:
      - startup: git SHA, config hash, strategy hash, broker account, selected mode,
                 runtime version (Python, FastAPI). For config parity verification.
      - blockers: per-blocker explanation with failing layer, evidence, owner file,
                  remediation. No generic warnings — every blocker is fully explained.
      - ready: True only if evaluate_live_readiness() returns strategyRunnerLiveAllowed.

    Read-only. No state mutation. No broker calls. Safe to poll.
    """
    from app.services.runtime_diagnostics import get_startup_snapshot, explain_blockers
    from app.services.live_readiness import evaluate_live_readiness, collect_runtime_readiness_facts
    from app.services import m2_proof

    # Refresh M2 proof so staticIpv4Ok is current (same as /readiness does).
    await m2_proof.ensure_fresh()
    facts = collect_runtime_readiness_facts()

    verdict = await evaluate_live_readiness(
        market_data_fresh=facts["market_data_fresh"],
        day_open_ok=facts["day_open_ok"],
        static_ipv4_ok=facts["static_ipv4_ok"],
    )

    blockers = verdict.get("blockers", [])
    warnings = list(verdict.get("warnings", []))
    ready = bool(verdict.get("strategyRunnerLiveAllowed"))

    # Per-blocker explanations with layer/evidence/owner/remediation.
    explained = explain_blockers(blockers)

    # Authority gap check — operator capability is NOT a hard readiness blocker
    # (by design: it is an authorization concern surfaced as evidence only). But it
    # IS a hard gate at submit_live_order() gate 2a. If ready=true but capability is
    # disabled, every order is blocked at gate 2a despite the readiness verdict.
    # Surface this explicitly so the operator has full visibility.
    evidence = verdict.get("evidence", {})
    capability_ok = bool(evidence.get("operatorCapabilityEnabled"))
    if ready and not capability_ok:
        warnings.append(
            "AUTHORITY_GAP: ready=true but operatorCapabilityEnabled=false — "
            "orders will be blocked at submit boundary gate 2a (is_capability_enabled). "
            "The orchestrator re-enables capability on its next tick when technical_ready holds. "
            "Owner: app/services/live_capability.py + app/services/live_execution_service.py:89"
        )

    # Preparation steps from live_preparation.assess() — per-step ok/recoverable/message.
    prep_steps: list[dict[str, Any]] = []
    try:
        from app.services.live_preparation import assess
        from app.services import automation_settings as au
        idx = str((au.load_settings() if hasattr(au, "load_settings") else {}).get("defaultIndex", "NIFTY"))
        report = await assess(idx)
        prep_steps = report.get("steps", [])
    except Exception:
        pass

    return {
        "status": "success",
        "data": {
            "ready": ready,
            "authorityAligned": ready and capability_ok,
            "startup": get_startup_snapshot(),
            "blockers": explained,
            "warnings": warnings,
            "preparationSteps": prep_steps,
            "evidence": evidence,
        },
    }
