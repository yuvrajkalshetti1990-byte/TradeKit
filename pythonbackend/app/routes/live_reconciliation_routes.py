"""
LIVE reconciliation status + the operator resolve action (2026-07-14 P0).

Lives in its own module because ``live_readiness_routes`` is a strictly READ-ONLY
surface (enforced by test_live_readiness_route.test_readiness_route_is_read_only_source
— no @router.post there, ever). Resolving a reconciliation block persists a verdict,
so it belongs here.

Why this exists: the LIVE submit gate refuses every strategy entry unless a CLEAN
reconciliation verdict was recorded in the CURRENT IST session. Nothing ever recorded
one, and the state pinned itself into RECONCILIATION_REQUIRED with PERMANENT markers
(ORPHAN / MISMATCH) that the transient auto-unblock probe will never clear. There was
no route, CLI or UI action to resolve it — so LIVE entries were blocked indefinitely
behind a "manual intervention needed" banner with no way to perform that intervention.

NEITHER endpoint places, cancels, modifies or squares off a broker order. The resolve
action runs a READ-ONLY reconciliation (GET orderbook / tradebook / positions) and can
only record CLEAN when broker truth and DB truth agree; a real mismatch keeps the block.
"""

from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/live/reconciliation", tags=["live-reconciliation"])


@router.get("")
async def reconciliation_status() -> dict[str, Any]:
    """Read-only view of the submit-gate reconciliation state.

    ``entriesBlocked`` is the fact that matters: while true, EVERY LIVE strategy entry
    is rejected with SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING."""
    from app.adapters.live_reconciliation import (
        RECON_CLEAN, _recon_is_same_ist_session, get_reconciliation_state,
        is_live_entry_blocked_by_reconciliation,
    )

    state = await get_reconciliation_state("ZERODHA", None)
    blocked = await is_live_entry_blocked_by_reconciliation("ZERODHA", None)
    return {"status": "success", "data": {
        "entriesBlocked": blocked,
        "statusValue": (state or {}).get("status"),
        "blockingReasons": (state or {}).get("blocking_reasons_json"),
        "checkedAt": (state or {}).get("checked_at"),
        "freshCleanThisSession": bool(
            state is not None and state.get("status") == RECON_CLEAN
            and _recon_is_same_ist_session(state.get("checked_at"))),
        "state": state,
        "hint": ("POST /api/v1/live/reconciliation/resolve runs a read-only broker "
                 "reconciliation and records CLEAN only if broker truth and DB truth "
                 "agree. It never places, cancels or squares off an order."),
    }}


@router.post("/resolve")
async def resolve_reconciliation(recover: bool = False, index: str = "NIFTY") -> dict[str, Any]:
    """Operator action — the exit hatch for a stuck reconciliation block.

    Default (recover=false): delegates to ensure_session_reconciliation_clean() — a
    read-only reconciliation that records CLEAN only if broker truth and DB truth already
    agree. It cannot fabricate a clean state.

    recover=true — "Reconcile & Clear": converge TradeKit state to FRESH broker truth
    after a MANUAL Zerodha close (operator_reconcile_and_recover). It resolves a local
    orphan (broker flat), syncs the runner runtime, and re-reconciles; only that final
    reconciliation against fresh broker truth may persist CLEAN. It FAILS CLOSED (stays
    BLOCKED) if the broker fetch fails, a real broker position remains (adopted), or the
    runtime sync fails. The button never lifts the block — only broker-truth convergence
    does. Places / cancels / squares off NOTHING."""
    if recover:
        from app.services.live_lifecycle_runtime import operator_reconcile_and_recover
        result = await operator_reconcile_and_recover(index=index)
        return {"status": "success", "data": result}
    from app.services.live_lifecycle_runtime import ensure_session_reconciliation_clean
    result = await ensure_session_reconciliation_clean(reason="OPERATOR_RESOLVE")
    return {"status": "success", "data": result}
