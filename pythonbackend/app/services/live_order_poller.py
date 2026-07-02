"""LIVE-13 — runtime order-status poller.

A self-gating background loop that, ONLY while the operator's SELECTED execution mode
is LIVE, polls in-flight ``live_orders`` against the broker (read-only) so
ACKNOWLEDGED → FILLED progresses during a live session, then drives the
fill→trade→P&L bridge.

Gated on SELECTED mode (not the effective readiness status) so live orders keep
reconciling even if readiness degrades mid-session while positions are still open —
a degraded LIVE session must never orphan in-flight orders.

This is the missing runtime wiring: ``sync_order_status_from_broker`` and the bridge
already exist but nothing ran them in-session. The poller is read-only against the
broker (order history + tradebook GETs only) and never places/cancels/modifies an
order. When SELECTED mode is PAPER it does nothing (cheap no-op).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SEC = 4.0
_task: asyncio.Task | None = None
_running = False


async def poll_once() -> dict[str, Any]:
    """One poll cycle: sync every in-flight live order, then reconcile fills into
    strategy trades + P&L. No-op unless SELECTED mode is LIVE. Never raises."""
    try:
        from app.services.execution_orchestrator import get_selected_mode
        if get_selected_mode() != "LIVE":
            return {"polled": 0, "reason": "not_live"}
    except Exception:
        return {"polled": 0, "reason": "orchestrator_error"}

    try:
        from app.services.live_order_sync import find_in_flight_orders, sync_order_status_from_broker
        from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
    except Exception as exc:  # noqa: BLE001
        logger.warning("LIVE_POLLER_IMPORT_ERROR | %s", type(exc).__name__)
        return {"polled": 0, "reason": "import_error"}

    creds = get_readonly_zerodha_creds()
    if not creds:
        return {"polled": 0, "reason": "no_creds"}
    api_key, access_token = creds

    polled = 0
    try:
        inflight = await find_in_flight_orders()
    except Exception as exc:  # noqa: BLE001
        logger.warning("LIVE_POLLER_INFLIGHT_ERROR | %s", type(exc).__name__)
        inflight = []
    for o in inflight:
        try:
            await sync_order_status_from_broker(
                o["live_order_id"], api_key=api_key, access_token=access_token)
            polled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("LIVE_POLLER_SYNC_ERROR | order=%s | %s",
                           o.get("live_order_id"), type(exc).__name__)

    # Bridge confirmed fills → strategy trade open/close + fill-based P&L.
    try:
        from app.services.live_fill_bridge import reconcile_all_pending
        await reconcile_all_pending()
    except Exception as exc:  # noqa: BLE001
        logger.warning("LIVE_POLLER_RECONCILE_ERROR | %s", type(exc).__name__)

    return {"polled": polled}


async def _loop() -> None:
    logger.info("LIVE_ORDER_POLLER_STARTED")
    while _running:
        try:
            await poll_once()
        except Exception as exc:  # never let the loop die
            logger.warning("LIVE_POLLER_TICK_ERROR | %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(_POLL_INTERVAL_SEC)
    logger.info("LIVE_ORDER_POLLER_STOPPED")


def start_poller() -> None:
    global _task, _running
    if _running:
        return
    _running = True
    _task = asyncio.create_task(_loop())


async def stop_poller() -> None:
    global _task, _running
    _running = False
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
