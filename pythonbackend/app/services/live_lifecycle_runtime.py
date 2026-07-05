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
    Makes NO broker call. Idempotent — pure read.

    LIVE-20 — scoped to the CURRENT IST session: prior-day rows are history (archived
    at startup) and must not count as in-flight against today's readiness."""
    from db.live_models import get_current_session_live_orders as get_all_live_orders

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
                "straddle_group_id": o.get("straddle_group_id"),
            })
            if status == "UNKNOWN":
                unknown += 1
            if status == "RECONCILIATION_REQUIRED" or recon_status == "RECONCILIATION_REQUIRED":
                recon += 1
    return {"active": active, "active_count": len(active),
            "unknown_count": unknown, "recon_count": recon}


async def is_new_live_submit_blocked(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    straddle_group_id: str | None = None,
) -> dict[str, Any]:
    """The single gate for a FUTURE live submit. Returns
    {"blocked": bool, "reasons": [...]} — blocked when any in-flight / UNKNOWN /
    reconciliation-required order exists, or a blocking reconciliation state is
    persisted. Read-only; no broker call.

    LIVE-7A T2D — straddle-group-aware: a clean-active order belonging to the SAME
    ``straddle_group_id`` as the submission in progress (i.e. the sibling leg of the
    same straddle action) does NOT count as a concurrent order, so both legs of one
    straddle pass. UNKNOWN and reconciliation-required orders ALWAYS block,
    regardless of group (ambiguity must never be waived)."""
    reasons: list[str] = []
    summary = await scan_in_flight_live_orders()
    if summary["unknown_count"] > 0:
        reasons.append(f"UNKNOWN_ORDER_PRESENT:{summary['unknown_count']}")
    if summary["recon_count"] > 0:
        reasons.append(f"RECONCILIATION_REQUIRED:{summary['recon_count']}")
    # Same-straddle sibling legs (clean active: not UNKNOWN, not recon-required) are
    # ONE action, not concurrent orders — exclude them from the concurrency block.
    same_group_clean = sum(
        1 for o in summary["active"]
        if straddle_group_id and o.get("straddle_group_id") == straddle_group_id
        and o.get("status") != "UNKNOWN"
        and o.get("reconciliation_status") != "RECONCILIATION_REQUIRED"
    ) if straddle_group_id else 0
    # Any OTHER (unrelated) active order still blocks a new send.
    other_active = (summary["active_count"] - summary["unknown_count"]
                    - summary["recon_count"] - same_group_clean)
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


async def run_position_reconciliation(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    fetch_positions: Any = None, persist: bool = True,
) -> dict[str, Any]:
    """LIVE-7C — read-only position reconciliation.

    Fetches the broker orderbook + tradebook + net position book (GET only),
    reconciles them against DB truth (live_orders + broker_fills) via the existing
    pure-report engine with ``positions_checked=True``, and persists the blocking
    verdict through ``persist_reconciliation_state`` — the SAME state the submit gate
    already consumes (``is_live_entry_blocked_by_reconciliation`` →
    ``is_new_live_submit_blocked``). NEVER places / cancels / modifies / squares off.

    Fail-closed: missing creds or ANY fetch failure persists
    MANUAL_INTERVENTION_REQUIRED (blocks future LIVE submits) rather than leaving the
    state clean. The ``fetch_*`` injectors keep it fully offline in tests; in
    production they default to the rate-limited read-only Kite GET fetchers.
    DORMANT by default — nothing calls this automatically; it is invoked by the
    operator CLI / M2 proof / a future enable-gated scheduler."""
    from app.adapters.zerodha_readonly import (
        get_readonly_zerodha_creds, kite_order_to_simulated,
        kite_trade_to_simulated_fill, kite_position_to_simulated,
    )
    from app.adapters.live_reconciliation import (
        reconcile_live_state, persist_reconciliation_state,
        mark_manual_intervention_required,
    )
    # LIVE-17 — broker capability evaluation is owned by BrokerCapabilityAuthority.
    # Reconciliation no longer calls the protected endpoints or classifies
    # HTTP/TokenException itself; it CONSUMES the authority's trading-capability
    # verdict + payloads. `fetch_*` injectors are passed through unchanged so this
    # function's dependency injection and offline tests are preserved.
    from app.services.broker_capability_authority import evaluate_trading_capabilities

    creds = get_readonly_zerodha_creds()
    if not creds:
        if persist:
            await mark_manual_intervention_required(
                "Position reconciliation could not run: no registry strategyExecution creds",
                broker=broker, execution_account_id=execution_account_id,
                source="KITE_READONLY", mode="RUNTIME")
        return {"ok": False, "error": "NO_REGISTRY_CREDS", "blocked": True}
    api_key, access_token = creds

    tc = evaluate_trading_capabilities(
        api_key=api_key, access_token=access_token,
        fetch_orderbook=fetch_orderbook, fetch_tradebook=fetch_tradebook,
        fetch_positions=fetch_positions)
    if not tc["tradingOk"]:
        errs = tc["payloads"]["errors"]
        if persist:
            await mark_manual_intervention_required(
                f"Position reconciliation fetch failed: ob={errs['orders']} "
                f"tb={errs['fills']} pos={errs['positions']}",
                broker=broker, execution_account_id=execution_account_id,
                source="KITE_READONLY", mode="RUNTIME")
        return {"ok": False, "error": "FETCH_FAILED", "blocked": True,
                "detail": {"ob": errs["orders"], "tb": errs["fills"],
                           "pos": errs["positions"]}}
    payloads = tc["payloads"]
    orders = [kite_order_to_simulated(o) for o in (payloads["orders"] or [])]
    fills = [kite_trade_to_simulated_fill(t) for t in (payloads["fills"] or [])]
    pdata = payloads["positions"] or {}
    net = pdata.get("net") if isinstance(pdata, dict) else (pdata or [])
    positions = [kite_position_to_simulated(p) for p in (net or [])
                 if (p.get("quantity") or 0) != 0]
    report = await reconcile_live_state(orders, fills, positions, positions_checked=True)
    state = None
    if persist:
        state = await persist_reconciliation_state(
            report, broker=broker, execution_account_id=execution_account_id,
            source="KITE_READONLY", mode="RUNTIME")
    blocked = report.overallStatus == "RECONCILIATION_REQUIRED"
    logger.info("LIVE_POSITION_RECON | overall=%s blocking=%s positions=%d",
                report.overallStatus, report.blockingReasons, len(positions))
    return {"ok": True, "overallStatus": report.overallStatus,
            "blockingReasons": report.blockingReasons, "blocked": blocked,
            "report": report.to_dict(), "state": state}


