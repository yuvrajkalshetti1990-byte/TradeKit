"""LIVE-13 — Fill → strategy-trade → P&L bridge.

The execution path creates a strategy ``trades`` row at entry ACK and the broker's
real fills arrive asynchronously (ingested into ``broker_fills`` by the order poller).
This module is the ONLY place that turns confirmed fills into strategy-position truth:

  * ENTRY confirmation — when BOTH entry legs are FILLED, set the trade's entry price
    to the combined broker fill average (never the LTP estimate used at ACK time), and
    re-anchor the RUNTIME risk price (``strike.ep`` / ``strike.epLong``) onto that same
    fill so exit_engine's SL/target/TSL measure the price actually paid.
  * EXIT booking      — when BOTH exit legs are FILLED, compute realized P&L from the
    actual entry vs exit fills (``live_fill_pnl.compute_gross_pnl``), book it into
    ``trade.realized_pnl`` + ``strike.banked`` + ``record_trade_exit``, and clear
    ``strike.current_trade_id``.

``broker_fills`` is the sole source of fill qty/price — the LTP-based ``close_trade``
formula is NOT used for LIVE. Entry vs exit legs are distinguished by the
``straddle_group_id`` ("…_ENTRY_…" / "…_EXIT_…"); CE/PE legs by the ``correlation_id``
suffix. Idempotent: a trade is booked at most once (``record_trade_exit`` removes it
from ``active_trades``). Read-only against the broker — fills are already in the DB.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")


# _leg_of/_intent_of moved to the live_order_identity leaf (issue #87 — drops
# the cross-module SCC edge). Re-imported so existing references keep working.
from app.services.live_order_identity import _intent_of, _leg_of  # noqa: E402,F401


async def _all_filled(orders: list[dict[str, Any]]) -> tuple[bool, dict[str, dict[str, Any]]]:
    """(both legs FILLED?, {leg: fill_summary}). Status derived from broker_fills."""
    from app.services.live_fill_pnl import live_order_fill_summary
    summaries: dict[str, dict[str, Any]] = {}
    for o in orders:
        summaries[_leg_of(o)] = await live_order_fill_summary(o["id"])
    ok = bool(summaries) and all(s.get("status") == "FILLED" for s in summaries.values())
    return ok, summaries


def _strike_for(runner: Any, trade: Any):
    try:
        from app.strategy.types import StrikeLabel
        return runner.strikes.get(StrikeLabel(trade.strike_label))
    except Exception:
        return None


def _reanchor_risk_price(runner: Any, trade: Any, old_ep: float | None,
                         new_ep: float) -> str | None:
    """Re-anchor the runtime risk price onto the confirmed broker fill.

    ``entry_coordinator`` seeds ``strike.ep`` / ``strike.epLong`` from the
    decision-time LTP BEFORE the adapter is awaited, so every fixed-SL, fixed-target
    and TSL threshold in ``exit_engine`` measures a price that was never paid. The
    broker fill is the price that was paid.

    ``recovery_service`` already seeds these anchors from ``trades.entry_price`` on
    restart, so without this the live and restart paths disagree — the path
    divergence CLAUDE.md #3 warns about, and it is what hid this bug: production
    2026-09-02, S2 decided 260.65 and filled 279.55, an 18.90-point slip that armed a
    10-point SL 19 points too tight and stopped the trade out 7 seconds after entry.

    SHORT (``ep``) and LONG (``epLong`` + ``hh``) are handled symmetrically. Never
    raises; returns a log line, or None when nothing was re-anchored.
    """
    try:
        if not new_ep or old_ep is None or new_ep == old_ep:
            return None
        # A confirmation landing after the exit must never re-arm a flat strike.
        if getattr(trade, "exit_time", None) is not None:
            return None
        strike = _strike_for(runner, trade)
        if strike is None:
            return None
        # ...nor clobber the anchor of a LATER trade already open on this strike.
        if getattr(strike, "current_trade_id", None) != trade.trade_id:
            return None
        # Direction from the TRADE: strike.is_long may describe a newer position.
        direction = getattr(getattr(trade, "direction", None), "value",
                            getattr(trade, "direction", ""))
        is_long = str(direction).upper() == "LONG"

        if is_long:
            strike.epLong = new_ep
            # hh is seeded to the entry price at entry; advance it only while it is
            # still that seed — once a real high has moved it, it is price data.
            if getattr(strike, "hh", None) == old_ep:
                strike.hh = new_ep
        else:
            strike.ep = new_ep
            # SHORT's ll is seeded None and filled from the first bar low, so it is
            # never the stale anchor — leave it alone.

        # The trade-row seeds feed strike.ll / strike.hh back on restart
        # (recovery_service). Left stale they fabricate `ep - ll` profit that never
        # happened. Same rule: advance only while still the untouched seed.
        for field in ("highest_high", "lowest_low"):
            if getattr(trade, field, None) == old_ep:
                setattr(trade, field, new_ep)

        return (f"LIVE_ENTRY_ANCHOR_REPRICED | trade={trade.trade_id} | "
                f"side={'LONG' if is_long else 'SHORT'} | oldEp={old_ep} | "
                f"newEp={new_ep} | slipPoints={round(new_ep - old_ep, 2)}")
    except Exception as exc:  # noqa: BLE001 — this module never raises
        logger.warning("LIVE_ENTRY_ANCHOR_REPRICE_FAILED | trade=%s | %s",
                       getattr(trade, "trade_id", "?"), type(exc).__name__)
        return None


async def reconcile_trade(runner: Any, trade: Any) -> dict[str, Any]:
    """Reconcile one LIVE strategy trade against its broker fills. Idempotent; returns
    a small action summary. Never raises."""
    try:
        from app.strategy.types import TradeSource
        if getattr(trade, "source", None) != TradeSource.LIVE:
            return {"action": "skip", "reason": "not_live"}
    except Exception:
        return {"action": "skip", "reason": "type_error"}

    from db.live_models import get_live_orders_for_trade
    orders = await get_live_orders_for_trade(trade.trade_id)
    if not orders:
        return {"action": "skip", "reason": "no_live_orders"}

    entry = [o for o in orders if _intent_of(o) == "ENTRY"]
    # A CANCELLED exit order is superseded (e.g. by a bounded-lifecycle reprice) and must
    # not count toward "both legs filled" — only the live exit lineage per leg does.
    exits = [o for o in orders if _intent_of(o) == "EXIT"
             and str(o.get("status") or "").upper() != "CANCELLED"]
    actions: list[str] = []

    # ── ACK != ACCEPTANCE: reconcile the shape a broker rejection actually left ───
    # A leg can be ACKNOWLEDGED (which is what creates the trades row) and REJECTED by
    # the broker moments later. Production 2026-08-25: a STR entry ACKed both legs at
    # 09:30:09; Zerodha rejected the CE at 09:30:10 on insufficient margin. Only the PE
    # ever existed, yet the row still said STR — so the risk controls measured a combined
    # price never held, the exit tried to close a leg never opened, and shape
    # reconciliation blocked against a broker that was right. Correct the record to what
    # the broker actually opened, as soon as the rejection is visible.
    await _reconcile_rejected_entry_legs(runner, trade, entry, actions)

    # ── ENTRY confirmation: lock entry price to combined broker fill average ──────
    if entry and not getattr(trade, "_live_entry_confirmed", False):
        filled, summaries = await _all_filled(entry)
        if filled:
            combined = round(sum(float(s.get("avg_fill_price") or 0) for s in summaries.values()), 2)
            persisted = False
            reanchored = None
            # Captured BEFORE the overwrite — it is the decision-time anchor that
            # exit_engine is still measuring against, and the seed value that tells
            # _reanchor_risk_price which high/low fields are untouched.
            old_ep = getattr(trade, "entry_price", None)
            if combined > 0:
                trade.entry_price = combined
                # The in-memory assignment above is NOT enough: db.models.save_trade
                # writes entry_price only on INSERT — its UPDATE branch omits the
                # column, so every confirmation silently kept the provisional
                # decision-time LTP in the row. This dedicated additive UPDATE (off
                # the frozen save_trade path) makes the broker fill authoritative,
                # and does so regardless of trade status: an exit can be booked
                # before the entry fill confirms, and that trade's paid price is
                # still the fill.
                try:
                    from db.live_models import set_trade_entry_price
                    persisted = await set_trade_entry_price(trade.trade_id, combined)
                except Exception as exc:  # noqa: BLE001 — this module never raises
                    logger.warning("LIVE_ENTRY_PRICE_PERSIST_FAILED | trade=%s | %s",
                                   trade.trade_id, type(exc).__name__)
            trade._live_entry_confirmed = True
            # Persist the rest of the row under the trade's ACTUAL status. Hardcoding
            # "ACTIVE" here resurrected an already-closed row as ACTIVE when the fill
            # confirmation landed after the close — which restart rehydration would
            # then reload as a phantom open position. Keyed on exit_time, the same
            # field save_trade itself uses to decide whether to write exit columns.
            still_open = getattr(trade, "exit_time", None) is None
            # BEFORE _persist_trade: save_trade's DO UPDATE names highest_high and
            # lowest_low, so the corrected seeds land in that same write.
            if combined > 0:
                reanchored = _reanchor_risk_price(runner, trade, old_ep, combined)
            await _persist_trade(trade, status="ACTIVE" if still_open else "CLOSED")
            logger.warning(
                "LIVE_ENTRY_FILL_CONFIRMED | trade=%s | entryPrice=%s | persisted=%s | open=%s",
                trade.trade_id, combined, persisted, still_open)
            if reanchored:
                logger.warning(reanchored)
                actions.append("anchor_repriced")
            actions.append("entry_confirmed")

    # ── EXIT booking: realized P&L from actual fills, then close the trade row ─────
    if exits and trade in getattr(runner.state, "active_trades", []):
        filled, exit_summaries = await _all_filled(exits)
        if filled:
            await _book_live_close(runner, trade, entry, exits, exit_summaries)
            actions.append("exit_booked")
        else:
            # Bounded automatic exit lifecycle (layer 2): a still-working exit leg past
            # the stuck timeout is cancelled + repriced (or escalated) by ExecutionService
            # — the single execution boundary. Detection only lives here; all broker
            # mutation stays behind ExecutionService + the existing gated primitives.
            actions.extend(await _recover_stuck_exit_legs(runner, trade, exits))

    return {"action": "reconciled", "trade_id": trade.trade_id, "did": actions} if actions \
        else {"action": "noop", "trade_id": trade.trade_id}



_TERMINAL_ORDER_STATUSES = frozenset({"REJECTED", "CANCELLED", "EXPIRED"})


async def _reconcile_rejected_entry_legs(runner: Any, trade: Any,
                                         entry: list[dict[str, Any]],
                                         actions: list[str]) -> None:
    """Narrow a trade's recorded shape to the legs the broker actually opened.

    Runs only when an ENTRY leg is TERMINAL with zero fills — i.e. the broker refused
    it after acknowledging it. Never widens a shape and never invents a leg: it can only
    remove a leg that provably never existed.

      * some legs filled  -> option_type narrowed to the filled leg(s)
      * NO leg filled     -> nothing was opened; flag for reconciliation, do NOT guess
      * no rejected legs  -> no-op, byte-identical to before (the overwhelming case)

    Idempotent and fully guarded — this module must never raise."""
    try:
        if getattr(trade, "_live_shape_reconciled", False):
            return
        rejected = [o for o in entry
                    if str(o.get("status") or "").upper() in _TERMINAL_ORDER_STATUSES
                    and int(o.get("filled_qty") or 0) == 0]
        if not rejected:
            return

        filled_legs = sorted({_leg_of(o) for o in entry if int(o.get("filled_qty") or 0) > 0})
        current = getattr(getattr(trade, "option_type", None), "value",
                          getattr(trade, "option_type", None))

        if not filled_legs:
            trade._live_shape_reconciled = True   # log-once; there is no write to retry
            # Every leg refused: the trades row represents a position that does not
            # exist. Do NOT auto-close here — closing touches strike state and banked
            # P&L, and an operator-visible block is the safer failure. Reconciliation
            # will surface it; this line is the evidence.
            logger.critical(
                "LIVE_ENTRY_ALL_LEGS_REJECTED | trade=%s | shape=%s | rejected=%s | "
                "no leg filled — trades row has NO broker position | "
                "reconciliationRequired=True",
                trade.trade_id, current,
                [(_leg_of(o), o.get("broker_rejection_reason")) for o in rejected])
            actions.append("entry_all_legs_rejected")
            return

        new_shape = filled_legs[0] if len(filled_legs) == 1 else "STR"
        if new_shape == current:
            trade._live_shape_reconciled = True   # already correct; nothing to do
            return

        from db.live_models import set_trade_option_type
        persisted = await set_trade_option_type(trade.trade_id, new_shape)
        # The DB write is the contract, and in-memory state follows it — never leads.
        # Latching (or mutating memory) before a successful write would lose the
        # correction on a transient fault and leave the trade claiming a shape the
        # broker never held: the exact memory-ahead-of-DB divergence this function
        # exists to repair.
        if persisted:
            trade._live_shape_reconciled = True
            try:
                from app.strategy.types import OptionType
                trade.option_type = OptionType(new_shape)
            except Exception:  # noqa: BLE001
                pass
            strike = _strike_for(runner, trade)
            if strike is not None:
                strike.active_option_type = new_shape

        logger.critical(
            "LIVE_ENTRY_SHAPE_CORRECTED | trade=%s | %s -> %s | filledLegs=%s | "
            "rejectedLegs=%s | persisted=%s | reason=broker rejected an ACKNOWLEDGED leg",
            trade.trade_id, current, new_shape, filled_legs,
            [(_leg_of(o), o.get("broker_rejection_reason")) for o in rejected], persisted)
        actions.append("entry_shape_corrected")
    except Exception as exc:  # noqa: BLE001 — never break reconciliation
        logger.error("LIVE_ENTRY_SHAPE_RECONCILE_FAILED | trade=%s | %s",
                     getattr(trade, "trade_id", "?"), type(exc).__name__)

# Detection threshold: an exit leg non-terminal longer than this is "stuck" and handed
# to the actuator (ExecutionService). The DETECTOR owns this timeout; the actuator owns
# the reprice/cancel budget. Kept here so live_fill_bridge needs no execution_service
# import (avoids an import cycle in the LIVE-execution package).
_EXIT_LEG_STUCK_SEC = 20

# Per-live_order in-progress guard so the 4s poller cannot double-fire a stuck-leg
# recovery while a prior cancel→confirm→replace cycle (with its bounded waits) is running.
_stuck_leg_inflight: set[Any] = set()


def _order_age_sec(o: dict[str, Any]) -> float | None:
    ts = o.get("acknowledged_at") or o.get("created_at")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        return (now - dt).total_seconds()
    except Exception:  # noqa: BLE001
        return None


async def _recover_stuck_exit_legs(runner: Any, trade: Any,
                                   exits: list[dict[str, Any]]) -> list[str]:
    """For each non-terminal exit leg older than the stuck timeout, delegate the bounded
    cancel→confirm→reprice/escalate to the runner's ExecutionService — the SINGLE execution
    boundary (no new instance, no execution_service import here). Idempotent + guarded;
    never raises."""
    from app.services.live_fill_pnl import live_order_fill_summary
    svc = getattr(runner, "execution_service", None)
    if svc is None:  # no execution boundary available → detection is a no-op, never a crash
        return []
    acted: list[str] = []
    for o in exits:
        try:
            summ = await live_order_fill_summary(o["id"])
            if summ.get("status") == "FILLED":
                continue
            age = _order_age_sec(o)
            if age is None or age < _EXIT_LEG_STUCK_SEC:
                continue
            lid = o.get("id")
            if lid in _stuck_leg_inflight:
                continue
            _stuck_leg_inflight.add(lid)
            try:
                res = await svc.resolve_stuck_exit_leg(trade, o)
                acted.append(f"stuck_exit:{res.get('action')}")
            finally:
                _stuck_leg_inflight.discard(lid)
        except Exception as exc:  # noqa: BLE001 — recovery must never crash the poller
            logger.warning("STUCK_EXIT_RECOVER_ERROR | order=%s | %s",
                           o.get("id"), type(exc).__name__)
    return acted


async def rebook_terminal_trade_pnl(runner: Any, trade_id: str) -> dict[str, Any]:
    """Recompute a TERMINAL trade's realized P&L from every broker fill it now has.

    ``_book_live_close`` is the only thing that derives fill-based P&L, and it runs ONLY
    while the trade is still in ``runner.state.active_trades``. So when a manual exit leg
    is ADOPTED after the trade has already gone CLOSED/ORPHANED, the order and its fills
    are recorded and then nothing recomputes the money — the row keeps whatever partial
    figure it had when it closed.

    Production 2026-09-02, NIFTY_SHORT_c0aafb98: the engine's PE exit was cancelled
    unfilled, so the trade booked the CE leg alone (-243.75). The operator's real PE close
    was adopted later; the DB then held all four fills proving -445.25, and the row still
    said -243.75. Nothing in the system would ever have corrected it.

    Only rebooks a COMPLETE round-trip — every leg with a filled entry AND a filled exit.
    A trade still missing an exit leg is left alone (its P&L is legitimately partial and
    the position may still be open). Never touches status, lifecycle, ``active_trades`` or
    ``current_trade_id``: the trade is already terminal and stays that way. ``strike.banked``
    is corrected by the DELTA only, and only for a same-day trade, so nothing double-counts.

    Never raises. Returns {"rebooked": bool, ...}.
    """
    try:
        from db.live_models import get_live_orders_for_trade, set_trade_realized_pnl
        from app.services.live_fill_pnl import compute_gross_pnl, fills_for_order

        orders = await get_live_orders_for_trade(trade_id)
        if not orders:
            return {"rebooked": False, "reason": "NO_LIVE_ORDERS"}

        def _filled(o: dict[str, Any]) -> bool:
            try:
                return float(o.get("filled_qty") or 0) > 0
            except (TypeError, ValueError):
                return False

        entry_by_leg = {_leg_of(o): o for o in orders if _intent_of(o) == "ENTRY" and _filled(o)}
        exit_by_leg = {_leg_of(o): o for o in orders if _intent_of(o) == "EXIT" and _filled(o)}
        if not entry_by_leg:
            return {"rebooked": False, "reason": "NO_FILLED_ENTRY_LEGS"}
        missing = sorted(set(entry_by_leg) - set(exit_by_leg))
        if missing:
            # A leg with no filled exit is an OPEN leg, not a mispriced one.
            return {"rebooked": False, "reason": "INCOMPLETE_ROUND_TRIP", "openLegs": missing}

        trade = next((t for t in getattr(getattr(runner, "state", None), "active_trades", []) or []
                      if getattr(t, "trade_id", None) == trade_id), None)
        if trade is not None:
            # Still live — _book_live_close owns it; rebooking here would double-count.
            return {"rebooked": False, "reason": "TRADE_STILL_ACTIVE"}

        from db.live_models import get_trade_accounting_row
        row = await get_trade_accounting_row(trade_id)
        if not row:
            return {"rebooked": False, "reason": "TRADE_ROW_NOT_FOUND"}
        entry_side = "SELL" if str(row.get("direction") or "").upper() == "SHORT" else "BUY"

        total = 0.0
        for leg, ent_o in entry_by_leg.items():
            res = compute_gross_pnl(await fills_for_order(ent_o["id"]),
                                    await fills_for_order(exit_by_leg[leg]["id"]),
                                    entry_side=entry_side)
            total += float(res.get("gross_pnl") or 0.0)
        new_pnl = round(total, 2)
        old_pnl = round(float(row.get("realized_pnl") or 0.0), 2)
        exit_combined = round(
            sum(float(o.get("avg_fill_price") or 0.0) for o in exit_by_leg.values()), 2)

        if new_pnl == old_pnl:
            return {"rebooked": False, "reason": "ALREADY_CORRECT", "realizedPnl": new_pnl}

        persisted = await set_trade_realized_pnl(trade_id, new_pnl,
                                                 exit_combined if exit_combined > 0 else None)

        # Correct today's runtime banked by the DELTA only. A prior-day trade never
        # contributes to today's banked, so it must not be adjusted.
        banked_delta = None
        try:
            from datetime import datetime as _dt
            if str(row.get("date") or "") == _dt.now(_IST).strftime("%Y-%m-%d"):
                strike = _strike_for(runner, _S(row))
                if strike is not None:
                    lot_size = (getattr(getattr(runner, "_index_config", None), "lot_size", 0)
                                or int(row.get("lot_size") or 0) or 25)
                    lots = int(row.get("lots") or 1) or 1
                    banked_delta = (new_pnl - old_pnl) / (lots * lot_size)
                    strike.banked += banked_delta
        except Exception as exc:  # noqa: BLE001 — the DB row is the book of record
            logger.warning("ADOPT_REBOOK_BANKED_SKIPPED | trade=%s | %s",
                           trade_id, type(exc).__name__)

        logger.warning(
            "ADOPT_REBOOK_PNL | trade=%s | oldPnl=%s | newPnl=%s | exitPrice=%s | "
            "persisted=%s | bankedDelta=%s | legs=%s",
            trade_id, old_pnl, new_pnl, exit_combined, persisted, banked_delta,
            sorted(entry_by_leg))
        return {"rebooked": bool(persisted), "trade_id": trade_id,
                "oldRealizedPnl": old_pnl, "realizedPnl": new_pnl,
                "exitPrice": exit_combined, "bankedDelta": banked_delta}
    except Exception as exc:  # noqa: BLE001 — this module never raises
        logger.error("ADOPT_REBOOK_ERROR | trade=%s | %s", trade_id, type(exc).__name__)
        return {"rebooked": False, "reason": f"ERROR:{type(exc).__name__}"}


class _S:
    """Minimal strike_label carrier so _strike_for can resolve a DB row."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.strike_label = row.get("strike_label")


