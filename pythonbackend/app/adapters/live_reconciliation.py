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
# Terminal broker statuses. A terminal order that filled NOTHING moved no quantity and
# therefore carries ZERO position information — it must never block reconciliation
# (2026-08-25: one manually-placed, CANCELLED, zero-fill SL order blocked LIVE entries
# indefinitely; the adopt path correctly refuses to adopt an unfilled order, so the
# block could never clear by any operator action). Terminal orders that DID fill are
# reconciled normally on their actual filled quantity — nothing about that changes.
_TERMINAL_STATUSES = {"REJECTED", "CANCELLED", "EXPIRED"}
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
    # Project B2 — per-side attribution of the BLOCKING reasons above (additive; every
    # field above is unchanged). Populated by reconcile_live_state from the DB
    # strategy_side linkage. An orphan with no DB linkage is counted against BOTH sides
    # (fail-closed). Empty lists = that side is CLEAN. Detection-only — nothing here gates.
    perSideBlockingReasons: dict[str, list[str]] = field(
        default_factory=lambda: {"SHORT": [], "LONG": []})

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


def _fmt_legs(legs: dict[str, Any] | None) -> str:
    """Render a {leg: qty} map for the expectedQty/brokerQty report fields.

    A compact string, not the raw dict: these values land in
    live_reconciliation_events.expected_qty / broker_qty (declared INTEGER) and in the
    API payload, so a dict would be a type surprise in both. "-" = flat/none."""
    if not legs:
        return "-"
    return " ".join(f"{leg}={'?' if legs[leg] is None else int(legs[leg])}"
                    for leg in sorted(legs))


# ════════════════════════════════════════════════════════════════════════════
# Project B3 — authoritative strategy-side resolver (precedence hierarchy)
# ════════════════════════════════════════════════════════════════════════════
# The SINGLE place that attributes a piece of broker truth (an order / fill /
# position surfaced as a reconciliation mismatch, or a broker order presented for
# adoption) to a strategy side. Precedence, highest → lowest:
#
#   1. DB_ORDER_LINKAGE    broker_order_id → live_orders.strategy_side
#                          Strongest: a concrete order WE placed, side written at
#                          creation (B1). One order has exactly one side.
#   2. PERSISTED_FILL_SIDE broker_order_id → broker_fills.strategy_side (B1)
#                          Used when no live_orders row links the id but the fill row
#                          itself carries the side we stamped.
#   3. SYMBOL_OWNERSHIP    broker_symbol → the side that owns that symbol in today's
#                          DB rows — ONLY when the owner is unambiguous (exactly one
#                          side). An ambiguous symbol (owned by both, reachable only via
#                          manual overlap) is NOT attributed by symbol; it falls through.
#   4. ORPHAN_FAILCLOSED   no evidence at any level → BOTH sides {SHORT, LONG}.
#
# NON-OVERRIDE GUARANTEE (structural): resolve_strategy_side evaluates the sources in
# precedence order and RETURNS at the first one that yields any attribution. A lower-
# precedence source is consulted ONLY when every higher source is empty, so it can never
# override, narrow, or contradict a higher-precedence attribution. The returned source
# tag makes every attribution auditable.
SIDE_SRC_DB_ORDER = "DB_ORDER_LINKAGE"
SIDE_SRC_PERSISTED_FILL = "PERSISTED_FILL_SIDE"
SIDE_SRC_SYMBOL = "SYMBOL_OWNERSHIP"
SIDE_SRC_ORPHAN = "ORPHAN_FAILCLOSED"


