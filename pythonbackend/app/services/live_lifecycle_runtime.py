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

# Serializes ensure_session_reconciliation_clean(): two rapid triggers (e.g. a repeated
# Zerodha token-save, or a token-set racing the 09:08 pre-open pass) must not launch
# overlapping reconciliation runs. Python 3.10+ asyncio.Lock binds to the running loop
# on first use, so a module-level instance is safe across the app + tests.
_recon_run_lock = asyncio.Lock()

# Non-terminal states that mean "the broker may know more than the DB does".
_ACTIVE_STATES = frozenset({
    "CREATED", "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED",
    "CANCEL_REQUESTED", "MODIFY_REQUESTED", "UNKNOWN", "RECONCILIATION_REQUIRED",
})

# Terminal states in which an order reached the market but closed NOTHING. Paired
# with filled_qty == 0 this identifies a SUPERSEDED exit attempt — a leg that was
# placed, never filled, and cancelled/rejected. It is not an exit, and must not be
# mistaken for one by the adoption conflict guard (2026-09-02).
_SUPERSEDED_EXIT_STATES = frozenset({"CANCELLED", "REJECTED"})

# Marks a live_orders row that records an operator's OWN broker round-trip, executed
# outside TradeKit and adopted only so reconciliation can see it. Such a row belongs to
# a manual_trades entry, NOT to a strategy trade, so strategy-order attribution must
# skip it — otherwise a manual leg on a strike's symbol would make every later strategy
# adoption on that symbol AMBIGUOUS_TRADE_MAPPING. See operator_adopt_manual_round_trip.
_MANUAL_STANDALONE = "OPERATOR_ADOPTED_MANUAL_STANDALONE"

# An entry order in one of these states proves NOTHING — it never reached the market.
# Any other state (incl. in-flight/UNKNOWN) means a position may exist, so an exit
# must be allowed through: never trap a real position behind this guard.
_ENTRY_PROVES_NOTHING_STATES = frozenset({"REJECTED", "CANCELLED", "FAILED", "BLOCKED"})


async def exit_position_proof(
    *, broker_symbol: str, side: str, broker: str = "ZERODHA",
    execution_account_id: str | None = None,
) -> dict[str, Any]:
    """PHANTOM-EXIT GUARD (2026-07-14 P0). Answer: did THIS system open a position in
    ``broker_symbol`` this session that ``side`` would actually close?

    DB-only, no broker call, no state mutation. Truth sources are the two existing
    session-scoped authorities: current-session ``live_orders`` and ``broker_fills``.

    An EXIT is the mirror of its entry: a BUY exit covers a SELL (short) entry; a SELL
    exit closes a BUY (long) entry. So the proof is an opposite-side entry in this
    session.

      no opposite-side entry order AND no opposite-side fill → NO_ENTRY_THIS_SESSION (refuse)
      entry filled but already fully closed                   → ALREADY_FLAT       (refuse)
      otherwise (incl. entry in-flight / fills not yet synced) → ok                (allow)

    Deliberately permissive on lag: an entry order in ANY non-dead state allows the exit,
    because a position may exist even before its fill is ingested. It refuses only the
    unambiguous case — we never sent an entry, therefore we cannot hold a position.
    On 2026-07-14 every entry was rejected by the submit gate, so no entry order existed,
    yet the runner's rehydrated phantom state fired a 14:30 time-exit that sent real BUY
    orders to Zerodha. This is the gate that stops that."""
    from db.live_models import (
        get_current_session_broker_fills, get_current_session_live_orders,
    )

    side = (side or "").upper()
    entry_side = "SELL" if side == "BUY" else "BUY"

    def _same(row: dict[str, Any]) -> bool:
        if row.get("broker_symbol") != broker_symbol:
            return False
        row_broker = (row.get("broker") or row.get("execution_broker") or "ZERODHA")
        return str(row_broker).upper() == str(broker).upper()

    orders = [o for o in await get_current_session_live_orders() if _same(o)]
    fills = [f for f in await get_current_session_broker_fills() if _same(f)]

    entry_orders = [
        o for o in orders
        if str(o.get("order_side") or "").upper() == entry_side
        and str(o.get("status") or "").upper() not in _ENTRY_PROVES_NOTHING_STATES
    ]
    entry_filled = sum(int(f.get("fill_qty") or 0) for f in fills
                       if str(f.get("side") or "").upper() == entry_side)
    exit_filled = sum(int(f.get("fill_qty") or 0) for f in fills
                      if str(f.get("side") or "").upper() == side)
    open_qty = entry_filled - exit_filled

    detail = {"symbol": broker_symbol, "exitSide": side, "entrySide": entry_side,
              "entryOrders": len(entry_orders), "entryFilledQty": entry_filled,
              "exitFilledQty": exit_filled, "openQty": open_qty}

    if not entry_orders and entry_filled == 0:
        return {"ok": False, "reason": "NO_ENTRY_THIS_SESSION", "detail": detail}
    if entry_filled > 0 and open_qty <= 0:
        return {"ok": False, "reason": "ALREADY_FLAT", "detail": detail}
    return {"ok": True, "reason": None, "detail": detail}


def is_runtime_reconciliation_enabled() -> bool:
    """Real read-only broker reconciliation at startup runs only when this is
    explicitly true. Default false → fail-closed (DB-only scan, no broker call)."""
    return os.getenv(RUNTIME_ENABLED_VAR, "").strip().lower() == "true"


# ── LIVE-24 (24E) — transient vs permanent block classification ──────────────
# A LIVE-submit block is TRANSIENT when it can clear by itself once broker health
# returns (403 / broker-session expiry / capability-fetch failure). It is PERMANENT
# (manual) when it reflects an in-flight ambiguity or an unresolved reconciliation
# mismatch that a health probe can never safely resolve. The classification is
# recorded in the EXISTING reconciliation-state ``reason`` field via a machine token
# (no schema change) so the auto-unblock probe can read it back.
CLASS_TRANSIENT = "TRANSIENT"
CLASS_PERMANENT = "PERMANENT"
_CLASS_TOKEN_PREFIX = "[CLASS:"

# Tokens that mean "broker-side health may restore this" → transient.
_TRANSIENT_MARKERS = ("403", "FORBIDDEN", "SESSION", "TOKEN", "CAPABILITY",
                      "FETCH_FAILED", "AUTH")
# Tokens that must stay manual regardless of a health probe → permanent.
_PERMANENT_MARKERS = ("UNKNOWN", "RECONCILIATION_REQUIRED", "MISMATCH",
                      "ORPHAN", "SIGN_MISMATCH", "QTY_MISMATCH")


def classify_block_reason(reason: str | None) -> str:
    """Classify a block reason string → CLASS_TRANSIENT / CLASS_PERMANENT.
    Fail-closed to PERMANENT (a reason we cannot classify must not auto-unblock)."""
    r = (reason or "").upper()
    if any(m in r for m in _PERMANENT_MARKERS):
        return CLASS_PERMANENT
    if any(m in r for m in _TRANSIENT_MARKERS):
        return CLASS_TRANSIENT
    return CLASS_PERMANENT


def _tag_reason(reason: str, classification: str) -> str:
    """Embed the classification token into the reason (round-trips via the existing
    reconciliation-state ``reason`` column — no new schema)."""
    return f"{_CLASS_TOKEN_PREFIX}{classification}] {reason}"


def _classification_of_state(state: dict[str, Any] | None) -> str | None:
    """Read the embedded classification token back from a persisted state's reason."""
    if not state:
        return None
    reason = str(state.get("reason") or "")
    if _CLASS_TOKEN_PREFIX in reason:
        try:
            token = reason.split(_CLASS_TOKEN_PREFIX, 1)[1].split("]", 1)[0]
            return token.strip().upper() or None
        except Exception:
            return None
    # No token → infer from the reason text (fail-closed via classify_block_reason).
    return classify_block_reason(reason) if reason else None


async def mark_block(
    reason: str, classification: str, *,
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    source: str = "RUNTIME", mode: str = "RUNTIME",
) -> dict[str, Any]:
    """Persist a MANUAL_INTERVENTION_REQUIRED block tagged with its classification
    (LIVE-24 24E). Wraps the existing ``mark_manual_intervention_required`` — the block
    still blocks all future LIVE submits; the tag only lets the auto-unblock probe know
    a TRANSIENT block may clear on broker health recovery."""
    from app.adapters.live_reconciliation import mark_manual_intervention_required
    return await mark_manual_intervention_required(
        _tag_reason(reason, classification), broker=broker,
        execution_account_id=execution_account_id, source=source, mode=mode)


async def auto_unblock_transient_if_healthy(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    health_check: Any = None,
) -> dict[str, Any]:
    """LIVE-24 (24E) — if the current block is TRANSIENT and broker health has
    returned, clear the reconciliation-blocking state so FUTURE submits are allowed.

    NEVER enqueues, replays, or re-sends any order — it only clears the gate. A
    PERMANENT block (in-flight UNKNOWN / recon mismatch) is left untouched (manual).
    ``health_check`` is an injectable async/sync callable returning a truthy 'healthy'
    verdict; default probes the SAME read-only broker capability check used at
    preparation. Fail-closed: any probe error leaves the block in place."""
    from app.adapters.live_reconciliation import (
        get_reconciliation_state, mark_reconciliation_clean, RECON_CLEAN,
    )
    state = await get_reconciliation_state(broker, execution_account_id)
    if state is None or state.get("status") == RECON_CLEAN:
        return {"unblocked": False, "reason": "not_blocked"}
    classification = _classification_of_state(state)
    if classification != CLASS_TRANSIENT:
        return {"unblocked": False, "reason": "permanent_block",
                "classification": classification}

    try:
        healthy = await _probe_broker_health(health_check)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        logger.warning("AUTO_UNBLOCK_PROBE_ERROR | %s — block held", type(exc).__name__)
        return {"unblocked": False, "reason": f"probe_error:{type(exc).__name__}"}

    if not healthy:
        return {"unblocked": False, "reason": "broker_unhealthy"}

    await mark_reconciliation_clean(
        broker=broker, execution_account_id=execution_account_id,
        source="AUTO_UNBLOCK", mode="RUNTIME")
    logger.warning(
        "AUTO_UNBLOCKED | broker=%s account=%s | transient block cleared on broker "
        "health recovery — NO order replayed",
        broker, execution_account_id or "DEFAULT")
    return {"unblocked": True, "reason": "transient_recovered"}