def validate_readonly_broker_access(
    *, http_get: Any = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    fetch_positions: Any = None,
) -> dict[str, Any]:
    """Phase 8 — read-only broker orderbook/tradebook validation. NO mutation,
    NO DB write. Uses the registry strategyExecution creds (token source printed,
    secret never). Rate-limited via the read-only adapter. ``http_get`` (and the
    fetch_* injectors) keep it fully offline in tests.

    Returns {"ok", "tokenSource", "orders": N|None, "trades": N|None, "error"}.

    LIVE-17 — broker capability evaluation (endpoint calls + HTTP/TokenException
    classification) is owned by BrokerCapabilityAuthority; this proof CONSUMES it via
    ``evaluate_trading_capabilities`` and now includes POSITIONS in the verdict, so the
    M2 broker proof is consistent with runtime reconciliation and LIVE readiness (was
    orderbook+tradebook only). The legacy ``http_get`` seam is bridged into fetch
    injectors so existing offline tests keep working unchanged.
    """
    from app.adapters.zerodha_readonly import (
        get_readonly_zerodha_creds, fetch_kite_orderbook, fetch_kite_tradebook,
        fetch_kite_positions,
    )
    from app.services.broker_capability_authority import evaluate_trading_capabilities

    creds = get_readonly_zerodha_creds()
    if not creds:
        return {"ok": False, "tokenSource": None, "orders": None, "trades": None,
                "error": "NO_REGISTRY_CREDS"}
    api_key, access_token = creds
    logger.info("READONLY_VALIDATE | tokenSource=BROKER_REGISTRY(strategyExecution)")

    # Bridge the legacy http_get seam into the authority's fetch-injector contract
    # so http_get-based offline tests remain fully offline.
    if http_get is not None:
        if fetch_orderbook is None:
            fetch_orderbook = lambda *, api_key, access_token: fetch_kite_orderbook(
                api_key=api_key, access_token=access_token, http_get=http_get)
        if fetch_tradebook is None:
            fetch_tradebook = lambda *, api_key, access_token: fetch_kite_tradebook(
                api_key=api_key, access_token=access_token, http_get=http_get)
        if fetch_positions is None:
            fetch_positions = lambda *, api_key, access_token: fetch_kite_positions(
                api_key=api_key, access_token=access_token, http_get=http_get)

    tc = evaluate_trading_capabilities(
        api_key=api_key, access_token=access_token, fetch_orderbook=fetch_orderbook,
        fetch_tradebook=fetch_tradebook, fetch_positions=fetch_positions)
    if not tc["tradingOk"]:
        e = tc["payloads"]["errors"]
        return {"ok": False, "tokenSource": "BROKER_REGISTRY",
                "orders": None, "trades": None,
                "error": f"ORDERBOOK:{e['orders']}|TRADEBOOK:{e['fills']}|POSITIONS:{e['positions']}"}
    p = tc["payloads"]
    return {"ok": True, "tokenSource": "BROKER_REGISTRY",
            "orders": len(p["orders"] or []), "trades": len(p["fills"] or []),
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