def build_side_attribution_index(
    db_orders: list[dict[str, Any]], db_fills: list[dict[str, Any]]
) -> tuple[dict[str, str], dict[str, set[str]], dict[str, set[str]]]:
    """Build the three precedence indexes consumed by resolve_strategy_side:
    (order_side_by_oid, fill_side_by_oid, symbol_owners). Only rows that actually carry
    a strategy_side contribute — a NULL side never manufactures attribution."""
    order_side_by_oid: dict[str, str] = {}
    for o in db_orders:
        oid = o.get("broker_order_id")
        sd = o.get("strategy_side")
        if oid and sd:
            order_side_by_oid[str(oid)] = str(sd).upper()
    fill_side_by_oid: dict[str, set[str]] = {}
    for f in db_fills:
        oid = f.get("broker_order_id")
        sd = f.get("strategy_side")
        if oid and sd:
            fill_side_by_oid.setdefault(str(oid), set()).add(str(sd).upper())
    symbol_owners: dict[str, set[str]] = {}
    for row in (*db_orders, *db_fills):
        sym = row.get("broker_symbol")
        sd = row.get("strategy_side")
        if sym and sd:
            symbol_owners.setdefault(str(sym), set()).add(str(sd).upper())
    return order_side_by_oid, fill_side_by_oid, symbol_owners


def resolve_strategy_side(
    *,
    broker_order_id: Any = None,
    broker_symbol: Any = None,
    order_side_by_oid: dict[str, str],
    fill_side_by_oid: dict[str, set[str]],
    symbol_owners: dict[str, set[str]],
) -> tuple[set[str], str]:
    """Authoritative resolver. Returns (sides, source) per the precedence hierarchy
    documented above. The return-at-first-hit control flow IS the non-override
    guarantee: higher-precedence evidence short-circuits before any lower source is
    even consulted."""
    boid = str(broker_order_id) if broker_order_id is not None else None
    # 1. DB order linkage (highest)
    if boid and boid in order_side_by_oid:
        return {order_side_by_oid[boid]}, SIDE_SRC_DB_ORDER
    # 2. persisted fill strategy_side
    if boid and fill_side_by_oid.get(boid):
        return set(fill_side_by_oid[boid]), SIDE_SRC_PERSISTED_FILL
    # 3. symbol ownership — only when unambiguous (single owner)
    sym = str(broker_symbol) if broker_symbol is not None else None
    if sym and len(symbol_owners.get(sym, ())) == 1:
        return set(symbol_owners[sym]), SIDE_SRC_SYMBOL
    # 4. orphan → both sides (fail-closed, lowest)
    return {"SHORT", "LONG"}, SIDE_SRC_ORPHAN


