"""The single guarded Zerodha live-execution boundary.

EVERY future real Zerodha broker mutation (place / cancel / modify) goes through
this service. It runs the full gate chain IN ORDER and reaches the real send
adapter ONLY when every gate passes:

  1. kill switch                 (assert_broker_mutation_allowed — default-block)
  2. capability / live env gate  (live_send_allowed — False today, hard backstop)
  3. rate-limit guard            (per-broker token bucket, fail-closed)
  4. DB submit / in-flight gate  (is_new_live_submit_blocked)
  5. duplicate guard             (place only — correlation/instrument idempotency)
  6. order-shape validation
  7. idempotency / correlation validation
  8. broker send                 (ZerodhaSendCapableAdapter — itself hard-disabled)

DISABLED BY DEFAULT: gate 1 blocks (kill switch engaged) and gate 2 blocks
(LIVE_SEND_CAPABILITY_IMPLEMENTED=False). The send adapter is ALSO hard-disabled,
so even a fully-bypassed chain cannot reach the broker. No mutation path is wired
to StrategyRunner or any route. The manual M1 CLI remains a separate, untouched
test path.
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
) -> dict[str, Any]:
    """Guarded place. Returns {"sent": bool, "reason": str, "result": Any|None}.
    The send adapter is reached ONLY if all 1-7 gates pass."""
    from app.adapters.live_kill_switch import assert_broker_mutation_allowed, KillSwitchBlocked

    action = "PLACE_ORDER"
    # 1) kill switch
    try:
        assert_broker_mutation_allowed(action)
    except KillSwitchBlocked as exc:
        return _blocked(action, f"KILL_SWITCH:{exc.reason}")

    # 2) capability / live env gate (hard backstop — False today)
    from app.adapters.zerodha_live_adapter import live_send_allowed
    if not live_send_allowed():
        return _blocked(action, "LIVE_SEND_CAPABILITY_DISABLED")

    # 3) rate-limit guard
    from app.adapters.broker_rate_limit import get_rate_limiter
    if not get_rate_limiter(broker).allow():
        return _blocked(action, "RATE_LIMITED")

    # 4) DB submit / in-flight gate
    from app.services.live_lifecycle_runtime import is_new_live_submit_blocked
    gate = await is_new_live_submit_blocked(broker=broker, execution_account_id=execution_account_id)
    if gate["blocked"]:
        return _blocked(action, "SUBMIT_GATE:" + ",".join(gate["reasons"]))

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
    return {"sent": True, "reason": "SENT", "result": result}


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
