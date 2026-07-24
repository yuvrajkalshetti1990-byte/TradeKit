"""Phase 7 — the single guarded broker-mutation boundary.

EVERY future broker mutation (place / cancel / modify / square-off) MUST go
through ``guarded_broker_mutation``. It runs ALL guards in order and only calls
the supplied ``send_fn`` when every gate passes:

  1. kill switch        (assert_broker_mutation_allowed — default-blocking)
  2. rate-limit guard   (per-broker token bucket — fail-closed)
  3. new-submit gate    (in-flight / UNKNOWN / reconciliation-required → blocked)
  4. duplicate guard    (submit only — correlation/instrument idempotency)

Today the kill switch is engaged by default AND LIVE_SEND_CAPABILITY_IMPLEMENTED
is False, so ``send_fn`` is NEVER reached — this is a dormant chokepoint, not an
enabler. No mutation path is wired to it. If any guard blocks, ``send_fn`` is not
called and a structured {"sent": False, "reason": ...} is returned (kill-switch
and duplicate raise their typed exceptions, surfaced as reasons).
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

ACTION_PLACE = "PLACE_ORDER"
ACTION_CANCEL = "CANCEL_ORDER"
ACTION_MODIFY = "MODIFY_ORDER"
ACTION_SQUAREOFF = "SQUARE_OFF"

_SUBMIT_ACTIONS = frozenset({ACTION_PLACE})


async def guarded_broker_mutation(
    action: str,
    *,
    send_fn: Callable[[], Awaitable[Any]],
    broker: str = "ZERODHA",
    execution_account_id: str | None = None,
    duplicate_check: dict[str, Any] | None = None,
    strategy_side: str | None = None,
) -> dict[str, Any]:
    """Run all guards, then ``send_fn`` only if every gate passes.
    Returns {"sent": bool, "reason": str, "result": Any|None}. send_fn is NEVER
    called when any guard blocks."""
    from app.adapters.broker_rate_limit import get_rate_limiter
    from app.adapters.live_kill_switch import assert_broker_mutation_allowed, KillSwitchBlocked

    # 1) kill switch (default-blocking)
    try:
        assert_broker_mutation_allowed(action)
    except KillSwitchBlocked as exc:
        return _blocked(action, f"KILL_SWITCH:{exc.reason}")

    # 2) rate-limit guard (fail-closed)
    if not get_rate_limiter(broker).allow():
        return _blocked(action, "RATE_LIMITED")

    # 3) new-submit gate — in-flight / UNKNOWN / reconciliation-required blocks.
    # B3D — per-side reconciliation verdict when a side is supplied; None → account-level.
    from app.services.live_lifecycle_runtime import is_new_live_submit_blocked
    gate = await is_new_live_submit_blocked(
        broker=broker, execution_account_id=execution_account_id,
        strategy_side=strategy_side)
    if gate["blocked"]:
        return _blocked(action, "SUBMIT_GATE:" + ",".join(gate["reasons"]))

    # 4) duplicate guard (submit only)
    if action in _SUBMIT_ACTIONS:
        from app.adapters.live_duplicate_guard import assert_no_duplicate_live_order, DuplicateLiveOrder
        if not duplicate_check:
            return _blocked(action, "DUPLICATE_CHECK_ARGS_MISSING")  # fail-closed
        try:
            await assert_no_duplicate_live_order(**duplicate_check)
        except DuplicateLiveOrder as exc:
            return _blocked(action, f"DUPLICATE:{exc.reason}")

    # All gates passed → perform the (future) broker call.
    logger.warning("GUARDED_MUTATION_PASSED_GATES | action=%s — calling send_fn", action)
    result = await send_fn()
    return {"sent": True, "reason": "SENT", "result": result}


def _blocked(action: str, reason: str) -> dict[str, Any]:
    logger.warning("GUARDED_MUTATION_BLOCKED | action=%s | reason=%s", action, reason)
    return {"sent": False, "reason": reason, "result": None}


async def guarded_place_order(*, send_fn, duplicate_check, broker="ZERODHA",
                              execution_account_id=None,
                              strategy_side=None) -> dict[str, Any]:
    return await guarded_broker_mutation(
        ACTION_PLACE, send_fn=send_fn, broker=broker,
        execution_account_id=execution_account_id, duplicate_check=duplicate_check,
        strategy_side=strategy_side)


async def guarded_cancel_order(*, send_fn, broker="ZERODHA",
                               execution_account_id=None) -> dict[str, Any]:
    return await guarded_broker_mutation(
        ACTION_CANCEL, send_fn=send_fn, broker=broker,
        execution_account_id=execution_account_id)


async def guarded_modify_order(*, send_fn, broker="ZERODHA",
                               execution_account_id=None) -> dict[str, Any]:
    return await guarded_broker_mutation(
        ACTION_MODIFY, send_fn=send_fn, broker=broker,
        execution_account_id=execution_account_id)