async def _probe_broker_health(health_check: Any = None) -> bool:
    """Re-probe broker trading capability (read-only). Reuses the same capability/
    session check used at preparation. Returns True only on a healthy verdict."""
    if health_check is not None:
        res = health_check()
        if hasattr(res, "__await__"):
            res = await res
        if isinstance(res, dict):
            return bool(res.get("tradingOk") or res.get("healthy") or res.get("ok"))
        return bool(res)
    from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
    from app.services.broker_capability_authority import evaluate_trading_capabilities
    creds = get_readonly_zerodha_creds()
    if not creds:
        return False
    api_key, access_token = creds
    tc = evaluate_trading_capabilities(api_key=api_key, access_token=access_token)
    return bool(tc.get("tradingOk"))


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
    straddle_group_id: str | None = None, strategy_side: str | None = None,
) -> dict[str, Any]:
    """The single gate for a FUTURE live submit. Returns
    {"blocked": bool, "reasons": [...]} — blocked when an UNKNOWN or
    reconciliation-required order exists, or a blocking reconciliation state is
    persisted. Read-only; no broker call.

    LIVE-7A T2D seeded group-awareness so the two legs of ONE straddle could pass
    together while any other clean-active order still blocked. That "one straddle
    action in flight, account-wide" rule is SUPERSEDED: clean-active orders no longer
    gate a new submit at all, regardless of group, because they are known — not
    ambiguous — exposure. See the concurrency note in the body for the production
    evidence (2026-09-02) and what replaced it.

    UNKNOWN and reconciliation-required orders ALWAYS block, regardless of group:
    ambiguity must never be waived.

    Project B3D — ``strategy_side`` (SHORT|LONG) selects the PER-SIDE reconciliation
    verdict, so an independent LONG and SHORT entry are gated by their own side's verdict
    (a block on one side no longer blocks the other). ``None`` reads the account-level
    verdict — byte-identical to pre-B3D — which is the fail-safe default for any caller
    that does not carry a side (e.g. cancel/modify)."""
    reasons: list[str] = []
    summary = await scan_in_flight_live_orders()
    if summary["unknown_count"] > 0:
        reasons.append(f"UNKNOWN_ORDER_PRESENT:{summary['unknown_count']}")
    if summary["recon_count"] > 0:
        reasons.append(f"RECONCILIATION_REQUIRED:{summary['recon_count']}")
    # A clean-active order (ACKNOWLEDGED / SUBMITTED / PARTIALLY_FILLED...) is a
    # KNOWN order that has simply not settled yet. It carries no ambiguity about
    # current exposure, so it no longer blocks an unrelated send — whether it is the
    # sibling leg of THIS straddle or a leg of a different strike's straddle.
    #
    # This used to block: `other_active` counted every clean-active order outside the
    # caller's own straddle_group_id. Because the strikes are entered sequentially
    # inside one tick pass, the first strike's own un-settled legs blocked every
    # sibling strike, making multi-strike market-open entry structurally impossible.
    # Prod 2026-09-02 — S2 entered 09:15:07; S3 (09:15:08) and S4 (09:15:14) both
    # decided ENTER and were refused DB_ACTIVE_ORDERS:2, with the one-shot
    # forced_entry flag already burned. Every LIVE session since 2026-08-20 shows the
    # same signature: exactly one strike per 3-minute bar, the rest trickling in on
    # later bars.
    #
    # What still blocks, unconditionally and in BOTH gates: UNKNOWN and
    # RECONCILIATION_REQUIRED, handled above. Ambiguity is never waived — that is the
    # property this gate exists to protect and it is fully intact. Throughput is
    # owned by broker_rate_limit, not by this gate.
    _ = straddle_group_id  # still accepted from callers; group identity no longer gates
    try:
        from app.adapters.live_reconciliation import is_live_entry_blocked_by_reconciliation
        if await is_live_entry_blocked_by_reconciliation(
                broker, execution_account_id, strategy_side):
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
        # 2026-07-14 P0 — a clean DB is NOT a CLEAN verdict. The submit gate needs a
        # verdict recorded in the CURRENT IST session or it blocks every LIVE entry.
        # Establish one against broker truth (read-only, fail-closed).
        session = await ensure_session_reconciliation_clean(reason="STARTUP_CLEAN_DB")
        # `reconciled` keeps its original meaning — "in-flight orders were reconciled
        # against the broker" — and stays False here (there were none). The session
        # verdict is ADDITIVE so the existing return contract is unchanged.
        return {"active_count": 0, "reconciled": False,
                "session_reconciliation": session}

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


async def ensure_session_reconciliation_clean(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    reason: str = "STARTUP", force: bool = False,
) -> dict[str, Any]:
    """Serialized public entry — see _ensure_session_reconciliation_clean_impl for the
    full contract. The lock guarantees that concurrent callers (e.g. two rapid Zerodha
    token-save events, or a token-set racing the 09:08 pre-open pass) do NOT run
    overlapping reconciliations: the first records its verdict, then each waiter re-reads
    state and — if the first recorded CLEAN this session — no-ops via the early return.

    It also cannot overwrite a genuine block with CLEAN: the underlying
    run_position_reconciliation persists the REAL verdict (CLEAN only when broker truth
    and DB truth agree); an orphan/mismatch/fetch-failure persists the block, not CLEAN.
    Serializing merely removes the redundant concurrent run and any persist race."""
    async with _recon_run_lock:
        return await _ensure_session_reconciliation_clean_impl(
            broker=broker, execution_account_id=execution_account_id, reason=reason,
            force=force)


async def _ensure_session_reconciliation_clean_impl(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    reason: str = "STARTUP", force: bool = False,
) -> dict[str, Any]:
    """Establish a CLEAN reconciliation verdict for the CURRENT IST session (2026-07-14 P0).

    ``is_live_entry_blocked_by_reconciliation`` is fail-closed: it BLOCKS every LIVE
    entry unless a CLEAN verdict was recorded **in the current IST session**. Before
    this function existed, nothing in production ever recorded one —
    ``startup_recovery_scan`` returned early on a clean DB without persisting a verdict,
    and ``run_position_reconciliation`` was dormant ("nothing calls this automatically").
    Net effect: a StrategyRunner LIVE entry could NEVER be submitted. That is why the
    2026-07-14 09:15:40 forced entry was rejected with
    ``SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING`` despite a valid token and live ticks.

    Fail-closed and honest:
      * already CLEAN this session      → no-op.
      * runtime reconciliation disabled → NOT clean; logs loudly that every LIVE entry
                                          will be rejected (never fakes a verdict).
      * otherwise                       → runs the read-only broker reconciliation
                                          (GET only) which persists CLEAN **only** when
                                          broker truth and DB truth agree. A mismatch,
                                          an orphan or a fetch failure leaves the block
                                          in place, with reasons.

    Places NO order and mutates NO broker state."""
    from app.adapters.live_reconciliation import (
        RECON_CLEAN, _recon_is_same_ist_session, get_reconciliation_state,
    )

    state = await get_reconciliation_state(broker, execution_account_id)
    if (not force and state is not None and state.get("status") == RECON_CLEAN
            and _recon_is_same_ist_session(state.get("checked_at"))):
        logger.info("LIVE_SESSION_RECON_ALREADY_CLEAN | reason=%s", reason)
        return {"clean": True, "ran": False, "reason": "ALREADY_CLEAN_THIS_SESSION"}
    if force:
        # ``force`` skips ONLY the already-clean short-circuit above, so an operator can
        # obtain a FRESH broker-vs-DB comparison while a position is open. Every other
        # gate below is untouched: the runtime-enabled check, the broker-token defer, and
        # the real read-only reconciliation that persists the GENUINE verdict. It cannot
        # manufacture CLEAN — a mismatch, orphan or fetch failure still records the block.
        # Motivation (2026-08-21): the C6 single-leg validation could never evidence a
        # reconciliation against an OPEN position, because the 09:08 pre-open pass had
        # already recorded CLEAN and every later call replayed that cached verdict.
        logger.info("LIVE_SESSION_RECON_FORCED | reason=%s | prior=%s", reason,
                    (state or {}).get("status"))

    if not is_runtime_reconciliation_enabled():
        logger.warning(
            "LIVE_ENTRY_BLOCKED_NO_RECONCILIATION | %s!=true — no reconciliation can "
            "run, so no CLEAN verdict can be recorded and EVERY LIVE entry will be "
            "rejected by the submit gate (reason=%s)", RUNTIME_ENABLED_VAR, reason)
        return {"clean": False, "ran": False,
                "reason": f"{RUNTIME_ENABLED_VAR}_NOT_TRUE"}

    # Broker-token gate: if no Zerodha execution creds are present yet (operator has not
    # logged in this session), DEFER — do not run, and do not pin a block. Running now
    # would fail the read-only fetch and persist MANUAL_INTERVENTION_REQUIRED, surfacing
    # as "manual intervention needed" during the pre-login window (2026-07-15). Entries
    # stay blocked (fail-closed: no CLEAN verdict yet), but without the alarming pinned
    # state; the exchange-token handler re-runs this the instant a fresh token lands.
    try:
        from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
        _creds_present = get_readonly_zerodha_creds() is not None
    except Exception:
        _creds_present = True  # unknown → fall through and let the real run decide
    if not _creds_present:
        logger.info(
            "LIVE_SESSION_RECON_DEFERRED_NO_BROKER_TOKEN | reason=%s — Zerodha execution "
            "creds not present yet; deferring reconciliation until login (no block pinned)",
            reason)
        return {"clean": False, "ran": False, "deferred": True,
                "reason": "BROKER_TOKEN_NOT_PRESENT"}

    try:
        result = await run_position_reconciliation(
            broker=broker, execution_account_id=execution_account_id, persist=True)
    except Exception as exc:  # noqa: BLE001 — fail-closed: never fabricate CLEAN
        logger.warning("LIVE_SESSION_RECON_ERROR | %s — block held (reason=%s)",
                       type(exc).__name__, reason)
        return {"clean": False, "ran": True, "reason": f"ERROR:{type(exc).__name__}"}

    clean = bool(result.get("ok")) and not result.get("blocked")
    if clean:
        logger.warning(
            "LIVE_SESSION_RECON_CLEAN | reason=%s — broker and DB agree; LIVE entries "
            "are unblocked for this session", reason)
    else:
        logger.warning(
            "LIVE_SESSION_RECON_BLOCKED | reason=%s | overall=%s | blocking=%s — LIVE "
            "entries stay blocked until this is resolved",
            reason, result.get("overallStatus"), result.get("blockingReasons"))
    return {"clean": clean, "ran": True, "reason": result.get("overallStatus"),
            "blockingReasons": result.get("blockingReasons")}