async def _book_live_close(runner: Any, trade: Any, entry: list[dict[str, Any]],
                           exits: list[dict[str, Any]],
                           exit_summaries: dict[str, dict[str, Any]]) -> None:
    """Close a LIVE trade using fill-based realized P&L (per-leg, summed CE+PE)."""
    from app.services.live_fill_pnl import compute_gross_pnl, fills_for_order
    from app.strategy.trade_state import record_trade_exit

    entry_by_leg = {_leg_of(o): o for o in entry}
    exit_by_leg = {_leg_of(o): o for o in exits}
    entry_side = "SELL" if getattr(trade, "is_short", not getattr(trade, "is_long", False)) else "BUY"

    total_pnl = 0.0
    for leg, exit_o in exit_by_leg.items():
        ent_o = entry_by_leg.get(leg)
        if ent_o is None:
            logger.error("LIVE_EXIT_BOOK_LEG_UNMATCHED | trade=%s | leg=%s — skipping leg P&L",
                         trade.trade_id, leg)
            continue
        ent_fills = await fills_for_order(ent_o["id"])
        ext_fills = await fills_for_order(exit_o["id"])
        try:
            res = compute_gross_pnl(ent_fills, ext_fills, entry_side=entry_side)
            total_pnl += float(res.get("gross_pnl") or 0.0)
        except Exception as exc:  # noqa: BLE001
            logger.error("LIVE_EXIT_BOOK_PNL_ERROR | trade=%s | leg=%s | %s",
                         trade.trade_id, leg, type(exc).__name__)

    exit_combined = round(sum(float(s.get("avg_fill_price") or 0) for s in exit_summaries.values()), 2)
    now = datetime.now(_IST)
    lot_size = getattr(getattr(runner, "_index_config", None), "lot_size", 0) or 25

    trade.exit_price = exit_combined
    trade.exit_time = now
    trade.exit_reason = getattr(trade, "_live_exit_reason", None) or "LIVE_EXIT"
    trade.realized_pnl = round(total_pnl, 2)
    trade.floating_pnl = 0.0

    strike = _strike_for(runner, trade)
    if strike is not None:
        strike.banked += (trade.realized_pnl or 0.0) / ((trade.lots or 1) * lot_size)

    await record_trade_exit(runner.state, trade, now.strftime("%Y-%m-%d"),
                            session_id=getattr(runner, "session_id", None))
    if strike is not None:
        strike.current_trade_id = None

    logger.warning("LIVE_EXIT_FILL_BOOKED | trade=%s | exitPrice=%s | realizedPnl=%s (from broker fills)",
                   trade.trade_id, exit_combined, trade.realized_pnl)

    # LIVE-24 (24C): POSITION_CLOSED timeline event — booked from real broker fills.
    try:
        from db.live_models import get_trade_execution_id, emit_execution_event
        execution_id = await get_trade_execution_id(trade.trade_id)
        if execution_id:
            await emit_execution_event(execution_id, "POSITION_CLOSED",
                                       {"trade_id": trade.trade_id,
                                        "exit_price": exit_combined,
                                        "realized_pnl": trade.realized_pnl})
    except Exception as exc:  # noqa: BLE001 — timeline is audit, never blocks close
        logger.warning("EXECUTION_EVENT_EMIT_FAILED | trade=%s | event=POSITION_CLOSED | %s",
                       trade.trade_id, type(exc).__name__)


