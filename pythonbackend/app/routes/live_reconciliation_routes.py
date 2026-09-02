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

The read-only reconciliation (GET orderbook / tradebook / positions) never mutates a
broker order and can only record CLEAN when broker truth and DB truth agree; a real
mismatch keeps the block. The one exception is the ``recover=true`` action, which — as an
explicit operator convergence step — CANCELS our own still-working orders (via the fully
gated cancel primitive) so a resting order cannot fill late and re-open a position; it
still never places or squares off, and still cannot fabricate a CLEAN verdict.
"""

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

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
    # `blocking_reasons` is the DECODED list; `blocking_reasons_json` is the raw stored
    # string. This field used to return the raw JSON string, so clients had to
    # double-parse. Prefer the decoded list, fall back to the raw value.
    _reasons = (state or {}).get("blocking_reasons")
    if _reasons is None:
        _reasons = (state or {}).get("blocking_reasons_json")
    # C6 Phase 2 — surface position-SHAPE defects separately from per-symbol net-qty
    # defects. Same persisted verdict, finer operator diagnosis: "which trade is holding
    # the wrong shape" is not answerable from a symbol-keyed reason list alone.
    _shape = [r for r in (_reasons or []) if isinstance(r, str) and r.startswith("SHAPE_")]
    return {"status": "success", "data": {
        "entriesBlocked": blocked,
        "statusValue": (state or {}).get("status"),
        "blockingReasons": _reasons,
        "shapeMismatches": _shape,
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
async def resolve_reconciliation(recover: bool = False, index: str = "NIFTY",
                                 force: bool = False) -> dict[str, Any]:
    """Operator action — the exit hatch for a stuck reconciliation block.

    Default (recover=false): delegates to ensure_session_reconciliation_clean() — a
    read-only reconciliation that records CLEAN only if broker truth and DB truth already
    agree. It cannot fabricate a clean state.

    recover=true — "Reconcile & Recover": converge TradeKit state to FRESH broker truth
    after a MANUAL Zerodha close (operator_reconcile_and_recover). It resolves a local
    orphan (broker flat), CANCELS our own still-working orders so a resting order cannot
    fill late (RC2), syncs the runner runtime, ADOPTS every adoptable BROKER_ORDER_DB_MISSING
    manual broker order via the existing guarded per-order adoption authority (unrelated /
    ambiguous / conflicting orders self-reject and stay isolated + BLOCKED), and re-reconciles;
    only that final reconciliation against fresh broker truth may persist CLEAN. It FAILS
    CLOSED (stays BLOCKED) if the broker fetch fails, a real broker position remains (adopted),
    a cancel is refused, or the runtime sync fails. The response carries ``cancelledOrders``,
    ``adoptedOrders``, ``adoptSkipped`` and a per-order ``mismatches`` list (Stage 3A) so the
    operator sees exactly what was resolved and why anything is still blocked. The button never
    lifts the block — only broker-truth convergence does. Places / squares off NOTHING (it does
    cancel our own working orders and record manual broker orders into the DB)."""
    if recover:
        from app.services.live_lifecycle_runtime import operator_reconcile_and_recover
        result = await operator_reconcile_and_recover(index=index)
        return {"status": "success", "data": result}
    from app.services.live_lifecycle_runtime import ensure_session_reconciliation_clean
    # force=true skips ONLY the already-clean-this-session short-circuit, so a fresh
    # broker-vs-DB comparison runs while a position is open (the verdict's checked_at
    # then advances). Still READ-ONLY: it places, cancels and squares off nothing, and
    # it records CLEAN only when broker truth and DB truth genuinely agree.
    result = await ensure_session_reconciliation_clean(
        reason="OPERATOR_RESOLVE_FORCED" if force else "OPERATOR_RESOLVE", force=force)
    return {"status": "success", "data": result}


@router.post("/adopt-order")
async def adopt_broker_order(brokerOrderId: str, index: str = "NIFTY") -> dict[str, Any]:
    """Stage 3B (2026-07-17 RC3) — operator-gated adoption of ONE unknown broker order.

    For a BROKER_ORDER_DB_MISSING surfaced by Reconcile & Recover (an order the operator
    placed manually at the broker that TradeKit never recorded), record that FILLED order
    into the DB as an OPERATOR_ADOPTED_MANUAL EXIT leg, book realized P&L from the actual
    broker fills, and re-reconcile. Explicit, per-order, never automatic. FAILS CLOSED —
    including ADOPT_CONFLICT_EXISTING_EXIT when the trade already has an exit leg for that
    option (a tangled/phantom case), which defers to the manual repair. Read-only against
    the broker (records to the DB only); never places, cancels or squares off."""
    from app.services.live_lifecycle_runtime import operator_adopt_broker_order
    result = await operator_adopt_broker_order(broker_order_id=brokerOrderId, index=index)
    return {"status": "success", "data": result}


class ManualRoundTripBody(BaseModel):
    brokerSymbol: str
    brokerOrderIds: list[str]
    label: str | None = None


@router.post("/adopt-manual-trade")
async def adopt_manual_round_trip(body: ManualRoundTripBody,
                                  index: str = "NIFTY") -> dict[str, Any]:
    """Operator-confirmed adoption of ONE manual broker round-trip (2026-09-02).

    CLAUDE.md §11: Manual/QTP trading remains PAPER-only when originated in TradeKit. A
    LIVE manual trade may exist in TradeKit only as an adopted record of a real broker
    round-trip already executed by the operator outside TradeKit. TradeKit does not place
    manual broker orders through this reconciliation path.

    Confirms a ``manualProposals`` entry returned by Reconcile & Recover: records a
    manual_trades row (execution_mode=LIVE, source=OPERATOR_ADOPTED_MANUAL) with P&L
    computed from the ACTUAL broker fills, plus the live_orders/broker_fills rows that let
    reconciliation see those orders, then re-reconciles. The strategy book is never
    touched — no trades row, no strategy P&L, no strike state.

    FAILS CLOSED and never trusts the request: every order id is re-verified against fresh
    broker truth (must exist, be FILLED, be on brokerSymbol, be unknown to the DB) and the
    group must net EXACTLY FLAT. A group with net exposure is refused (NOT_FLAT) so a naked
    leg can never be recorded away. Read-only against the broker; places, cancels and
    squares off nothing."""
    from app.services.live_lifecycle_runtime import operator_adopt_manual_round_trip
    result = await operator_adopt_manual_round_trip(
        broker_symbol=body.brokerSymbol, broker_order_ids=body.brokerOrderIds,
        label=body.label, index=index)
    return {"status": "success", "data": result}
