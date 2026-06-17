"""Runtime LIVE-lifecycle wiring — startup recovery scan + new-submit gate.

This is the runtime glue around the (already-built, CLI-tested) read-only
lifecycle helpers. It is DORMANT and FAIL-CLOSED:

  - The startup recovery scan is DB-READ-ONLY (no broker call) and merely records
    whether any in-flight / UNKNOWN / reconciliation-required live order exists,
    so a FUTURE live submit path can refuse to send.
  - A real read-only BROKER reconciliation pass runs ONLY when explicitly enabled
    via ``LIVE_LIFECYCLE_RUNTIME_ENABLED=true`` AND registry creds exist; it is
    rate-limited and never mutates broker or DB beyond the official helpers.
  - Nothing here enables StrategyRunner LIVE, places/cancels/modifies orders, or
    auto-squares-off. It is wired into the FastAPI lifespan but is a no-op for a
    clean DB.

The single source of truth for "may a new live order be sent?" is
``is_new_live_submit_blocked`` — checked by the guarded mutation boundary.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

RUNTIME_ENABLED_VAR = "LIVE_LIFECYCLE_RUNTIME_ENABLED"

# Non-terminal states that mean "the broker may know more than the DB does".
_ACTIVE_STATES = frozenset({
    "CREATED", "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED",
    "CANCEL_REQUESTED", "MODIFY_REQUESTED", "UNKNOWN", "RECONCILIATION_REQUIRED",
})


def is_runtime_reconciliation_enabled() -> bool:
    """Real read-only broker reconciliation at startup runs only when this is
    explicitly true. Default false → fail-closed (DB-only scan, no broker call)."""
    return os.getenv(RUNTIME_ENABLED_VAR, "").strip().lower() == "true"


async def scan_in_flight_live_orders() -> dict[str, Any]:
    """DB-READ-ONLY scan. Returns a summary of non-terminal live orders.
    Makes NO broker call. Idempotent — pure read."""
    from db.live_models import get_all_live_orders

    active: list[dict[str, Any]] = []
    unknown = 0
    recon = 0
    for o in await get_all_live_orders():
        status = o.get("status")
        recon_status = o.get("reconciliation_status")
        if status in _ACTIVE_STATES or recon_status == "RECONCILIATION_REQUIRED":
            active.append({
                "live_order_id": o.get("id"),
                "status": status,
                "broker_order_id": o.get("broker_order_id"),
                "broker_symbol": o.get("broker_symbol"),
                "reconciliation_status": recon_status,
            })
            if status == "UNKNOWN":
                unknown += 1
            if status == "RECONCILIATION_REQUIRED" or recon_status == "RECONCILIATION_REQUIRED":
                recon += 1
    return {"active": active, "active_count": len(active),
            "unknown_count": unknown, "recon_count": recon}


async def is_new_live_submit_blocked(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None
) -> dict[str, Any]:
    """The single gate for a FUTURE live submit. Returns
    {"blocked": bool, "reasons": [...]} — blocked when any in-flight / UNKNOWN /
    reconciliation-required order exists, or a blocking reconciliation state is
    persisted. Read-only; no broker call."""
    reasons: list[str] = []
    summary = await scan_in_flight_live_orders()
    if summary["unknown_count"] > 0:
        reasons.append(f"UNKNOWN_ORDER_PRESENT:{summary['unknown_count']}")
    if summary["recon_count"] > 0:
        reasons.append(f"RECONCILIATION_REQUIRED:{summary['recon_count']}")
    # Any other active order also blocks a new send (no concurrent live orders).
    other_active = summary["active_count"] - summary["unknown_count"] - summary["recon_count"]
    if other_active > 0:
        reasons.append(f"ACTIVE_ORDER_PRESENT:{other_active}")
    try:
        from app.adapters.live_reconciliation import is_live_entry_blocked_by_reconciliation
        if await is_live_entry_blocked_by_reconciliation(broker, execution_account_id):
            reasons.append("RECONCILIATION_STATE_BLOCKING")
    except Exception as exc:  # fail-closed
        reasons.append(f"RECON_STATE_CHECK_ERROR:{type(exc).__name__}")
    return {"blocked": bool(reasons), "reasons": reasons}


async def startup_recovery_scan() -> dict[str, Any]:
    """Called from the FastAPI lifespan. DB-read-only by default; logs clean state
    or records in-flight orders. Optionally runs a real read-only BROKER
    reconciliation pass when LIVE_LIFECYCLE_RUNTIME_ENABLED=true and creds exist.
    NEVER mutates broker. Idempotent — safe across repeated restarts."""
    try:
        summary = await scan_in_flight_live_orders()
    except Exception as exc:
        logger.warning("LIVE_RECOVERY_SCAN_ERROR | %s — assuming clean (DB read failed)",
                       type(exc).__name__)
        return {"active_count": 0, "reconciled": False, "error": type(exc).__name__}

    if summary["active_count"] == 0:
        logger.info("LIVE_RECOVERY_SCAN_CLEAN | no in-flight live orders")
        return {"active_count": 0, "reconciled": False}

    for o in summary["active"]:
        logger.warning(
            "LIVE_RECOVERY_IN_FLIGHT | live_order_id=%s status=%s broker_order_id=%s symbol=%s",
            o["live_order_id"], o["status"], o["broker_order_id"], o["broker_symbol"])
    logger.warning(
        "LIVE_RECOVERY_BLOCK_NEW_SUBMIT | active=%d unknown=%d recon=%d "
        "— new live submit is blocked until reconciled",
        summary["active_count"], summary["unknown_count"], summary["recon_count"])

    reconciled = False
    if is_runtime_reconciliation_enabled():
        reconciled = await _run_readonly_reconciliation(summary["active"])
    else:
        logger.info("LIVE_RECOVERY_RECON_DISABLED | %s!=true — DB-only scan, no broker call",
                    RUNTIME_ENABLED_VAR)
    return {"active_count": summary["active_count"], "reconciled": reconciled,
            "unknown_count": summary["unknown_count"], "recon_count": summary["recon_count"]}


async def reconciliation_tick() -> dict[str, Any]:
    """One read-only reconciliation pass: DB scan, and (only if enabled + creds)
    a read-only broker reconciliation of in-flight orders. NEVER mutates broker.
    Idempotent — appends no duplicate fills/events (delegates to the official
    read-only sync helper which dedupes)."""
    summary = await scan_in_flight_live_orders()
    if summary["active_count"] == 0:
        logger.debug("LIVE_RECON_TICK_CLEAN | no in-flight orders — no broker call")
        return {"active_count": 0, "reconciled": False}
    reconciled = False
    if is_runtime_reconciliation_enabled():
        reconciled = await _run_readonly_reconciliation(summary["active"])
    return {"active_count": summary["active_count"], "reconciled": reconciled}


async def reconciliation_loop(
    *, interval_s: float = 60.0, max_iterations: int | None = None,
    stop_event: "asyncio.Event | None" = None,
) -> dict[str, Any]:
    """Scheduled read-only reconciliation loop. DISABLED by default — returns
    immediately unless LIVE_LIFECYCLE_RUNTIME_ENABLED=true. Bounded (interval +
    optional max_iterations + cancellable stop_event); never busy-loops; never
    mutates broker. Safe to cancel on shutdown."""
    if not is_runtime_reconciliation_enabled():
        logger.info("LIVE_RECON_LOOP_DISABLED | %s!=true — loop not started", RUNTIME_ENABLED_VAR)
        return {"started": False, "iterations": 0}
    interval_s = max(1.0, float(interval_s))  # no busy loop
    iterations = 0
    logger.info("LIVE_RECON_LOOP_START | interval=%.1fs max=%s", interval_s, max_iterations)
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                await reconciliation_tick()
            except Exception as exc:
                logger.warning("LIVE_RECON_TICK_ERROR | %s — continuing", type(exc).__name__)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            try:
                if stop_event is not None:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
                    if stop_event.is_set():
                        break
                else:
                    await asyncio.sleep(interval_s)
            except asyncio.TimeoutError:
                pass  # interval elapsed → next tick
    except asyncio.CancelledError:
        logger.info("LIVE_RECON_LOOP_CANCELLED | iterations=%d", iterations)
        raise
    logger.info("LIVE_RECON_LOOP_STOP | iterations=%d", iterations)
    return {"started": True, "iterations": iterations}


def validate_readonly_broker_access(
    *, http_get: Any = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
) -> dict[str, Any]:
    """Phase 8 — read-only broker orderbook/tradebook validation. NO mutation,
    NO DB write. Uses the registry strategyExecution creds (token source printed,
    secret never). Rate-limited via the read-only adapter. ``http_get`` (and the
    fetch_* injectors) keep it fully offline in tests.

    Returns {"ok", "tokenSource", "orders": N|None, "trades": N|None, "error"}.
    """
    from app.adapters.zerodha_readonly import (
        get_readonly_zerodha_creds, fetch_kite_orderbook, fetch_kite_tradebook,
    )
    _ob = fetch_orderbook or fetch_kite_orderbook
    _tb = fetch_tradebook or fetch_kite_tradebook

    creds = get_readonly_zerodha_creds()
    if not creds:
        return {"ok": False, "tokenSource": None, "orders": None, "trades": None,
                "error": "NO_REGISTRY_CREDS"}
    api_key, access_token = creds
    logger.info("READONLY_VALIDATE | tokenSource=BROKER_REGISTRY(strategyExecution)")
    ob = _ob(api_key=api_key, access_token=access_token, http_get=http_get)
    tb = _tb(api_key=api_key, access_token=access_token, http_get=http_get)
    if not ob.get("ok") or not tb.get("ok"):
        return {"ok": False, "tokenSource": "BROKER_REGISTRY",
                "orders": None, "trades": None,
                "error": f"ORDERBOOK:{ob.get('error')}|TRADEBOOK:{tb.get('error')}"}
    return {"ok": True, "tokenSource": "BROKER_REGISTRY",
            "orders": len(ob.get("data") or []), "trades": len(tb.get("data") or []),
            "error": None}


async def _run_readonly_reconciliation(active: list[dict[str, Any]]) -> bool:
    """Read-only broker reconciliation for in-flight orders (opt-in). Uses the
    rate-limited GET-only fetchers via sync_order_status_from_broker. NEVER
    submits/cancels/modifies. Returns True if it ran."""
    try:
        from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
        from app.services.live_order_sync import sync_order_status_from_broker
    except Exception as exc:
        logger.warning("LIVE_RECOVERY_RECON_IMPORT_ERROR | %s", type(exc).__name__)
        return False
    creds = get_readonly_zerodha_creds()
    if not creds:
        logger.warning("LIVE_RECOVERY_RECON_NO_CREDS | registry strategyExecution creds missing — skip")
        return False
    api_key, access_token = creds
    for o in active:
        if not o.get("broker_order_id"):
            continue
        try:
            r = await sync_order_status_from_broker(
                o["live_order_id"], api_key=api_key, access_token=access_token)
            logger.info("LIVE_RECOVERY_RECON | live_order_id=%s result=%s status=%s",
                        o["live_order_id"], r.get("result"), r.get("status"))
        except Exception as exc:
            logger.warning("LIVE_RECOVERY_RECON_ORDER_ERROR | live_order_id=%s | %s",
                           o["live_order_id"], type(exc).__name__)
    return True