async def reconcile_live_state(
    simulated_orders: list[Any] | None = None,
    simulated_fills: list[Any] | None = None,
    simulated_positions: list[Any] | None = None,
    *,
    price_tolerance: float = 0.0,
    positions_checked: bool = False,
    expected_positions: list[Any] | None = None,
) -> ReconciliationReport:
    """Reconcile DB live_orders/broker_fills vs SIMULATED broker state. Pure report.

    ``positions_checked`` (LIVE-7C): set True ONLY when ``simulated_positions`` is the
    REAL fetched broker position book (so an empty list means "broker reports no open
    positions"). When True, a local net position with no matching broker position is
    flagged POSITION_LOCAL_ORPHAN (BLOCKING). Default False preserves the legacy
    behaviour where ``[]`` means "positions not fetched" (the CLI's historical call),
    so no local-orphan is inferred from absent position data.

    ``expected_positions`` (C6 Phase 2): a list of
    ``app.strategy.position_shape.ExpectedPosition`` — what each OPEN strategy trade
    should be holding, derived from ``trades.option_type`` + broker-fill truth. When
    supplied, §4c below additionally answers "is the broker holding the SHAPE this
    trade opened?", which the per-symbol matrix structurally cannot (it compares fills
    to positions, and a leg that was never opened has no fills to disagree with).
    Needed for CE_ONLY / PE_ONLY. **Default None reproduces the pre-C6 report
    byte-for-byte** — that is the regression gate, and every existing caller relies on
    it. DETECT ONLY: no adoption, no repair, no gating decision here."""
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
            # Terminal + zero fill -> no position implication, never blocking. This is
            # the ONLY exemption: a terminal order that filled any quantity, and every
            # non-terminal order, still blocks exactly as before.
            if (str(_g(sim, "status") or "").upper() in _TERMINAL_STATUSES
                    and int(_g(sim, "filled_qty") or 0) == 0):
                report.matches.append({"brokerOrderId": boid,
                                       "type": "TERMINAL_ZERO_FILL_IGNORED"})
                continue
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

    # ── 4c) Position-SHAPE reconciliation (C6 Phase 2 — additive, opt-in) ────
    # The per-symbol matrix above answers "does the broker agree with our fills?".
    # It cannot answer "is the broker holding the shape this trade opened?", because a
    # leg that was never opened has no fills to disagree with: a CE_ONLY position and a
    # STRADDLE that silently lost its PE leg are indistinguishable to §4. That gap is
    # why single-leg LIVE is blocked (docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md).
    #
    # Expected shape comes from trades.option_type and expected quantity from
    # broker-fill truth (live_orders.filled_qty) — never from config, which is
    # leg-scoped and mutable mid-session (per-strike lots). See position_shape.py.
    #
    # DETECT ONLY. Emits into the EXISTING mismatch model, so the persisted status
    # vocabulary, the per-side attribution below and the submit gate are all unchanged.
    # expected_positions=None -> this block does not run -> report is byte-identical
    # to the pre-C6 output.
    if expected_positions:
        from app.strategy.position_shape import (
            SHAPE_CLEAN, SHAPE_QTY_MISMATCH, classify_position,
        )
        _pos_by_symbol = {str(_g(p, "broker_symbol")): int(_g(p, "net_qty") or 0)
                          for p in simulated_positions}
        for _exp in expected_positions:
            # Observed legs for THIS trade: the broker's net qty for each symbol the
            # trade actually submitted. A flat/absent leg is omitted (not zero) so
            # "broker closed this leg" classifies as MISSING, not a quantity delta.
            _observed = {
                _leg: _pos_by_symbol[_sym]
                for _leg, _sym in (getattr(_exp, "symbols", None) or {}).items()
                if _sym in _pos_by_symbol and _pos_by_symbol[_sym] != 0
            }
            _verdict = classify_position(_exp, _observed, observed_known=positions_checked)
            if _verdict.verdict == SHAPE_CLEAN:
                report.matches.append({
                    "tradeId": _exp.trade_id, "type": "MATCHED_POSITION_SHAPE",
                    "optionType": _exp.option_type, "strategySide": _exp.strategy_side})
                continue
            # Every shape defect is BLOCKING. QUANTITY_MISMATCH included: these positions
            # are strategy-owned by construction (they came from a strategy trade row), and
            # a wrong-size strategy leg means the engine's exposure model is wrong. The
            # per-symbol POSITION_QTY_MISMATCH stays WARN for symbols with no strategy
            # trade linkage — an operator's own position must not block the strategy.
            # NOTE: no new dataclass field. Adding one would append it to EVERY existing
            # mismatch dict via asdict() and break the byte-identical guarantee for the
            # expected_positions=None path, so trade_id rides in `reason`.
            _sym_for_side = next(iter((getattr(_exp, "symbols", None) or {}).values()), None)
            add_mismatch(ReconciliationMismatch(
                f"SHAPE_{_verdict.verdict}", BLOCKING,
                brokerSymbol=_sym_for_side,
                expectedQty=_fmt_legs(_verdict.expected),
                brokerQty=_fmt_legs(_verdict.observed),
                reason=(f"trade={_exp.trade_id} [{_exp.strike_label}/{_exp.strategy_side}] "
                        f"optionType={_exp.option_type}: {_verdict.detail}"),
                recommendedAction=(
                    "Manual: verify the position at the broker terminal, then adopt or "
                    "flatten. Never auto-resolve a shape defect."
                    if _verdict.verdict != SHAPE_QTY_MISMATCH else
                    "Manual: reconcile quantity against the broker; adopt broker qty as "
                    "truth after review."),
            ))

    # ── B2/B3: per-side attribution of BLOCKING mismatches (additive) ────────
    # Detection-only. Each BLOCKING mismatch is attributed to a strategy side by the
    # SINGLE authoritative resolver (resolve_strategy_side) per the documented precedence
    # hierarchy — DB order linkage > persisted fill side > symbol ownership > orphan
    # (→both, fail-closed). The resolver's return-at-first-hit control flow IS the
    # non-override guarantee. WARN mismatches are non-blocking and excluded, mirroring the
    # account-level verdict. Account-level report fields above are untouched.
    _order_idx, _fill_idx, _sym_idx = build_side_attribution_index(db_orders, db_fills)
    for _m in report.mismatches:
        if _m.get("severity") != BLOCKING:
            continue
        _sides, _ = resolve_strategy_side(
            broker_order_id=_m.get("brokerOrderId"),
            broker_symbol=_m.get("brokerSymbol"),
            order_side_by_oid=_order_idx, fill_side_by_oid=_fill_idx,
            symbol_owners=_sym_idx)
        for _s in _sides:
            if _s in report.perSideBlockingReasons and \
                    _m.get("type") not in report.perSideBlockingReasons[_s]:
                report.perSideBlockingReasons[_s].append(_m.get("type"))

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