async def _persist_trade(trade: Any, *, status: str) -> None:
    try:
        from db.models import save_trade
        date_str = ""
        if getattr(trade, "entry_time", None) is not None:
            try:
                date_str = trade.entry_time.strftime("%Y-%m-%d")
            except Exception:
                date_str = ""
        await save_trade(trade, status=status, date_str=date_str)
    except Exception as exc:  # noqa: BLE001
        logger.warning("LIVE_TRADE_PERSIST_FAILED | trade=%s | %s",
                       getattr(trade, "trade_id", "?"), type(exc).__name__)


async def reconcile_all_pending(runner: Any = None) -> dict[str, Any]:
    """Reconcile every LIVE trade currently tracked by the runner. Safe to call
    repeatedly (idempotent per trade). Returns counts. Never raises."""
    if runner is None:
        try:
            from app.strategy.strategy_runner import get_runner
            from app.services import automation_settings as au
            from app.strategy.types import IndexType
            idx = IndexType(str(au.load_settings().get("defaultIndex", "NIFTY")))
            runner = get_runner(idx)
        except Exception:
            runner = None
    if runner is None:
        return {"reconciled": 0, "reason": "no_runner"}

    reconciled = 0
    for trade in list(getattr(runner.state, "active_trades", [])):
        try:
            res = await reconcile_trade(runner, trade)
            if res.get("action") == "reconciled":
                reconciled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("LIVE_RECONCILE_TRADE_ERROR | trade=%s | %s",
                           getattr(trade, "trade_id", "?"), type(exc).__name__)
    return {"reconciled": reconciled}