async def reconciliation_tick() -> dict[str, Any]:
    """One read-only reconciliation pass: DB scan, and (only if enabled + creds)
    a read-only broker reconciliation of in-flight orders. NEVER mutates broker.
    Idempotent — appends no duplicate fills/events (delegates to the official
    read-only sync helper which dedupes)."""
    # LIVE-24 (24E): before anything else, try to clear a TRANSIENT block if broker
    # health has recovered (unblocks FUTURE submits only — never replays an order).
    auto_unblock: dict[str, Any] = {"unblocked": False, "reason": "disabled"}
    if is_runtime_reconciliation_enabled():
        try:
            auto_unblock = await auto_unblock_transient_if_healthy()
        except Exception as exc:  # noqa: BLE001 — fail-closed, never break the tick
            logger.warning("AUTO_UNBLOCK_TICK_ERROR | %s", type(exc).__name__)
    summary = await scan_in_flight_live_orders()
    if summary["active_count"] == 0:
        logger.debug("LIVE_RECON_TICK_CLEAN | no in-flight orders — no broker call")
        return {"active_count": 0, "reconciled": False, "autoUnblock": auto_unblock}
    reconciled = False
    if is_runtime_reconciliation_enabled():
        reconciled = await _run_readonly_reconciliation(summary["active"])
    return {"active_count": summary["active_count"], "reconciled": reconciled,
            "autoUnblock": auto_unblock}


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


def _broker_ts_is_today_ist(ts: Any) -> bool:
    """True if a Kite order/fill timestamp (IST, 'YYYY-MM-DD HH:MM:SS…') belongs to the
    current IST trading session. Used to drop prior-day broker orders/fills that Kite's
    orderbook/tradebook retain over a weekend/holiday, so the order/fill reconciliation is
    scoped to the current session on BOTH sides. FAIL-OPEN: an empty/unparseable ts is kept
    (return True) so the safety comparison never silently drops a real current order."""
    if not ts:
        return True
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        d = datetime.strptime(str(ts)[:10], "%Y-%m-%d").date()
        return d == datetime.now(ZoneInfo("Asia/Kolkata")).date()
    except Exception:  # noqa: BLE001 — unparseable → fail-open (keep), never drop a real order
        return True