async def _persist_side_verdicts(
    per_side_reasons: dict[str, list[str]] | None,
    *, broker: str, execution_account_id: str | None,
    source: str, mode: str, checked_at: str, overall_reason: str,
) -> None:
    """Project B2 — persist a per-side verdict row for SHORT and LONG (additive to the
    account-level row). A side is RECONCILIATION_REQUIRED iff it has any attributed
    blocking reason (an unattributable orphan is attributed to BOTH sides upstream),
    otherwise CLEAN. Detection/verdict-write only — no adoption, no gating decision.
    Best-effort: a per-side write failure must never break the account-level verdict
    that the (unchanged) submit gate consumes."""
    from db.live_models import save_reconciliation_state
    per = per_side_reasons or {}
    for side in ("SHORT", "LONG"):
        reasons = list(per.get(side, []) or [])
        side_status = RECON_REQUIRED if reasons else RECON_CLEAN
        try:
            await save_reconciliation_state({
                "broker": broker, "execution_account_id": execution_account_id,
                "strategy_side": side, "status": side_status,
                "blocking_reasons": reasons,
                "reason": overall_reason if reasons else "CLEAN",
                "source": source, "mode": mode, "checked_at": checked_at,
            })
        except Exception:  # noqa: BLE001 — per-side row is additive; never break account verdict
            pass


