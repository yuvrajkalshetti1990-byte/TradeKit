"""
LIVE-9 — Simulated restart reconciliation (PURE REPORT, no DB mutation, no broker call).

Compares DB truth (live_orders + broker_fills) against SIMULATED broker state
(orders + fills + positions passed in as arguments) and returns a classified
ReconciliationReport. Critical disagreements become RECONCILIATION_REQUIRED.

HARD GUARANTEES:
  - No broker call: simulated broker state is supplied by the caller; this module
    makes no Kite/HTTP/order-book/trade-book/position call and imports no broker SDK.
  - Pure report (Option 1): reads the DB read-only; mutates nothing (no live_orders,
    no broker_fills, no trades, no events). No auto-close / auto-submit / square-off.
  - Not wired into StrategyRunner / Paper / Manual-QTP / routes / readiness.
  - dry-run CREATED rows (broker_order_id null) are ignored, never blocking.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

# ── Statuses that require a broker order to exist (had a broker_order_id assigned) ─
_REQUIRES_BROKER_ORDER = {"SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED"}
# Non-dry-run statuses where a missing broker_order_id is itself a defect.
_ACTIVE_NEEDS_ID = {"SUBMITTING", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED"}

BLOCKING = "BLOCKING"
WARN = "WARN"
INFO = "INFO"


def _g(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from a dict OR a dataclass/object uniformly."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


# ── Simulated broker state models (inputs; caller-supplied) ─────────────────
@dataclass
class SimulatedBrokerOrder:
    broker_order_id: str
    broker_symbol: str | None = None
    transaction_type: str | None = None
    status: str | None = None
    requested_qty: int | None = None
    filled_qty: int | None = None
    pending_qty: int | None = None
    avg_fill_price: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SimulatedBrokerFill:
    broker_order_id: str
    broker_fill_id: str
    broker_symbol: str | None = None
    transaction_type: str | None = None
    fill_qty: int | None = None
    fill_price: float | None = None
    fill_time: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SimulatedBrokerPosition:
    broker_symbol: str
    net_qty: int | None = None
    avg_price: float | None = None
    product_type: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


# ── Report models ───────────────────────────────────────────────────────────
@dataclass
class ReconciliationMismatch:
    type: str
    severity: str
    liveOrderId: str | None = None
    brokerOrderId: str | None = None
    brokerSymbol: str | None = None
    expectedQty: Any = None
    brokerQty: Any = None
    expectedStatus: str | None = None
    brokerStatus: str | None = None
    reason: str | None = None
    recommendedAction: str | None = None


@dataclass
class ReconciliationReport:
    overallStatus: str = "OK"
    checkedAt: str = ""
    dbOrdersChecked: int = 0
    dbFillsChecked: int = 0
    brokerOrdersChecked: int = 0
    brokerFillsChecked: int = 0
    brokerPositionsChecked: int = 0
    matches: list[dict[str, Any]] = field(default_factory=list)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    blockingReasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _prices_match(a: float | None, b: float | None, tol: float) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tol


async def reconcile_live_state(
    simulated_orders: list[Any] | None = None,
    simulated_fills: list[Any] | None = None,
    simulated_positions: list[Any] | None = None,
    *,
    price_tolerance: float = 0.0,
    positions_checked: bool = False,
) -> ReconciliationReport:
    """Reconcile DB live_orders/broker_fills vs SIMULATED broker state. Pure report.

    ``positions_checked`` (LIVE-7C): set True ONLY when ``simulated_positions`` is the
    REAL fetched broker position book (so an empty list means "broker reports no open
    positions"). When True, a local net position with no matching broker position is
    flagged POSITION_LOCAL_ORPHAN (BLOCKING). Default False preserves the legacy
    behaviour where ``[]`` means "positions not fetched" (the CLI's historical call),
    so no local-orphan is inferred from absent position data."""
    # LIVE-20 — reconcile TODAY's broker state against TODAY's runtime only. Prior
    # IST-session rows are history (the broker's live book owns any still-open
    # position); using all-time DB rows made yesterday's unresolved fills net to a
    # phantom position against a broker that is flat today (Rule #4 violation).
    from db.live_models import (
        get_current_session_live_orders as get_all_live_orders,
        get_current_session_broker_fills as get_all_broker_fills,
    )

    simulated_orders = simulated_orders or []
    simulated_fills = simulated_fills or []
    simulated_positions = simulated_positions or []

    db_orders = await get_all_live_orders()
    db_fills = await get_all_broker_fills()

    report = ReconciliationReport(
        checkedAt=_now_iso(),
        dbOrdersChecked=len(db_orders),
        dbFillsChecked=len(db_fills),
        brokerOrdersChecked=len(simulated_orders),
        brokerFillsChecked=len(simulated_fills),
        brokerPositionsChecked=len(simulated_positions),
    )

    # Index simulated/DB state by broker_order_id.
    sim_by_oid = {str(_g(o, "broker_order_id")): o for o in simulated_orders}
    db_fills_by_oid: dict[str, set[str]] = {}
    db_symbols: set[str] = set()
    # LIVE-7C: local position truth = signed net qty per symbol from broker_fills
    # (BUY=+qty, SELL=-qty). This is the fills-derived truth G1 reconciles.
    db_net_by_symbol: dict[str, int] = {}
    for f in db_fills:
        oid = f.get("broker_order_id")
        if oid:
            db_fills_by_oid.setdefault(str(oid), set()).add(str(f.get("broker_fill_id")))
        sym = f.get("broker_symbol")
        if sym:
            db_symbols.add(str(sym))
            txn = str(f.get("transaction_type") or f.get("side") or "").strip().upper()
            qty = int(f.get("fill_qty") or 0)
            if txn == "BUY":
                db_net_by_symbol[str(sym)] = db_net_by_symbol.get(str(sym), 0) + qty
            elif txn == "SELL":
                db_net_by_symbol[str(sym)] = db_net_by_symbol.get(str(sym), 0) - qty
    sim_fills_by_oid: dict[str, set[str]] = {}
    for f in simulated_fills:
        sim_fills_by_oid.setdefault(str(_g(f, "broker_order_id")), set()).add(
            str(_g(f, "broker_fill_id")))

    matched_oids: set[str] = set()

    def add_mismatch(m: ReconciliationMismatch) -> None:
        report.mismatches.append(asdict(m))
        if m.severity == BLOCKING and m.type not in report.blockingReasons:
            report.blockingReasons.append(m.type)

    # ── 1) DB orders → broker ────────────────────────────────────────────────
    for o in db_orders:
        lid = o.get("id")
        status = o.get("status")
        boid = o.get("broker_order_id")
        sym = o.get("broker_symbol")
        if sym:
            db_symbols.add(str(sym))

        # Dry-run CREATED with no broker id → ignore (never blocking).
        if status == "CREATED" and not boid:
            report.matches.append({"liveOrderId": lid, "type": "DRY_RUN_IGNORED"})
            continue

        if status == "UNKNOWN":
            add_mismatch(ReconciliationMismatch(
                "ORDER_UNKNOWN", BLOCKING, liveOrderId=lid, brokerOrderId=boid,
                brokerSymbol=sym, expectedStatus=status,
                reason="DB order is UNKNOWN after an ambiguous submit",
                recommendedAction="Resolve via broker orderbook query, then reconcile."))
            continue

        if not boid:
            if status in _ACTIVE_NEEDS_ID:
                add_mismatch(ReconciliationMismatch(
                    "DB_ORDER_MISSING_BROKER_ORDER_ID", BLOCKING, liveOrderId=lid,
                    brokerSymbol=sym, expectedStatus=status,
                    reason=f"Active DB order ({status}) has no broker_order_id",
                    recommendedAction="Manual: was the order ever placed? Resolve before LIVE."))
            else:
                report.matches.append({"liveOrderId": lid, "type": "NON_LIVE_IGNORED"})
            continue

        sim = sim_by_oid.get(str(boid))
        if sim is None:
            if status in _REQUIRES_BROKER_ORDER:
                add_mismatch(ReconciliationMismatch(
                    "DB_ACTIVE_BROKER_MISSING", BLOCKING, liveOrderId=lid, brokerOrderId=boid,
                    brokerSymbol=sym, expectedStatus=status,
                    reason="DB order has broker_order_id but no matching broker order",
                    recommendedAction="Manual: query broker; do NOT auto-close."))
            else:
                report.matches.append({"liveOrderId": lid, "type": "NON_LIVE_IGNORED"})
            continue

        matched_oids.add(str(boid))

        # Quantity comparison.
        db_filled = int(o.get("filled_qty") or 0)
        sim_filled = int(_g(sim, "filled_qty") or 0)
        db_req = int(o.get("requested_qty") or 0)
        sim_req = int(_g(sim, "requested_qty") or db_req)
        if db_filled != sim_filled or db_req != sim_req:
            add_mismatch(ReconciliationMismatch(
                "QTY_MISMATCH", BLOCKING, liveOrderId=lid, brokerOrderId=boid, brokerSymbol=sym,
                expectedQty=db_filled, brokerQty=sim_filled, expectedStatus=status,
                brokerStatus=_g(sim, "status"),
                reason=f"DB filled={db_filled}/req={db_req} vs broker filled={sim_filled}/req={sim_req}",
                recommendedAction="Adopt broker qty as truth after manual review."))
            continue

        # Fill set comparison (DB broker_fills vs simulated fills for this order).
        db_set = db_fills_by_oid.get(str(boid), set())
        sim_set = sim_fills_by_oid.get(str(boid), set())
        if db_set != sim_set:
            add_mismatch(ReconciliationMismatch(
                "FILL_MISMATCH", BLOCKING, liveOrderId=lid, brokerOrderId=boid, brokerSymbol=sym,
                expectedStatus=status, brokerStatus=_g(sim, "status"),
                reason=f"DB fills {sorted(db_set)} != broker fills {sorted(sim_set)}",
                recommendedAction="Adopt broker fills as truth; recompute from fill price."))
            continue

        # Avg fill price comparison.
        if not _prices_match(o.get("avg_fill_price"), _g(sim, "avg_fill_price"), price_tolerance):
            add_mismatch(ReconciliationMismatch(
                "PRICE_MISMATCH", BLOCKING, liveOrderId=lid, brokerOrderId=boid, brokerSymbol=sym,
                expectedQty=o.get("avg_fill_price"), brokerQty=_g(sim, "avg_fill_price"),
                expectedStatus=status, brokerStatus=_g(sim, "status"),
                reason="avg_fill_price differs beyond tolerance",
                recommendedAction="Adopt broker fill price; block until acknowledged."))
            continue

        # All aligned → classify by DB status.
        mtype = {
            "ACKNOWLEDGED": "MATCHED_ACKNOWLEDGED",
            "PARTIALLY_FILLED": "MATCHED_PARTIALLY_FILLED",
            "FILLED": "MATCHED_FILLED",
        }.get(status, "MATCHED")
        report.matches.append({"liveOrderId": lid, "brokerOrderId": boid, "type": mtype})

    # ── 2) Broker orders with no DB match ────────────────────────────────────
    for boid, sim in sim_by_oid.items():
        if boid not in matched_oids:
            add_mismatch(ReconciliationMismatch(
                "BROKER_ORDER_DB_MISSING", BLOCKING, brokerOrderId=boid,
                brokerSymbol=_g(sim, "broker_symbol"), brokerStatus=_g(sim, "status"),
                brokerQty=_g(sim, "filled_qty"),
                reason="Broker order exists with no matching DB live_order",
                recommendedAction="Manual: adopt into DB or flatten; never ignore a live order."))

    # ── 3) Broker fills with no DB row (orphan, incl. unmatched orders) ──────
    for f in simulated_fills:
        boid = str(_g(f, "broker_order_id"))
        fid = str(_g(f, "broker_fill_id"))
        if fid not in db_fills_by_oid.get(boid, set()):
            # Avoid double-reporting when the whole order is already FILL/QTY-flagged.
            if "FILL_MISMATCH" not in report.blockingReasons or boid in matched_oids:
                add_mismatch(ReconciliationMismatch(
                    "FILL_MISMATCH", BLOCKING, brokerOrderId=boid, brokerSymbol=_g(f, "broker_symbol"),
                    reason=f"Broker fill {fid} not present in DB broker_fills",
                    recommendedAction="Adopt broker fill as truth; recompute P&L from fill price."))
                break  # one representative orphan-fill flag is enough

    # ── 4) Position reconciliation (LIVE-7C net-qty / sign matrix) ───────────
    # Compare each broker net position against the local fills-derived net per
    # symbol. Severity per the PositionReconciliationAdapter model, with one
    # deliberate strengthening: a broker position whose symbol has NO DB
    # ownership at all stays BLOCKING (a true orphan / unmanaged exposure — never
    # downgraded to a warning).
    broker_pos_symbols: set[str] = set()
    for p in simulated_positions:
        psym = str(_g(p, "broker_symbol"))
        broker_pos_symbols.add(psym)
        broker_net = int(_g(p, "net_qty") or 0)
        if broker_net == 0:
            continue  # flat broker position — nothing to reconcile
        local_net = int(db_net_by_symbol.get(psym, 0))
        if psym not in db_symbols:
            add_mismatch(ReconciliationMismatch(
                "BROKER_POSITION_DB_MISSING", BLOCKING, brokerSymbol=psym,
                brokerQty=broker_net,
                reason="Broker position exists with no matching DB order/fill ownership",
                recommendedAction="Manual: adopt or flatten; never ignore a live position."))
            continue
        if local_net == 0:
            add_mismatch(ReconciliationMismatch(
                "POSITION_BROKER_ORPHAN", WARN, brokerSymbol=psym,
                expectedQty=0, brokerQty=broker_net,
                reason="Broker shows a net position but local fills net to flat",
                recommendedAction="Operator ack: adopt broker position or flatten."))
            continue
        if (local_net > 0) != (broker_net > 0):
            add_mismatch(ReconciliationMismatch(
                "POSITION_SIGN_MISMATCH", BLOCKING, brokerSymbol=psym,
                expectedQty=local_net, brokerQty=broker_net,
                reason=f"Local net {local_net} and broker net {broker_net} have opposite sign",
                recommendedAction="Manual: adopt broker truth after review; never auto-resolve."))
            continue
        if abs(local_net) != abs(broker_net):
            add_mismatch(ReconciliationMismatch(
                "POSITION_QTY_MISMATCH", WARN, brokerSymbol=psym,
                expectedQty=local_net, brokerQty=broker_net,
                reason=f"Local net {local_net} vs broker net {broker_net} (same sign, magnitude differs)",
                recommendedAction="Operator ack: adopt broker qty as truth."))
            continue
        report.matches.append({"brokerSymbol": psym, "type": "MATCHED_POSITION",
                               "netQty": broker_net})

    # ── 4b) Local net positions with no matching broker position (orphan-local) ─
    # Only meaningful when positions were actually fetched (positions_checked):
    # an empty/partial position book otherwise must not be read as "broker flat".
    if positions_checked:
        for psym, local_net in db_net_by_symbol.items():
            if local_net != 0 and psym not in broker_pos_symbols:
                add_mismatch(ReconciliationMismatch(
                    "POSITION_LOCAL_ORPHAN", BLOCKING, brokerSymbol=psym,
                    expectedQty=local_net, brokerQty=0,
                    reason="Local fills net to a position but broker reports no position",
                    recommendedAction="Manual: query broker; do NOT auto-close. Resolve before LIVE."))

    # ── Overall status ───────────────────────────────────────────────────────
    if report.blockingReasons:
        report.overallStatus = "RECONCILIATION_REQUIRED"
    elif any(m["severity"] == WARN for m in report.mismatches):
        report.overallStatus = "WARN"
    else:
        report.overallStatus = "OK"
    return report


# ════════════════════════════════════════════════════════════════════════════
# LIVE-9B — Persisted reconciliation-blocking state
# ════════════════════════════════════════════════════════════════════════════
# Persists a small per-broker/account verdict so a FUTURE LIVE entry gate can ask
# "is LIVE blocked by reconciliation?" without re-running a full report. Read-only
# w.r.t. trading: it never places/cancels/squares-off and is NOT wired into the
# StrategyRunner in this phase.

# Status values
RECON_CLEAN = "CLEAN"
RECON_REQUIRED = "RECONCILIATION_REQUIRED"
RECON_BLOCKING_MISMATCH = "BLOCKING_MISMATCH"
RECON_MANUAL_REQUIRED = "MANUAL_INTERVENTION_REQUIRED"

# Any of these blocks future LIVE entries.
_BLOCKING_RECON_STATES = {RECON_REQUIRED, RECON_BLOCKING_MISMATCH, RECON_MANUAL_REQUIRED}


def _report_to_block_status(report: "ReconciliationReport") -> str:
    if report.overallStatus == "RECONCILIATION_REQUIRED":
        return RECON_REQUIRED
    # OK and WARN are both non-blocking for LIVE entry.
    return RECON_CLEAN


async def persist_reconciliation_state(
    report: "ReconciliationReport",
    *,
    broker: str = "ZERODHA",
    execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER",
    mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Map a LIVE-9 report → blocking status and persist it. Returns the stored state.
    Never auto-closes / auto-corrects / squares-off."""
    from db.live_models import save_reconciliation_state

    status = _report_to_block_status(report)
    state = {
        "broker": broker,
        "execution_account_id": execution_account_id,
        "status": status,
        "blocking_reasons": list(report.blockingReasons),
        "reason": report.overallStatus,
        "source": source,
        "mode": mode,
        "checked_at": report.checkedAt,
    }
    await save_reconciliation_state(state)
    return state


async def mark_manual_intervention_required(
    reason: str, *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER", mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Explicitly flag MANUAL_INTERVENTION_REQUIRED (blocks LIVE entries)."""
    from db.live_models import save_reconciliation_state
    state = {
        "broker": broker, "execution_account_id": execution_account_id,
        "status": RECON_MANUAL_REQUIRED, "blocking_reasons": [RECON_MANUAL_REQUIRED],
        "reason": reason, "source": source, "mode": mode, "checked_at": _now_iso(),
    }
    await save_reconciliation_state(state)
    return state


async def mark_reconciliation_clean(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER", mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Explicitly clear the blocking state (unblocks LIVE entries)."""
    from db.live_models import save_reconciliation_state
    state = {
        "broker": broker, "execution_account_id": execution_account_id,
        "status": RECON_CLEAN, "blocking_reasons": [], "reason": "CLEAN",
        "source": source, "mode": mode, "checked_at": _now_iso(),
    }
    await save_reconciliation_state(state)
    return state


async def get_reconciliation_state(
    broker: str = "ZERODHA", execution_account_id: str | None = None
) -> dict[str, Any] | None:
    from db.live_models import load_reconciliation_state
    return await load_reconciliation_state(broker, execution_account_id)


def _recon_is_same_ist_session(checked_at_iso: str | None) -> bool:
    """Session-based freshness (LIVE-7C): a reconciliation verdict is fresh only if
    it was recorded on the CURRENT IST trading date. ``checked_at`` is stored as a
    UTC ISO string; its IST calendar date must equal now's IST date. Missing or
    unparseable → NOT fresh (caller fails closed)."""
    if not checked_at_iso:
        return False
    try:
        from zoneinfo import ZoneInfo
        ist = ZoneInfo("Asia/Kolkata")
        dt = datetime.fromisoformat(checked_at_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ist).date() == datetime.now(ist).date()
    except Exception:
        return False


async def is_live_entry_blocked_by_reconciliation(
    broker: str = "ZERODHA", execution_account_id: str | None = None
) -> bool:
    """Read-only FAIL-CLOSED gate for FUTURE LIVE entries (LIVE-7C hardened).

    Truth table:
      no row (NOT_RUN / MISSING)            → BLOCK
      stale row (not current IST session)   → BLOCK
      RECONCILIATION_REQUIRED               → BLOCK
      BLOCKING_MISMATCH                     → BLOCK
      MANUAL_INTERVENTION_REQUIRED          → BLOCK
      fresh CLEAN                           → ALLOW

    Only a CLEAN verdict recorded in the current IST session unblocks. Makes no
    broker call and does not touch the StrategyRunner."""
    state = await get_reconciliation_state(broker, execution_account_id)
    if state is None:
        return True  # NOT_RUN / MISSING — never assume safe
    if state.get("status") != RECON_CLEAN:
        return True  # REQUIRED / MANUAL / BLOCKING_MISMATCH / unknown → block
    if not _recon_is_same_ist_session(state.get("checked_at")):
        return True  # stale CLEAN from a prior session → block
    return False  # fresh CLEAN → allow