async def build_expected_positions() -> list[Any]:
    """C6 Phase 2 — the expected-shape ledger for open LIVE strategy positions.

    One ``ExpectedPosition`` per open trade that is genuinely held at the broker:

        shape   <- trades.option_type          (STR | CE | PE — the entry-time contract)
        side    <- trades.direction            (SHORT | LONG)
        qty/leg <- live_orders.filled_qty on the OPENING side  (broker-fill truth)
        symbol  <- live_orders.broker_symbol   (what was actually submitted)

    Deliberate choices:

    * **A trade with no opening-side live_orders row is SKIPPED, not flagged.** That is
      the structural signature of a PAPER trade, and PAPER positions must never enter a
      LIVE broker comparison — flagging them UNKNOWN would block LIVE submits forever
      on any box that had ever paper-traded. The filter is structural (does a broker
      order exist?) rather than trusting ``trades.execution_mode``, which has been
      mislabelled on a real LIVE fill before (PR #73).
    * **Quantity is never recomputed from config.** ``resolve_lots`` is leg-scoped and
      mutable mid-session (per-strike lots, bb888e4); using it would fabricate a
      QUANTITY_MISMATCH the moment an operator edits a lot override on an open
      position. A leg whose opened qty cannot be established stays ``None`` and
      classifies UNKNOWN (fail-closed).
    * Read-only. No mutation, no broker call.
    """
    from app.strategy.position_shape import ExpectedPosition
    from db.database import get_db_connection
    from db.live_models import get_live_orders_for_trade

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT trade_id, strike_label, option_type, direction, index_name "
            "FROM trades WHERE status = 'ACTIVE' AND origin_type = 'SIGNAL'"
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

    out: list[Any] = []
    for row in rows:
        trade_id = row.get("trade_id")
        if not trade_id:
            continue
        direction = str(row.get("direction") or "").upper()
        side = "LONG" if direction == "LONG" else "SHORT"
        # A short OPENS with SELL, a long OPENS with BUY. Counting only the opening side
        # keeps a retried/partial exit from inflating the held quantity.
        opening_side = "BUY" if side == "LONG" else "SELL"

        try:
            orders = await get_live_orders_for_trade(str(trade_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("SHAPE_ORDER_LOOKUP_FAILED | trade=%s | %s",
                           trade_id, type(exc).__name__)
            continue

        qty_by_leg: dict[str, int] = {}
        sym_by_leg: dict[str, str] = {}
        for o in orders:
            if (o.get("transaction_type") or o.get("order_side") or "").upper() != opening_side:
                continue
            sym = str(o.get("broker_symbol") or "").upper()
            leg = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else None)
            if leg is None:
                continue
            qty = int(o.get("filled_qty") or 0) or int(o.get("requested_qty") or 0)
            if qty > 0:
                qty_by_leg[leg] = qty_by_leg.get(leg, 0) + qty
                sym_by_leg.setdefault(leg, sym)

        if not sym_by_leg:
            continue  # no LIVE broker order for this trade → PAPER position → not ours

        option_type = row.get("option_type")
        # Sign the expectation: a short is held as a negative net quantity.
        sign = 1 if side == "LONG" else -1
        legs: dict[str, int | None] = {}
        from app.strategy.position_shape import expected_legs as _expected_legs
        for leg in _expected_legs(option_type, 0):
            held = qty_by_leg.get(leg)
            legs[leg] = None if held is None else sign * abs(held)

        out.append(ExpectedPosition(
            trade_id=str(trade_id),
            strike_label=str(row.get("strike_label") or ""),
            strategy_side=side,
            option_type=str(getattr(option_type, "value", option_type) or ""),
            legs=legs,
            # EVERY leg this trade submitted an opening order for — deliberately NOT
            # filtered to the expected legs. The observed map is built from these
            # symbols, so filtering would make UNEXPECTED_LEG undetectable by
            # construction: a CE_ONLY trade holding a stray PE would simply never look
            # at PE. `legs` carries the expectation; `symbols` carries the footprint.
            symbols=dict(sym_by_leg),
        ))

    if out:
        logger.info("SHAPE_EXPECTATION_BUILT | positions=%d | %s", len(out),
                    [f"{p.strike_label}/{p.strategy_side}:{p.option_type}" for p in out])
    return out


async def run_position_reconciliation(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    fetch_positions: Any = None, persist: bool = True,
    force_recovery: bool = False,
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

    Invoked at PROCESS STARTUP when the operator's SELECTED mode is LIVE
    (``main.py::_live_startup_recon_step``), and on demand by the operator CLI
    (``scripts/live_reconcile.py``), the M2 proof and the resolve/adopt routes. There is
    no periodic scheduler — the verdict changes only when something asks it to.
    (An earlier version of this docstring said "DORMANT — nothing calls this
    automatically"; that has been untrue since the LIVE-13 lifespan hook landed.)

    C6 Phase 2: also passes an expected-SHAPE ledger (``build_expected_positions``) so a
    CE_ONLY / PE_ONLY position is reconciled against what it actually opened rather than
    against an implicit CE+PE assumption."""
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
            # LIVE-24 (24E): missing creds is TRANSIENT (a re-login/health restore can
            # clear it) → tagged so the auto-unblock probe can retire it.
            await mark_block(
                "Position reconciliation could not run: no registry strategyExecution creds",
                CLASS_TRANSIENT, broker=broker, execution_account_id=execution_account_id,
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
            # LIVE-24 (24E): capability/403/session fetch failure is TRANSIENT.
            await mark_block(
                f"Position reconciliation fetch failed: ob={errs['orders']} "
                f"tb={errs['fills']} pos={errs['positions']}",
                CLASS_TRANSIENT, broker=broker, execution_account_id=execution_account_id,
                source="KITE_READONLY", mode="RUNTIME")
        return {"ok": False, "error": "FETCH_FAILED", "blocked": True,
                "detail": {"ob": errs["orders"], "tb": errs["fills"],
                           "pos": errs["positions"]}}
    payloads = tc["payloads"]
    # Session-scope the broker ORDER/FILL input to match the (already session-scoped) DB
    # side (reconcile_live_state uses get_current_session_live_orders). Kite's orderbook /
    # tradebook RETAIN the prior trading day's orders over a weekend / holiday; comparing
    # those against a current-session DB that has archived them produced false
    # BROKER_ORDER_DB_MISSING / FILL_MISMATCH blocks (2026-07-17 orders still listed by Kite
    # on 07-18). POSITIONS are deliberately NOT filtered below — a genuinely open prior-day
    # net position is real exposure and must still block. Fail-open (an unparseable/empty ts
    # is kept) so a broker format change can never silently drop a real CURRENT order from
    # the safety comparison.
    raw_orders = [o for o in (payloads["orders"] or [])
                  if _broker_ts_is_today_ist(o.get("order_timestamp"))]
    raw_fills = [t for t in (payloads["fills"] or [])
                 if _broker_ts_is_today_ist(t.get("fill_timestamp")
                                            or t.get("exchange_timestamp")
                                            or t.get("order_timestamp"))]
    orders = [kite_order_to_simulated(o) for o in raw_orders]
    fills = [kite_trade_to_simulated_fill(t) for t in raw_fills]
    pdata = payloads["positions"] or {}
    net = pdata.get("net") if isinstance(pdata, dict) else (pdata or [])
    positions = [kite_position_to_simulated(p) for p in (net or [])
                 if (p.get("quantity") or 0) != 0]
    # C6 Phase 2 — shape awareness. Detect-only, best-effort: if the expected-shape
    # ledger cannot be built we pass None, which reproduces the pre-C6 report exactly
    # rather than inventing an expectation. A build failure must never break the
    # per-symbol safety comparison that already works.
    try:
        expected_positions = await build_expected_positions()
    except Exception as exc:  # noqa: BLE001 — shape detection is additive
        logger.warning("SHAPE_EXPECTATION_BUILD_ERROR | %s | %s", type(exc).__name__, exc)
        expected_positions = None
    report = await reconcile_live_state(orders, fills, positions, positions_checked=True,
                                        expected_positions=expected_positions)
    state = None
    if persist:
        state = await persist_reconciliation_state(
            report, broker=broker, execution_account_id=execution_account_id,
            source="KITE_READONLY", mode="RUNTIME")
    # LIVE-24 (24F): broker-truth recovery consumes the SAME report (detect-only recon
    # is unchanged). Gated OFF by default — no-op unless LIVE_TRUTH_RECOVERY_ENABLED.
    try:
        from app.services.execution_truth_recovery import recover_from_reconciliation
        net_positions = [{"broker_symbol": p.get("tradingsymbol") or p.get("broker_symbol"),
                          "net_qty": p.get("quantity") or p.get("net_qty"),
                          "avg_price": p.get("average_price") or p.get("avg_price")}
                         for p in (net or [])] if isinstance(net, list) else None
        recovery = await recover_from_reconciliation(
            report, broker=broker, execution_account_id=execution_account_id,
            broker_positions=net_positions, force=force_recovery)
    except Exception as exc:  # noqa: BLE001 — recovery never breaks reconciliation
        logger.warning("TRUTH_RECOVERY_WIRE_ERROR | %s", type(exc).__name__)
        recovery = {"enabled": False}
    blocked = report.overallStatus == "RECONCILIATION_REQUIRED"
    logger.info("LIVE_POSITION_RECON | overall=%s blocking=%s positions=%d",
                report.overallStatus, report.blockingReasons, len(positions))
    return {"ok": True, "overallStatus": report.overallStatus,
            "blockingReasons": report.blockingReasons, "blocked": blocked,
            "report": report.to_dict(), "state": state, "recovery": recovery}


_ADOPTABLE_MISMATCH_TYPES = frozenset({"BROKER_ORDER_DB_MISSING", "FILL_MISMATCH"})


def _actionable_mismatches(recon: dict[str, Any]) -> list[dict[str, Any]]:
    """Stage 3A — distill the reconciliation report into the operator-facing
    "why is it blocked" list: one entry per BLOCKING mismatch with the exact broker
    order id, symbol, reason and recommended action. ``adoptable`` marks an unknown
    broker order the operator can resolve per-order via the Stage 3B adopt action
    (an unknown order / orphan fill — e.g. a manual Zerodha close TradeKit never
    recorded). Pure read of the already-computed report; no logic duplicated."""
    report = (recon or {}).get("report") or {}
    out: list[dict[str, Any]] = []
    for m in report.get("mismatches", []):
        if m.get("severity") != "BLOCKING":
            continue
        out.append({
            "type": m.get("type"),
            "brokerOrderId": m.get("brokerOrderId"),
            "brokerSymbol": m.get("brokerSymbol"),
            "brokerStatus": m.get("brokerStatus"),
            "reason": m.get("reason"),
            "recommendedAction": m.get("recommendedAction"),
            "adoptable": (m.get("type") in _ADOPTABLE_MISMATCH_TYPES
                          and bool(m.get("brokerOrderId"))),
        })
    return out


async def _cancel_working_live_orders(
    *, broker: str, execution_account_id: str | None,
) -> dict[str, Any]:
    """Stage 2 (2026-07-17 S3 RC2) — cancel every one of OUR still-working
    (non-terminal) broker orders so the book settles to a known state before the
    final reconciliation. A resting exit LIMIT left open here is exactly what
    filled 9 minutes late on 2026-07-17 and re-opened the opposite position after
    the operator had manually flattened the leg. Uses the existing fully-gated
    cancel primitive (kill switch → capability → live-send → rate-limit) — no new
    broker-mutation capability. Returns {cancelled:[boid], failed:[{...}], noOrderId:[...]}.
    Any cancel FAILURE is surfaced so the caller can stay BLOCKED (fail-closed)."""
    from db.live_models import get_open_live_orders
    from app.services.live_execution_service import cancel_live_order
    working = await get_open_live_orders()
    cancelled: list[str] = []
    failed: list[dict[str, Any]] = []
    no_order_id: list[str] = []
    for o in working:
        boid = o.get("broker_order_id")
        if not boid:
            no_order_id.append(o.get("id"))
            continue
        res = await cancel_live_order(
            broker_order_id=boid, broker=broker,
            execution_account_id=execution_account_id)
        if res.get("sent"):
            cancelled.append(boid)
        else:
            failed.append({"brokerOrderId": boid, "reason": res.get("reason")})
    if cancelled or failed or no_order_id:
        logger.warning(
            "OPERATOR_RECON_CANCEL_WORKING | cancelled=%s | failed=%s | noOrderId=%s",
            cancelled, failed, no_order_id)
    return {"cancelled": cancelled, "failed": failed, "noOrderId": no_order_id}


async def operator_reconcile_and_recover(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    index: str = "NIFTY",
) -> dict[str, Any]:
    """Operator-triggered "Reconcile & Clear" — converge TradeKit state to FRESH broker
    truth after a manual Zerodha close, and unblock LIVE entries ONLY IF broker truth
    agrees. This is state convergence, NOT a "clear the blocker" button: the button never
    lifts the block — only the final reconciliation against fresh broker truth can.

    Flow — FAIL CLOSED (remain BLOCKED) at every step:
      1. Recon #1 (fresh broker fetch) + FORCED truth recovery. Recovery is DB-side only
         (marks local orphans, adopts broker orphans) — the runtime is NOT touched here.
      2. Fail closed if the broker fetch failed, or if recovery ADOPTED a broker position
         (a real position remains → BLOCKED).
      3. Runtime sync owned by the RUNNER (existing lifecycle owner): remove the resolved
         orphan trades from active_trades + flatten their strikes. Fail closed if it
         fails, or no runner is available.
      3b. Adopt loop: for every BROKER_ORDER_DB_MISSING that Recon #1 classified adoptable
         (a manual Zerodha order TradeKit never recorded — e.g. an operator-closed naked
         leg), drive the EXISTING guarded per-order adoption authority to record broker
         truth. Reuses operator_adopt_broker_order's checks verbatim; a failed/ambiguous
         adopt is skipped (never adopted, never aborts) so its symbol stays BLOCKED at the
         final recon. Never forces CLEAN.
      4. Recon #2 (fresh broker fetch). ONLY this final reconciliation may persist CLEAN
         and naturally unblock entries.

    Operator-triggered only; serialized by the shared recon lock; truth recovery is forced
    HERE only (LIVE_TRUTH_RECOVERY_ENABLED is never globally enabled). PAPER / manual-QTP,
    Emergency Stop, kill switch, arm and every submit gate are untouched."""
    async with _recon_run_lock:
        if not is_runtime_reconciliation_enabled():
            logger.warning("OPERATOR_RECON_DISABLED | %s!=true — cannot reconcile",
                           RUNTIME_ENABLED_VAR)
            return {"clean": False, "ran": False, "blocked": True,
                    "reason": f"{RUNTIME_ENABLED_VAR}_NOT_TRUE"}

        # 1. Recon #1 + forced recovery (DB-side).
        r1 = await run_position_reconciliation(
            broker=broker, execution_account_id=execution_account_id,
            persist=True, force_recovery=True)
        if not r1.get("ok"):
            logger.warning("OPERATOR_RECON_FETCH_FAILED | %s — staying BLOCKED",
                           r1.get("error"))
            return {"clean": False, "ran": True, "blocked": True,
                    "reason": f"FETCH_FAILED:{r1.get('error')}"}
        recovery = r1.get("recovery") or {}

        # 2. Adoption of a real broker position → a real position remains → fail closed.
        if int(recovery.get("broker_orphans", 0) or 0) > 0:
            logger.critical(
                "OPERATOR_RECON_BROKER_POSITION_ADOPTED | count=%s — real broker position "
                "remains; staying BLOCKED", recovery.get("broker_orphans"))
            return {"clean": False, "ran": True, "blocked": True,
                    "reason": "BROKER_POSITION_ADOPTED", "recovery": recovery}

        # 2b. Cancel our still-working broker orders (RC2) so a resting exit LIMIT
        # cannot fill late and re-open the opposite position after the operator has
        # intervened. Fail closed if any cancel is refused — a working order left
        # alive means the book is not settled and CLEAN must not be reachable.
        cancels = await _cancel_working_live_orders(
            broker=broker, execution_account_id=execution_account_id)
        if cancels["failed"]:
            logger.critical(
                "OPERATOR_RECON_CANCEL_FAILED | failed=%s — staying BLOCKED",
                cancels["failed"])
            return {"clean": False, "ran": True, "blocked": True,
                    "reason": "WORKING_ORDER_CANCEL_FAILED",
                    "cancelFailed": cancels["failed"],
                    "cancelledOrders": cancels["cancelled"], "recovery": recovery}

        # 3. Runtime sync — owned by the runner (the existing lifecycle owner).
        orphaned = set(recovery.get("orphaned_trades") or [])
        if orphaned:
            try:
                from app.runtime.registry import get_runner
                from app.strategy.types import IndexType
                runner = get_runner(IndexType(index))
            except Exception as exc:  # noqa: BLE001
                logger.warning("OPERATOR_RECON_RUNNER_LOOKUP_ERROR | %s", type(exc).__name__)
                runner = None
            if runner is None:
                logger.warning("OPERATOR_RECON_NO_RUNNER | cannot sync runtime — BLOCKED")
                return {"clean": False, "ran": True, "blocked": True,
                        "reason": "RUNTIME_SYNC_NO_RUNNER", "recovery": recovery}
            synced = await runner.resolve_orphaned_runtime_trades(orphaned)
            if not synced:
                logger.critical(
                    "OPERATOR_RECON_RUNTIME_SYNC_FAILED | trades=%s — staying BLOCKED",
                    sorted(orphaned))
                return {"clean": False, "ran": True, "blocked": True,
                        "reason": "RUNTIME_SYNC_FAILED", "recovery": recovery}

        # 3b. Adopt loop (2026-07-20) — reuse the EXISTING guarded per-order adoption
        # authority for every BROKER_ORDER_DB_MISSING that Recon #1 already classified
        # adoptable (an order the operator placed/closed MANUALLY at the broker that
        # TradeKit never recorded — the naked-leg case). Reconciliation deliberately marks
        # these "never auto-resolve", so before this loop a single Reconcile & Recover
        # click could never converge them; the operator had to click each per-order Adopt
        # button by hand. The loop simply drives that same authority for the adoptable set.
        #
        # It NEVER forces CLEAN: each adopt records broker truth (fills/exposure) and the
        # final Recon #2 below is the ONLY step that may persist a CLEAN verdict. Every
        # in-scope safety gate is preserved because we CALL the unmodified adoption impl —
        # unrelated / manual / ambiguous orders self-reject (NO_TRADE_MAPPING /
        # AMBIGUOUS_TRADE_MAPPING / ADOPT_CONFLICT_EXISTING_EXIT / not-flat) and stay
        # isolated. A failed or ambiguous adopt is SKIPPED (never aborts the whole flow):
        # the unresolved order simply remains in the final reconciliation → stays BLOCKED
        # for that symbol. Runs under the already-held _recon_run_lock via the lock-free
        # impl (the public wrapper's lock would deadlock — see _operator_adopt_broker_order_impl).
        #
        # Deduped by brokerOrderId (2026-07-20 P0): the SAME broker order can appear as
        # both a BROKER_ORDER_DB_MISSING and a FILL_MISMATCH mismatch (both adoptable) —
        # without this, the loop drove the adoption impl twice for one order in a single
        # pass, which is what turned the 260720220867610 AttributeError into two identical
        # entries in adoptSkipped. Each distinct brokerOrderId is attempted exactly once.
        adopted_orders: list[str] = []
        adopt_skipped: list[dict[str, Any]] = []
        seen_order_ids: set[str] = set()
        for m in _actionable_mismatches(r1):
            if not m.get("adoptable"):
                continue
            boid = m.get("brokerOrderId")
            if boid in seen_order_ids:
                continue
            seen_order_ids.add(boid)
            try:
                ares = await _operator_adopt_broker_order_impl(
                    broker_order_id=boid, broker=broker,
                    execution_account_id=execution_account_id, index=index)
            except Exception as exc:  # noqa: BLE001 — one bad adopt never aborts the flow
                logger.warning("OPERATOR_RECON_ADOPT_ERROR | order=%s | %s",
                               boid, type(exc).__name__)
                adopt_skipped.append({"brokerOrderId": boid,
                                      "reason": f"ERROR:{type(exc).__name__}"})
                continue
            if ares.get("adopted"):
                adopted_orders.append(boid)
            else:
                adopt_skipped.append({"brokerOrderId": boid, "reason": ares.get("reason")})
        if adopted_orders or adopt_skipped:
            logger.warning("OPERATOR_RECON_ADOPT_LOOP | adopted=%s | skipped=%s",
                           adopted_orders, adopt_skipped)

        # 3c. Rebook sweep (2026-09-02) — self-heal the accounting, don't just fix it
        # going forward. A leg adopted in an EARLIER pass (or by the per-order button)
        # left its trade terminal with a partial, single-leg P&L, and nothing would ever
        # revisit it. Recompute every current-session terminal trade whose fills now
        # prove a different number. Idempotent: a trade already correct, still active, or
        # missing an exit leg is skipped, so this is safe to run on every click.
        rebooked_trades: list[dict[str, Any]] = []
        try:
            from app.services.live_fill_bridge import rebook_terminal_trade_pnl
            from db.live_models import get_current_session_live_orders
            from app.runtime.registry import get_runner
            from app.strategy.types import IndexType
            _runner = get_runner(IndexType(index))
            seen_trades = {t for t in (str(o.get("trade_id") or "")
                                       for o in await get_current_session_live_orders()) if t}
            for tid in sorted(seen_trades):
                res = await rebook_terminal_trade_pnl(_runner, tid)
                if res.get("rebooked"):
                    rebooked_trades.append(res)
        except Exception as exc:  # noqa: BLE001 — a rebook never aborts recovery
            logger.warning("OPERATOR_RECON_REBOOK_SWEEP_ERROR | %s", type(exc).__name__)
        if rebooked_trades:
            logger.warning("OPERATOR_RECON_REBOOKED | %s",
                           [(r.get("trade_id"), r.get("oldRealizedPnl"),
                             r.get("realizedPnl")) for r in rebooked_trades])

        # 4. Recon #2 (fresh broker truth) — the ONLY step that may persist CLEAN.
        r2 = await run_position_reconciliation(
            broker=broker, execution_account_id=execution_account_id, persist=True)
        clean = bool(r2.get("ok")) and not r2.get("blocked")

        # 4b. Anything still unknown that no strategy trade could claim is, in practice,
        # the operator's own broker activity. Propose (never record) the groups that net
        # FLAT so one confirmation can finish the job; a group with net exposure is never
        # proposable and stays BLOCKED. Proposals do not affect `clean`.
        manual_proposals: list[dict[str, Any]] = []
        if not clean:
            try:
                manual_proposals = await _build_manual_roundtrip_proposals(
                    _actionable_mismatches(r2))
            except Exception as exc:  # noqa: BLE001 — proposing never breaks recovery
                logger.warning("MANUAL_PROPOSAL_ERROR | %s", type(exc).__name__)
        logger.warning(
            "OPERATOR_RECON_FINAL | clean=%s | overall=%s | blocking=%s | resolvedOrphans=%s "
            "| adoptedOrders=%s | adoptSkipped=%s",
            clean, r2.get("overallStatus"), r2.get("blockingReasons"), sorted(orphaned),
            adopted_orders, adopt_skipped)
        return {"clean": clean, "ran": True, "blocked": not clean,
                "reason": r2.get("overallStatus"),
                "blockingReasons": r2.get("blockingReasons"),
                "resolvedOrphans": sorted(orphaned), "recovery": recovery,
                "cancelledOrders": cancels["cancelled"],
                # 3b — what the adopt loop resolved / could not resolve, so the operator
                # sees exactly which manual broker orders were absorbed and which remain.
                "adoptedOrders": adopted_orders, "adoptSkipped": adopt_skipped,
                # Stage 3A — surface the exact per-order mismatches from the final
                # broker-truth reconciliation so the operator sees WHICH orders are
                # unknown/working and the recommended action (not a bare "blocked").
                "mismatches": _actionable_mismatches(r2),
                # 4b — flat, unattributable broker round-trips awaiting ONE operator
                # confirmation. Proposals only: nothing here has been recorded.
                "manualProposals": manual_proposals,
                # 3c — terminal trades whose realized P&L was recomputed from the full
                # fill set (an adopted leg the close path could no longer book).
                "rebookedTrades": rebooked_trades}


def _fetch_broker_books(fetch_orderbook: Any = None, fetch_tradebook: Any = None
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """READ-ONLY orderbook + tradebook, or (…, error). Never raises."""
    from app.adapters.zerodha_readonly import (
        get_readonly_zerodha_creds, fetch_kite_orderbook, fetch_kite_tradebook)
    creds = get_readonly_zerodha_creds()
    if not creds:
        return [], [], "NO_REGISTRY_CREDS"
    api_key, access_token = creds
    _ob = fetch_orderbook or fetch_kite_orderbook
    _tb = fetch_tradebook or fetch_kite_tradebook
    try:
        ob = _ob(api_key=api_key, access_token=access_token) or {}
        tb = _tb(api_key=api_key, access_token=access_token) or {}
    except Exception as exc:  # noqa: BLE001
        return [], [], f"FETCH_ERROR:{type(exc).__name__}"
    if not ob.get("ok") or not tb.get("ok"):
        return [], [], "FETCH_FAILED"
    return list(ob.get("data") or []), list(tb.get("data") or []), None


def _signed_qty(order: dict[str, Any]) -> int:
    q = int(order.get("filled_quantity") or 0)
    return -q if str(order.get("transaction_type") or "").upper() == "SELL" else q


async def _build_manual_roundtrip_proposals(
    mismatches: list[dict[str, Any]], *,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
) -> list[dict[str, Any]]:
    """Propose (never record) the operator's OWN broker round-trips.

    After the adopt loop, a BROKER_ORDER_DB_MISSING that no strategy trade can claim is
    almost always the operator trading by hand at the broker. Production 2026-09-02: the
    operator sold 23800CE @184.55 at 09:16:46 and bought it back @184.95 at 09:17:56 —
    a complete position that belongs to no strategy trade, so per-order adoption (which
    only ever records an EXIT leg of an existing trade) can never absorb it, and the
    button could not converge.

    A group is proposable ONLY when its unknown orders on one symbol net EXACTLY FLAT.
    That is the safety property: a naked leg nets non-zero, so it can never be proposed
    away — it stays BLOCKED for a human, exactly as before. Proposals are returned for
    operator confirmation; this function records nothing.
    """
    unknown_ids = {str(m.get("brokerOrderId")) for m in mismatches
                   if m.get("type") == "BROKER_ORDER_DB_MISSING" and m.get("brokerOrderId")}
    if not unknown_ids:
        return []
    orders, trades, err = _fetch_broker_books(fetch_orderbook, fetch_tradebook)
    if err:
        logger.warning("MANUAL_PROPOSAL_FETCH_FAILED | %s", err)
        return []

    from app.adapters.zerodha_readonly import map_kite_order_status
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for o in orders:
        if str(o.get("order_id")) not in unknown_ids:
            continue
        if map_kite_order_status(o.get("status"), o.get("filled_quantity")) != "FILLED":
            continue
        by_symbol.setdefault(str(o.get("tradingsymbol")), []).append(o)

    proposals: list[dict[str, Any]] = []
    for sym, group in sorted(by_symbol.items()):
        net = sum(_signed_qty(o) for o in group)
        legs = sorted(
            ({"brokerOrderId": str(o.get("order_id")),
              "side": str(o.get("transaction_type") or "").upper(),
              "qty": int(o.get("filled_quantity") or 0),
              "price": float(o.get("average_price") or 0.0),
              "time": str(o.get("order_timestamp") or "")} for o in group),
            key=lambda l: l["time"])
        if net != 0:
            logger.warning(
                "MANUAL_PROPOSAL_REJECTED_NOT_FLAT | symbol=%s | net=%s | orders=%s "
                "— net exposure is never proposable; stays BLOCKED", sym, net,
                [l["brokerOrderId"] for l in legs])
            continue
        # Short-first convention: money received minus money paid.
        realized = round(sum((1 if l["side"] == "SELL" else -1) * l["qty"] * l["price"]
                             for l in legs), 2)
        proposals.append({
            "brokerSymbol": sym, "net": 0, "flat": True,
            "brokerOrderIds": [l["brokerOrderId"] for l in legs],
            "legs": legs, "realizedPnl": realized,
            "direction": "SHORT" if legs and legs[0]["side"] == "SELL" else "LONG",
            "qty": max((l["qty"] for l in legs), default=0),
        })
    if proposals:
        logger.warning("MANUAL_PROPOSALS_AVAILABLE | count=%s | symbols=%s",
                       len(proposals), [p["brokerSymbol"] for p in proposals])
    return proposals


async def operator_adopt_manual_round_trip(
    *, broker_symbol: str, broker_order_ids: list[str], label: str | None = None,
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    index: str = "NIFTY", fetch_orderbook: Any = None, fetch_tradebook: Any = None,
) -> dict[str, Any]:
    """Record ONE operator-confirmed manual broker round-trip. Operator-gated.

    CLAUDE.md §11: Manual/QTP trading remains PAPER-only when originated in TradeKit. A
    LIVE manual trade may exist in TradeKit only as an adopted record of a real broker
    round-trip already executed by the operator outside TradeKit. TradeKit does not place
    manual broker orders through this reconciliation path.

    Writes a manual_trades row (execution_mode=LIVE) plus the live_orders/broker_fills
    rows that let reconciliation SEE those orders. The strategy book is never touched:
    no `trades` row, no strategy P&L, no strike state.

    FAILS CLOSED. The client's order ids are never trusted — everything is re-verified
    against fresh broker truth: every id must exist, be FILLED, be on `broker_symbol`,
    be unknown to the DB, and the group must net EXACTLY FLAT. Read-only against the
    broker; places, cancels and squares off nothing.
    """
    async with _recon_run_lock:
        return await _operator_adopt_manual_round_trip_impl(
            broker_symbol=broker_symbol, broker_order_ids=broker_order_ids, label=label,
            broker=broker, execution_account_id=execution_account_id, index=index,
            fetch_orderbook=fetch_orderbook, fetch_tradebook=fetch_tradebook)


async def _operator_adopt_manual_round_trip_impl(
    *, broker_symbol: str, broker_order_ids: list[str], label: str | None = None,
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    index: str = "NIFTY", fetch_orderbook: Any = None, fetch_tradebook: Any = None,
) -> dict[str, Any]:
    """Lock-free impl — see operator_adopt_manual_round_trip for the contract."""
    if not is_runtime_reconciliation_enabled():
        return {"adopted": False, "reason": f"{RUNTIME_ENABLED_VAR}_NOT_TRUE"}
    if not broker_symbol or not broker_order_ids:
        return {"adopted": False, "reason": "MISSING_SYMBOL_OR_ORDER_IDS"}

    orders, trades, err = _fetch_broker_books(fetch_orderbook, fetch_tradebook)
    if err:
        return {"adopted": False, "reason": err}

    from app.adapters.zerodha_readonly import map_kite_order_status
    wanted = [str(b) for b in broker_order_ids]
    by_id = {str(o.get("order_id")): o for o in orders}

    # 1. Every requested id must exist, be FILLED, and be on the named symbol.
    group: list[dict[str, Any]] = []
    for boid in wanted:
        o = by_id.get(boid)
        if o is None:
            return {"adopted": False, "reason": "ORDER_NOT_FOUND_AT_BROKER",
                    "brokerOrderId": boid}
        if map_kite_order_status(o.get("status"), o.get("filled_quantity")) != "FILLED":
            return {"adopted": False, "reason": "ORDER_NOT_FILLED", "brokerOrderId": boid}
        if str(o.get("tradingsymbol")) != str(broker_symbol):
            return {"adopted": False, "reason": "SYMBOL_MISMATCH", "brokerOrderId": boid,
                    "brokerSymbol": o.get("tradingsymbol")}
        group.append(o)

    # 2. Re-derive flatness from broker truth — never from what the client sent.
    net = sum(_signed_qty(o) for o in group)
    if net != 0:
        logger.warning("MANUAL_ADOPT_REFUSED_NOT_FLAT | symbol=%s | net=%s", broker_symbol, net)
        return {"adopted": False, "reason": "NOT_FLAT", "net": net}

    # 3. None of them may already be recorded (idempotency + no double-book).
    from db.live_models import (
        find_live_orders_by_symbol, insert_live_order, insert_broker_fill,
    )
    known = {str(r.get("broker_order_id")) for r in (await find_live_orders_by_symbol(broker_symbol))}
    already = [b for b in wanted if b in known]
    if already:
        return {"adopted": False, "reason": "ALREADY_RECORDED", "brokerOrderIds": already}

    # 4. Book the round-trip from the actual fills (never an LTP recompute).
    legs = sorted(group, key=lambda o: str(o.get("order_timestamp") or ""))
    qty = max((int(o.get("filled_quantity") or 0) for o in legs), default=0)
    sells = [o for o in legs if str(o.get("transaction_type") or "").upper() == "SELL"]
    buys = [o for o in legs if str(o.get("transaction_type") or "").upper() == "BUY"]
    if not sells or not buys:
        return {"adopted": False, "reason": "NOT_A_ROUND_TRIP"}
    realized = round(
        sum(int(o.get("filled_quantity") or 0) * float(o.get("average_price") or 0.0)
            for o in sells)
        - sum(int(o.get("filled_quantity") or 0) * float(o.get("average_price") or 0.0)
              for o in buys), 2)
    opened_short = str(legs[0].get("transaction_type") or "").upper() == "SELL"
    entry_leg, exit_leg = (sells[0], buys[0]) if opened_short else (buys[0], sells[0])

    manual_trade_id = f"MANUAL_LIVE_{broker_symbol}_{legs[0].get('order_id')}"
    # record_adopted_live_round_trip is the ONLY writer that may set execution_mode=LIVE.
    # save_manual_trade / upsert_single_leg_trade still hardcode PAPER, so a
    # TradeKit-originated manual trade cannot be LIVE by construction (CLAUDE.md §11).
    from db.manual_models import record_adopted_live_round_trip
    await record_adopted_live_round_trip({
        "manual_trade_id": manual_trade_id, "index_name": index,
        "strike_label": "MANUAL", "strike_price": 0.0,
        "direction": "SHORT" if opened_short else "LONG",
        "source": "OPERATOR_ADOPTED_MANUAL", "price_mode": "BROKER_FILL",
        "entry_price": float(entry_leg.get("average_price") or 0.0),
        "entry_time": str(entry_leg.get("order_timestamp") or ""),
        "exit_price": float(exit_leg.get("average_price") or 0.0),
        "exit_time": str(exit_leg.get("order_timestamp") or ""),
        "exit_reason": "OPERATOR_MANUAL_CLOSE",
        "lots": 0, "lot_size": 0, "qty": qty,
        "realized_pnl": realized,
        "session_date": str(entry_leg.get("order_timestamp") or "")[:10],
        "instrument_type": "SINGLE_LEG",
        "leg": "CE" if str(broker_symbol).upper().endswith("CE") else "PE",
        "symbol": broker_symbol, "price_source": "BROKER_FILL",
        "execution_broker": broker, "execution_account_id": execution_account_id,
        "execution_role": "OPERATOR_MANUAL",
        "notes": label or None,
    })

    # 5. Record the orders + fills so reconciliation can SEE them. Tagged
    #    _MANUAL_STANDALONE so strategy attribution skips them (see step 3 of
    #    _operator_adopt_broker_order_impl).
    from app.adapters.zerodha_readonly import (
        kite_order_to_simulated, kite_trade_to_simulated_fill)
    recorded: list[str] = []
    for o in legs:
        boid = str(o.get("order_id"))
        sim = kite_order_to_simulated(o)
        gid = f"MANUAL_ADOPT_{boid}"
        lo_id = await insert_live_order({
            "execution_broker": broker, "execution_account_id": execution_account_id,
            "broker_symbol": broker_symbol, "broker_order_id": boid,
            "order_side": sim.transaction_type, "transaction_type": sim.transaction_type,
            "requested_qty": sim.requested_qty, "filled_qty": sim.filled_qty,
            "avg_fill_price": sim.avg_fill_price, "status": "FILLED",
            "straddle_group_id": gid, "correlation_id": f"{gid}_MANUAL",
            "trade_id": manual_trade_id,
            "reconciliation_status": _MANUAL_STANDALONE,
            "reconciliation_reason": "OPERATOR_ADOPT_MANUAL_ROUND_TRIP",
        })
        for t in (t for t in trades if str(t.get("order_id")) == boid):
            f = kite_trade_to_simulated_fill(t)
            await insert_broker_fill({
                "trade_id": manual_trade_id, "live_order_id": lo_id,
                "execution_broker": broker, "execution_account_id": execution_account_id,
                "broker_order_id": boid, "broker_fill_id": f.broker_fill_id,
                "broker_symbol": broker_symbol, "transaction_type": f.transaction_type,
                "fill_qty": f.fill_qty, "fill_price": f.fill_price,
                "fill_time": f.fill_time, "source": "BROKER",
            })
        recorded.append(boid)

    logger.warning(
        "MANUAL_ROUND_TRIP_ADOPTED | manualTradeId=%s | symbol=%s | orders=%s | qty=%s "
        "| realizedPnl=%s | label=%s",
        manual_trade_id, broker_symbol, recorded, qty, realized, label)

    # 6. Re-reconcile — the ONLY step that may persist CLEAN.
    r = await run_position_reconciliation(
        broker=broker, execution_account_id=execution_account_id, persist=True)
    clean = bool(r.get("ok")) and not r.get("blocked")
    return {"adopted": True, "manualTradeId": manual_trade_id,
            "brokerSymbol": broker_symbol, "brokerOrderIds": recorded,
            "qty": qty, "realizedPnl": realized, "label": label,
            "clean": clean, "reason": r.get("overallStatus"),
            "blockingReasons": r.get("blockingReasons"),
            "mismatches": _actionable_mismatches(r)}


async def operator_adopt_broker_order(
    *, broker_order_id: str, broker: str = "ZERODHA",
    execution_account_id: str | None = None, index: str = "NIFTY",
    strategy_side: str | None = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    get_runner_fn: Any = None, reconcile_trade_fn: Any = None,
) -> dict[str, Any]:
    """Stage 3B (2026-07-17 RC3) — operator-gated adoption of ONE unknown broker order.

    Reconcile & Recover cannot auto-resolve a BROKER_ORDER_DB_MISSING (an order the
    operator placed MANUALLY at the broker that TradeKit never recorded) — the
    reconciler deliberately marks those "never auto-resolve". This is the explicit,
    per-order operator action: record that one FILLED broker order into the DB as an
    OPERATOR_ADOPTED_MANUAL EXIT leg, book realized P&L from the ACTUAL broker fills via
    the existing live_fill bridge (never an LTP recompute), then re-reconcile.

    FAIL CLOSED at every step. Notably, if the trade already has a REAL EXIT leg for this
    option (a tangled / phantom case like the 2026-07-17 late-filling exit that re-opened
    the opposite position), adoption REFUSES (ADOPT_CONFLICT_EXISTING_EXIT) and defers to
    the manual repair — auto-booking across a phantom round-trip would produce a wrong
    P&L. "Real" means it filled, or is still able to fill; a TERMINAL exit leg with zero
    fills closed nothing and is ignored as a superseded attempt (2026-09-02 — see the
    step-4 guard). Read-only against the broker except the DB records; never
    places/cancels/squares off. Operator-triggered only; serialized by the shared recon
    lock. Injection seams (fetch_*, get_runner_fn, reconcile_trade_fn) keep it fully
    offline in tests."""
    async with _recon_run_lock:
        return await _operator_adopt_broker_order_impl(
            broker_order_id=broker_order_id, broker=broker,
            execution_account_id=execution_account_id, index=index,
            strategy_side=strategy_side,
            fetch_orderbook=fetch_orderbook, fetch_tradebook=fetch_tradebook,
            get_runner_fn=get_runner_fn, reconcile_trade_fn=reconcile_trade_fn)


async def _operator_adopt_broker_order_impl(
    *, broker_order_id: str, broker: str = "ZERODHA",
    execution_account_id: str | None = None, index: str = "NIFTY",
    strategy_side: str | None = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    get_runner_fn: Any = None, reconcile_trade_fn: Any = None,
) -> dict[str, Any]:
    """Lock-free body of ``operator_adopt_broker_order`` — the caller MUST already hold
    ``_recon_run_lock``. Two callers do: the public wrapper above, and the adopt loop
    inside ``operator_reconcile_and_recover`` (which already holds the lock). Split out
    because ``asyncio.Lock`` is NOT reentrant: re-acquiring it from inside the recover
    flow would deadlock. Behaviour is byte-identical to the previous inline body — every
    guard (NO_TRADE_MAPPING / AMBIGUOUS / ADOPT_CONFLICT_EXISTING_EXIT / ALREADY_RECORDED /
    not-filled / not-found) is preserved exactly; nothing is reimplemented or weakened."""
    if not is_runtime_reconciliation_enabled():
        return {"adopted": False, "reason": f"{RUNTIME_ENABLED_VAR}_NOT_TRUE"}
    if not broker_order_id:
        return {"adopted": False, "reason": "MISSING_BROKER_ORDER_ID"}

    # 1. Fresh broker truth for this order + its fills (READ-ONLY).
    from app.adapters.zerodha_readonly import (
        get_readonly_zerodha_creds, fetch_kite_orderbook, fetch_kite_tradebook,
        map_kite_order_status, kite_order_to_simulated, kite_trade_to_simulated_fill,
    )
    creds = get_readonly_zerodha_creds()
    if not creds:
        return {"adopted": False, "reason": "NO_REGISTRY_CREDS"}
    api_key, access_token = creds
    _ob = fetch_orderbook or fetch_kite_orderbook
    _tb = fetch_tradebook or fetch_kite_tradebook
    try:
        ob_result = _ob(api_key=api_key, access_token=access_token) or {}
        tb_result = _tb(api_key=api_key, access_token=access_token) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("ADOPT_FETCH_FAILED | %s", type(exc).__name__)
        return {"adopted": False, "reason": "FETCH_FAILED"}
    # fetch_kite_orderbook/tradebook (real or injected) always return the reconciliation
    # contract {"ok", "data", "error"} — same as _safe_fetch in broker_capability_authority
    # and payloads["orders"]/["fills"] in run_position_reconciliation. Consuming the dict
    # itself as the orders/trades list (pre-fix behavior) iterated its KEYS as strings and
    # raised AttributeError on the first `.get()` call — the exact 2026-07-20 production
    # incident on order 260720220867610. Fail closed if either fetch reports not-ok.
    if not ob_result.get("ok") or not tb_result.get("ok"):
        logger.warning("ADOPT_FETCH_FAILED | ob_ok=%s | tb_ok=%s | ob_err=%s | tb_err=%s",
                       ob_result.get("ok"), tb_result.get("ok"),
                       ob_result.get("error"), tb_result.get("error"))
        return {"adopted": False, "reason": "FETCH_FAILED"}
    orders = ob_result.get("data") or []
    trades = tb_result.get("data") or []

    order = next((o for o in orders
                  if str(o.get("order_id")) == str(broker_order_id)), None)
    if order is None:
        return {"adopted": False, "reason": "ORDER_NOT_FOUND_AT_BROKER"}
    status = map_kite_order_status(order.get("status"), order.get("filled_quantity"))
    if status != "FILLED":
        return {"adopted": False, "reason": f"ORDER_NOT_FILLED:{status}"}
    order_fills = [t for t in trades if str(t.get("order_id")) == str(broker_order_id)]
    if not order_fills:
        return {"adopted": False, "reason": "NO_FILLS_AT_BROKER"}
    sym = order.get("tradingsymbol")

    # 2. It must be the DB-missing order (never already recorded).
    from db.live_models import (
        find_live_orders_by_symbol, get_live_orders_for_trade, insert_live_order,
        insert_broker_fill, set_live_order_trade_id, get_trade_execution_id,
    )
    existing = await find_live_orders_by_symbol(sym)
    if any(str(o.get("broker_order_id")) == str(broker_order_id) for o in existing):
        return {"adopted": False, "reason": "ALREADY_RECORDED"}

    # 3. Attribute to the single open trade holding this symbol.
    #
    # An UNLINKED same-symbol order (trade_id NULL) makes attribution unsafe, so refuse
    # (2026-08-27). The set comprehension below silently drops those rows, which can
    # leave exactly one candidate and turn an ambiguous case into a confident — and
    # wrong — mapping. That is what happened on 24300CE: three orders on the symbol, one
    # of them an entry leg whose trade_id was never written, so the two remaining rows
    # pointed at 99351c2c and the operator's MANUAL exit was attributed to it instead of
    # the trade that actually owned it. Adoption escaped only by luck — 99351c2c already
    # had a CE exit leg, so the conflict guard at step 4 refused. With no such leg it
    # would have adopted onto the wrong trade and booked someone else's P&L.
    #
    # An unlinked row means local truth is incomplete; the honest answer is to refuse and
    # let an operator resolve it, exactly as the step-4 conflict guard does.
    # A standalone manual round-trip the operator executed outside TradeKit is recorded
    # against a manual_trades id, not a strategy trade. It is legitimately on this symbol
    # and legitimately not a strategy order, so it must not participate in strategy
    # attribution — counting it would make every later adoption on the symbol ambiguous.
    existing = [o for o in existing
                if str(o.get("reconciliation_status") or "") != _MANUAL_STANDALONE]

    unlinked = [o for o in existing if not o.get("trade_id")]
    if unlinked:
        logger.warning(
            "ADOPT_REFUSED_UNLINKED_ORDER | symbol=%s | order=%s | unlinked=%s — a "
            "same-symbol order has no trade_id; attribution would be a guess",
            sym, broker_order_id,
            [o.get("broker_order_id") for o in unlinked])
        return {"adopted": False, "reason": "UNLINKED_SAME_SYMBOL_ORDER",
                "unlinkedOrders": [o.get("broker_order_id") for o in unlinked]}

    trade_ids = sorted({o.get("trade_id") for o in existing if o.get("trade_id")})
    if len(trade_ids) != 1:
        return {"adopted": False,
                "reason": "NO_TRADE_MAPPING" if not trade_ids else "AMBIGUOUS_TRADE_MAPPING",
                "candidateTrades": trade_ids}
    trade_id = trade_ids[0]

    # 4. Conflict guard — refuse a tangled/phantom leg; defer to manual repair.
    #
    # "Existing EXIT leg" means a leg that actually CLOSED something. A terminal
    # exit order with zero fills closed nothing — it is a superseded attempt, and
    # treating it as a real exit blocks adoption of the order that did the closing.
    # Production 2026-09-02: the S2 PE exit rested unfilled while the kill switch
    # engaged mid-exit, was CANCELLED at 09:18:29 with filled_qty=0, and the operator
    # closed the naked PE by hand at 09:17:56. Reconcile & Recover then refused that
    # manual close with ADOPT_CONFLICT_EXISTING_EXIT — pointing at the cancelled
    # placeholder — so the trade kept a CE-only P&L and the block could not clear.
    #
    # Anything else still refuses, unchanged: a filled or partially-filled exit is a
    # real exit, and a non-terminal one (working, UNKNOWN) may still fill, so both
    # remain conflicts. Only terminal-and-zero-fill is newly ignored.
    from app.services.live_fill_bridge import reconcile_trade
    from app.services.live_order_identity import _intent_of, _leg_of
    leg = "CE" if str(sym).upper().endswith("CE") else "PE"
    existing_orders = await get_live_orders_for_trade(trade_id)

    def _closed_something(o: dict[str, Any]) -> bool:
        """True when this exit leg is a real exit — filled, or still able to fill."""
        try:
            if float(o.get("filled_qty") or 0) > 0:
                return True
        except (TypeError, ValueError):
            return True  # unparseable qty → treat as real, fail closed
        return str(o.get("status") or "").upper() not in _SUPERSEDED_EXIT_STATES

    conflicting = [o for o in existing_orders
                   if _intent_of(o) == "EXIT" and _leg_of(o) == leg and _closed_something(o)]
    superseded = [o for o in existing_orders
                  if _intent_of(o) == "EXIT" and _leg_of(o) == leg and not _closed_something(o)]
    if conflicting:
        logger.warning("ADOPT_CONFLICT | trade=%s | leg=%s | order=%s — existing EXIT leg; "
                       "manual repair required", trade_id, leg, broker_order_id)
        return {"adopted": False, "reason": "ADOPT_CONFLICT_EXISTING_EXIT",
                "tradeId": trade_id, "leg": leg}
    if superseded:
        logger.warning(
            "ADOPT_SUPERSEDED_EXIT_IGNORED | trade=%s | leg=%s | order=%s | superseded=%s "
            "— terminal exit leg(s) with zero fills closed nothing; adoption proceeds",
            trade_id, leg, broker_order_id,
            [(o.get("broker_order_id"), o.get("status")) for o in superseded])

    # 4b. Project B3B — side attribution for the adopted leg (after all structural
    # refusals, before recording). The adopted order belongs to exactly ONE existing
    # trade (guaranteed at step 3), so that trade's direction is the authoritative
    # DB-linkage side (precedence #1). If the trade's direction is UNKNOWN (e.g. a
    # broker-truth-recovered row), we NEVER guess — the operator must pass an explicit
    # strategy_side. adopt_side is stamped onto the adopted order + fills so the
    # re-reconciliation (step 7) attributes them and clears the correct side's verdict.
    from db.live_models import get_trade_direction
    _trade_dir = (await get_trade_direction(trade_id) or "").upper()
    _op_side = (strategy_side or "").upper()
    adopt_side = _trade_dir if _trade_dir in ("SHORT", "LONG") else (
        _op_side if _op_side in ("SHORT", "LONG") else None)
    if adopt_side is None:
        logger.warning("ADOPT_SIDE_REQUIRED | trade=%s | order=%s — trade direction UNKNOWN; "
                       "operator must pass strategy_side=SHORT|LONG", trade_id, broker_order_id)
        return {"adopted": False, "reason": "ADOPT_SIDE_REQUIRED", "tradeId": trade_id,
                "detail": "trade direction is UNKNOWN; pass strategy_side=SHORT|LONG to adopt"}

    # 5. Record the adopted order + its fills (broker truth, tagged EXIT).
    execution_id = await get_trade_execution_id(trade_id)
    sim_order = kite_order_to_simulated(order)
    group_id = f"SR_ADOPT_EXIT_{leg}_{broker_order_id}"
    live_order_id = await insert_live_order({
        "execution_broker": broker, "execution_account_id": execution_account_id,
        "broker_symbol": sym, "broker_order_id": broker_order_id,
        "order_side": sim_order.transaction_type, "transaction_type": sim_order.transaction_type,
        "requested_qty": sim_order.requested_qty, "filled_qty": sim_order.filled_qty,
        "avg_fill_price": sim_order.avg_fill_price, "status": "FILLED",
        "straddle_group_id": group_id, "correlation_id": f"{group_id}_{leg}",
        "execution_id": execution_id, "trade_id": trade_id,
        "strategy_side": adopt_side,
        "reconciliation_status": "OPERATOR_ADOPTED_MANUAL",
        "reconciliation_reason": "OPERATOR_ADOPT_BROKER_ORDER",
    })
    await set_live_order_trade_id(live_order_id, trade_id)
    for t in order_fills:
        f = kite_trade_to_simulated_fill(t)
        await insert_broker_fill({
            "trade_id": trade_id, "live_order_id": live_order_id,
            "execution_broker": broker, "execution_account_id": execution_account_id,
            "broker_order_id": broker_order_id, "broker_fill_id": f.broker_fill_id,
            "broker_symbol": sym, "transaction_type": f.transaction_type,
            "fill_qty": f.fill_qty, "fill_price": f.fill_price, "fill_time": f.fill_time,
            "source": "BROKER", "execution_id": execution_id,
            "strategy_side": adopt_side,
        })
    logger.warning("ADOPT_RECORDED | trade=%s | leg=%s | order=%s | live_order=%s",
                   trade_id, leg, broker_order_id, live_order_id)

    # 6. Book P&L from fills via the existing bridge (books only when BOTH exit legs
    #    are present; otherwise records truth and waits for the other leg's adoption).
    #
    #    If the trade is no longer ACTIVE, the bridge's close path cannot run — it is
    #    gated on `trade in active_trades`. That is the common case for an adopted leg:
    #    the trade went terminal precisely BECAUSE its own exit leg failed, and the
    #    operator closed by hand afterwards. Without the rebook branch the order and its
    #    fills are recorded and the money is never recomputed, leaving a permanently
    #    partial figure (prod 2026-09-02: -243.75 booked, -445.25 provable from fills).
    booked = None
    rebooked = None
    try:
        if get_runner_fn is not None:
            runner = get_runner_fn()
        else:
            from app.runtime.registry import get_runner
            from app.strategy.types import IndexType
            runner = get_runner(IndexType(index))
        trade = next((t for t in getattr(getattr(runner, "state", None), "active_trades", [])
                      if getattr(t, "trade_id", None) == trade_id), None)
        if trade is not None:
            _rc = reconcile_trade_fn or reconcile_trade
            booked = await _rc(runner, trade)
        else:
            from app.services.live_fill_bridge import rebook_terminal_trade_pnl
            rebooked = await rebook_terminal_trade_pnl(runner, trade_id)
    except Exception as exc:  # noqa: BLE001 — booking never crashes adoption
        logger.error("ADOPT_BOOK_ERROR | trade=%s | %s", trade_id, type(exc).__name__)

    # 7. Re-reconcile against fresh broker truth (records CLEAN only if it agrees).
    r = await run_position_reconciliation(
        broker=broker, execution_account_id=execution_account_id, persist=True)
    clean = bool(r.get("ok")) and not r.get("blocked")
    logger.warning("ADOPT_FINAL | trade=%s | order=%s | clean=%s | booked=%s",
                   trade_id, broker_order_id, clean, booked)
    return {"adopted": True, "tradeId": trade_id, "leg": leg,
            "liveOrderId": live_order_id, "booked": booked,
            # Present when the trade was already terminal and its P&L was recomputed
            # from the full fill set instead (see rebook_terminal_trade_pnl).
            "rebooked": rebooked, "clean": clean,
            "reason": r.get("overallStatus"),
            "blockingReasons": r.get("blockingReasons"),
            "mismatches": _actionable_mismatches(r)}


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