async def persist_reconciliation_state(
    report: "ReconciliationReport",
    *,
    broker: str = "ZERODHA",
    execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER",
    mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Map a LIVE-9 report → blocking status and persist it. Returns the stored state.
    Never auto-closes / auto-corrects / squares-off.

    Project B2: ALSO persists per-side (SHORT/LONG) verdict rows derived from the
    report's ``perSideBlockingReasons`` attribution. The account-level row (returned)
    is byte-identical to before — per-side rows are additive and never consulted by the
    current submit gate (that switch is B3, with A6 removal)."""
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
    await _persist_side_verdicts(
        getattr(report, "perSideBlockingReasons", None),
        broker=broker, execution_account_id=execution_account_id,
        source=source, mode=mode, checked_at=report.checkedAt,
        overall_reason=report.overallStatus)
    return state


async def mark_manual_intervention_required(
    reason: str, *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER", mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Explicitly flag MANUAL_INTERVENTION_REQUIRED (blocks LIVE entries).

    Project B2: an account-wide manual block cannot be attributed to a side, so it
    blocks BOTH per-side verdicts too (fail-closed) in addition to the account-level
    row."""
    from db.live_models import save_reconciliation_state
    checked_at = _now_iso()
    state = {
        "broker": broker, "execution_account_id": execution_account_id,
        "status": RECON_MANUAL_REQUIRED, "blocking_reasons": [RECON_MANUAL_REQUIRED],
        "reason": reason, "source": source, "mode": mode, "checked_at": checked_at,
    }
    await save_reconciliation_state(state)
    await _persist_side_verdicts(
        {"SHORT": [RECON_MANUAL_REQUIRED], "LONG": [RECON_MANUAL_REQUIRED]},
        broker=broker, execution_account_id=execution_account_id,
        source=source, mode=mode, checked_at=checked_at, overall_reason=reason)
    return state


async def mark_reconciliation_clean(
    *, broker: str = "ZERODHA", execution_account_id: str | None = None,
    source: str = "SIMULATED_BROKER", mode: str = "DRY_RUN_CHECK",
) -> dict[str, Any]:
    """Explicitly clear the blocking state (unblocks LIVE entries).

    Project B2: an explicit account-level CLEAN clears BOTH per-side verdicts too, so
    the per-side gate agrees with the account-level gate after an operator/auto clear."""
    from db.live_models import save_reconciliation_state
    checked_at = _now_iso()
    state = {
        "broker": broker, "execution_account_id": execution_account_id,
        "status": RECON_CLEAN, "blocking_reasons": [], "reason": "CLEAN",
        "source": source, "mode": mode, "checked_at": checked_at,
    }
    await save_reconciliation_state(state)
    await _persist_side_verdicts(
        {"SHORT": [], "LONG": []},
        broker=broker, execution_account_id=execution_account_id,
        source=source, mode=mode, checked_at=checked_at, overall_reason="CLEAN")
    return state


async def get_reconciliation_state(
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    strategy_side: str | None = None,
) -> dict[str, Any] | None:
    """Load the persisted verdict. Project B2: ``strategy_side`` selects the per-side
    row; absent → the account-level row (unchanged)."""
    from db.live_models import load_reconciliation_state
    return await load_reconciliation_state(broker, execution_account_id, strategy_side)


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
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    strategy_side: str | None = None,
) -> bool:
    """Read-only FAIL-CLOSED gate for FUTURE LIVE entries (LIVE-7C hardened).

    Truth table (identical for account-level and per-side):
      no row (NOT_RUN / MISSING)            → BLOCK
      stale row (not current IST session)   → BLOCK
      RECONCILIATION_REQUIRED               → BLOCK
      BLOCKING_MISMATCH                     → BLOCK
      MANUAL_INTERVENTION_REQUIRED          → BLOCK
      fresh CLEAN                           → ALLOW

    Only a CLEAN verdict recorded in the current IST session unblocks. Makes no
    broker call and does not touch the StrategyRunner.

    Project B2 — ``strategy_side``:
      * None (default)     → reads the account-level row. BYTE-IDENTICAL to before;
                             this is what the current production submit gate + readiness
                             pass, so single-side behavior is unchanged.
      * "SHORT" / "LONG"   → reads that side's per-side row. FAIL-CLOSED legacy-migration
                             rule falls out of the same table: a legacy account-only row
                             has NO per-side row → get_reconciliation_state returns None
                             → BLOCK. So a pre-B2 (or account-only) verdict blocks BOTH
                             sides until the first per-side verdict is written.
    The per-side path is not yet consulted by any production gate — B3 wires it when the
    A6 fence is removed."""
    state = await get_reconciliation_state(broker, execution_account_id, strategy_side)
    if state is None:
        return True  # NOT_RUN / MISSING (incl. legacy account-only row for a side) — block
    if state.get("status") != RECON_CLEAN:
        return True  # REQUIRED / MANUAL / BLOCKING_MISMATCH / unknown → block
    if not _recon_is_same_ist_session(state.get("checked_at")):
        return True  # stale CLEAN from a prior session → block
    return False  # fresh CLEAN → allow
