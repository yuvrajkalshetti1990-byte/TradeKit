"""The single guarded Zerodha live-execution boundary.

EVERY future real Zerodha broker mutation (place / cancel / modify) goes through
this service. It runs the full gate chain IN ORDER and reaches the real send
adapter ONLY when every gate passes:

  1. kill switch                 (assert_broker_mutation_allowed — default-block)
  2. capability gate             (2a operator switch — LIVE-11B, default OFF; AND
                                  2b live_send_allowed — False today, hard backstop)
  3. rate-limit guard            (per-broker token bucket, fail-closed)
  4. DB submit / in-flight gate  (is_new_live_submit_blocked)
  5. duplicate guard             (place only — correlation/instrument idempotency)
  6. order-shape validation
  7. idempotency / correlation validation
  8. broker send                 (ZerodhaSendCapableAdapter — itself hard-disabled)

DEFAULT-SAFE: gate 1 blocks (kill switch engaged by default) and gate 2 blocks
(operator authorization OFF + live_send_allowed False — runtime capability AND a
persisted server ARM state, both default-off). LIVE-12 replaced the former
compile-time LIVE_SEND_CAPABILITY_IMPLEMENTED backstop with runtime evaluation
(is_live_execution_available) + a persisted, operator-controlled arm state
(is_execution_armed). A real order is reachable ONLY when every gate passes.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_VALID_SIDES = frozenset({"BUY", "SELL"})


def _blocked(action: str, reason: str) -> dict[str, Any]:
    logger.warning("LIVE_EXEC_BLOCKED | action=%s | reason=%s", action, reason)
    return {"sent": False, "reason": reason, "result": None}


def _validate_order_shape(order: dict[str, Any]) -> str | None:
    """Return an error string if the order shape is invalid, else None."""
    if not isinstance(order, dict):
        return "ORDER_NOT_DICT"
    for f in ("broker_symbol", "side", "qty", "product", "order_type"):
        if not order.get(f):
            return f"MISSING_{f.upper()}"
    if order["side"] not in _VALID_SIDES:
        return "BAD_SIDE"
    try:
        if int(order["qty"]) <= 0:
            return "BAD_QTY"
    except (TypeError, ValueError):
        return "BAD_QTY"
    if str(order["order_type"]).upper() == "LIMIT":
        try:
            if float(order.get("limit_price") or 0) <= 0:
                return "BAD_LIMIT_PRICE"
        except (TypeError, ValueError):
            return "BAD_LIMIT_PRICE"
    return None


async def submit_live_order(
    *,
    order: dict[str, Any],
    correlation_id: str | None,
    broker: str = "ZERODHA",
    execution_account_id: str | None = None,
    send_adapter: Any = None,
    risk_state_provider: Any = None,
) -> dict[str, Any]:
    """Guarded place. Returns {"sent": bool, "reason": str, "result": Any|None}.
    The send adapter is reached ONLY if all gates pass.
    ``risk_state_provider`` (LIVE-9A) is an injectable runtime-risk state source for
    tests; production uses the default (real DB + runner MTM authority)."""
    from app.adapters.live_kill_switch import assert_broker_mutation_allowed, KillSwitchBlocked

    action = "PLACE_ORDER"
    # 1) kill switch
    try:
        assert_broker_mutation_allowed(action)
    except KillSwitchBlocked as exc:
        return _blocked(action, f"KILL_SWITCH:{exc.reason}")

    # 2) capability gate. Two layers, both required (fail-closed):
    #   2a) operator capability (LIVE-11B) — persistent operator switch, default OFF.
    #   2b) live env / source backstop (LIVE_SEND_CAPABILITY_IMPLEMENTED — False today).
    # 2a is ADDITIVE: enabling it can never permit a send while 2b/kill switch hold.
    from app.services.live_capability import is_capability_enabled
    if not is_capability_enabled():
        return _blocked(action, "LIVE_CAPABILITY_NOT_ENABLED")
    from app.adapters.zerodha_live_adapter import live_send_allowed
    if not live_send_allowed():
        return _blocked(action, "LIVE_SEND_CAPABILITY_DISABLED")

    # 3) rate-limit guard
    from app.adapters.broker_rate_limit import get_rate_limiter
    if not get_rate_limiter(broker).allow():
        return _blocked(action, "RATE_LIMITED")

    # Intent drives the risk-INCREASING vs risk-REDUCING gating below. Absent →
    # ENTRY (fail-closed). An EXIT reduces exposure and must NEVER be trapped by a
    # concurrency/in-flight state or a risk limit; the duplicate guard (gate 5) still
    # applies so a re-sent identical exit is suppressed.
    intent = str(order.get("intent", "ENTRY")).upper()

    # 4) DB submit / in-flight gate (LIVE-7A T2D: straddle-group-aware — the sibling
    # leg of the SAME straddle action does not count as a concurrent order). ENTRY
    # only — an EXIT must transmit even while another order is in-flight or
    # reconciliation is required, or an open position could not be closed (LIVE-13 P0).
    if intent != "EXIT":
        from app.services.live_lifecycle_runtime import is_new_live_submit_blocked
        # B3D — gate this entry on ITS side's reconciliation verdict (per-side). The leg
        # carries strategy_side from B1; None (unattributed) falls back to the account-
        # level verdict (fail-safe).
        gate = await is_new_live_submit_blocked(
            broker=broker, execution_account_id=execution_account_id,
            straddle_group_id=order.get("straddle_group_id"),
            strategy_side=order.get("strategy_side"))
        if gate["blocked"]:
            return _blocked(action, "SUBMIT_GATE:" + ",".join(gate["reasons"]))

    # 4a) PHANTOM-EXIT GUARD (2026-07-14 P0). An EXIT skips gates 4/4b so a real
    # position can ALWAYS be flattened — but nothing verified the position existed.
    # On 2026-07-14 every entry was blocked by gate 4, yet rehydrated runtime state
    # fired a 14:30 time-exit: real BUY CE+PE hit Zerodha for a position that was
    # never opened (trade_id empty, zero trade rows). Require proof that this system
    # opened the position this session. Permissive on fill/ack lag (see the helper):
    # it refuses only the unambiguous phantom — no entry was ever sent.
    # `force_flatten` is the audited operator escape hatch (emergency squareoff of a
    # broker-truth orphan) and is never set by the strategy runner.
    if intent == "EXIT" and not bool(order.get("force_flatten")):
        from app.services.live_lifecycle_runtime import exit_position_proof
        proof = await exit_position_proof(
            broker_symbol=order.get("broker_symbol", ""),
            side=order.get("side", ""),
            broker=broker, execution_account_id=execution_account_id)
        if not proof["ok"]:
            logger.warning(
                "EXIT_REJECTED_NO_LIVE_POSITION | action=%s | reason=%s | detail=%s "
                "| correlation=%s — refusing to send an exit for a position this "
                "system never opened",
                action, proof["reason"], proof["detail"], correlation_id)
            return _blocked(action, f"EXIT_NO_LIVE_POSITION:{proof['reason']}")

    # 4b) Runtime risk enforcement (LIVE-9A) — fail-closed; before any broker send.
    # Enforced for risk-INCREASING orders (ENTRY) only; an EXIT reduces exposure and
    # must NEVER be risk-blocked.
    if intent != "EXIT":
        from app.services.live_risk_enforcement import evaluate_runtime_risk
        risk = await evaluate_runtime_risk(
            straddle_group_id=order.get("straddle_group_id"),
            lots=order.get("lots"),
            state_provider=risk_state_provider)
        if risk["blocked"]:
            logger.warning("LIVE_RISK_BLOCKED | action=%s | reason=%s | detail=%s",
                           action, risk["reason"], risk.get("detail"))
            return _blocked(action, risk["reason"])

    # 5) duplicate guard
    from app.adapters.live_duplicate_guard import assert_no_duplicate_live_order, DuplicateLiveOrder
    try:
        await assert_no_duplicate_live_order(
            execution_broker=broker, broker_symbol=order.get("broker_symbol", ""),
            side=order.get("side", ""), correlation_id=correlation_id,
            execution_account_id=execution_account_id)
    except DuplicateLiveOrder as exc:
        return _blocked(action, f"DUPLICATE:{exc.reason}")

    # 6) order-shape validation
    shape_err = _validate_order_shape(order)
    if shape_err:
        return _blocked(action, f"ORDER_SHAPE:{shape_err}")

    # 7) idempotency / correlation validation
    if not correlation_id:
        return _blocked(action, "MISSING_CORRELATION_ID")

    # 8) broker send (adapter is itself hard-disabled)
    from app.adapters.zerodha_live_adapter import ZerodhaSendCapableAdapter
    adapter = send_adapter or ZerodhaSendCapableAdapter(execution_account_id)
    logger.warning("LIVE_EXEC_ALL_GATES_PASSED | action=%s — calling send adapter", action)
    result = await adapter.place_order(order)

    # 9) persist the broker-confirmed result to live_orders (official helpers only).
    # ACK → ACKNOWLEDGED (broker_order_id stored, NO fill); UNKNOWN → recon-required
    # (blocks future submit); REJECTED → REJECTED. NEVER inserts broker_fills here.
    persisted = await _persist_place_result(order, correlation_id, broker,
                                            execution_account_id, result)
    return {"sent": True, "reason": "SENT", "result": result,
            "liveOrderId": persisted.get("live_order_id"),
            "status": persisted.get("status")}


async def _persist_place_result(order, correlation_id, broker, account, result) -> dict[str, Any]:
    """Map the adapter's place_order result onto a live_orders row via the
    transition-guarded official helpers. No broker_fills, no LTP, no raw SQL."""
    from db.live_models import insert_live_order, update_live_order_status
    status = (result or {}).get("status")
    boid = (result or {}).get("brokerOrderId")
    side = order.get("side")
    live_order_id = await insert_live_order({
        "execution_broker": broker, "execution_account_id": account,
        "broker_symbol": order.get("broker_symbol"), "broker_order_id": boid,
        "order_side": side, "transaction_type": side,
        "product_type": order.get("product"), "order_type": order.get("order_type"),
        "validity": order.get("validity"), "requested_qty": order.get("qty"),
        "pending_qty": order.get("qty"), "correlation_id": correlation_id,
        "straddle_group_id": order.get("straddle_group_id"),
        # LIVE-24 (24B): carry execution identity onto the persisted order leg.
        "execution_id": order.get("execution_id"),
        # Project B (B1, observational): logical strategy side (SHORT|LONG) on the
        # persisted order leg. Write-path only — reconciliation stays account-scoped.
        "strategy_side": order.get("strategy_side"),
        "status": "CREATED",
    })
    if status == "ACKNOWLEDGED":
        await update_live_order_status(live_order_id, "SUBMITTING")
        await update_live_order_status(live_order_id, "SUBMITTED", extra={"broker_order_id": boid})
        await update_live_order_status(live_order_id, "ACKNOWLEDGED")
        final = "ACKNOWLEDGED"
    elif status == "UNKNOWN":
        await update_live_order_status(
            live_order_id, "UNKNOWN",
            extra={"reconciliation_status": "RECONCILIATION_REQUIRED",
                   "reconciliation_reason": (result or {}).get("reason")},
            event_meta={"reason_code": "PLACE_UNKNOWN",
                        "message": (result or {}).get("reason", "ambiguous place")})
        final = "UNKNOWN"
    elif status == "REJECTED":
        await update_live_order_status(live_order_id, "SUBMITTING")
        await update_live_order_status(
            live_order_id, "REJECTED",
            extra={"broker_rejection_reason": (result or {}).get("reason")})
        final = "REJECTED"
    else:
        # disabled / unexpected — leave CREATED, no position
        final = status or "CREATED"
    return {"live_order_id": live_order_id, "status": final}


async def cancel_live_order(
    *, broker_order_id: str, broker: str = "ZERODHA",
    execution_account_id: str | None = None, send_adapter: Any = None,
) -> dict[str, Any]:
    """Guarded cancel: kill switch → capability → rate-limit → send adapter."""
    from app.adapters.live_kill_switch import assert_broker_mutation_allowed, KillSwitchBlocked
    action = "CANCEL_ORDER"
    try:
        assert_broker_mutation_allowed(action)
    except KillSwitchBlocked as exc:
        return _blocked(action, f"KILL_SWITCH:{exc.reason}")
    from app.services.live_capability import is_capability_enabled
    if not is_capability_enabled():
        return _blocked(action, "LIVE_CAPABILITY_NOT_ENABLED")
    from app.adapters.zerodha_live_adapter import live_send_allowed
    if not live_send_allowed():
        return _blocked(action, "LIVE_SEND_CAPABILITY_DISABLED")
    from app.adapters.broker_rate_limit import get_rate_limiter
    if not get_rate_limiter(broker).allow():
        return _blocked(action, "RATE_LIMITED")
    if not broker_order_id:
        return _blocked(action, "MISSING_BROKER_ORDER_ID")
    from app.adapters.zerodha_live_adapter import ZerodhaSendCapableAdapter
    adapter = send_adapter or ZerodhaSendCapableAdapter(execution_account_id)
    result = await adapter.cancel_order(broker_order_id)
    return {"sent": True, "reason": "SENT", "result": result}
