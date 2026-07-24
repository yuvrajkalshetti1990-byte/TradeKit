"""Reconcile & Recover — adopt loop (2026-07-20).

Incident: a LIVE straddle entry placed only the CE leg (a naked leg); the operator
manually closed it directly on the Zerodha terminal. Reconciliation then surfaced
BROKER_ORDER_DB_MISSING + FILL_MISMATCH + POSITION_LOCAL_ORPHAN and the block could
never converge with ONE "Reconcile & Recover" click — the reconciler deliberately marks
BROKER_ORDER_DB_MISSING "never auto-resolve", so the operator had to click each per-order
Adopt button by hand.

Fix: operator_reconcile_and_recover now drives the EXISTING guarded per-order adoption
authority (operator_adopt_broker_order's lock-free impl) for every adoptable
BROKER_ORDER_DB_MISSING that Recon #1 classified, then the final Recon #2 alone decides
CLEAN. No adoption logic is duplicated or weakened; unrelated / ambiguous / conflicting
orders self-reject and stay isolated + BLOCKED.

Contract proven here:
  * Positive — naked-leg manual close → adopted → exposure converges → final recon CLEAN.
  * Unrelated/manual order (no DB trade mapping) is NOT adopted (stays isolated + BLOCKED).
  * Ambiguous order (no single trade mapping) stays BLOCKED, not adopted.
  * Adoption failure (ADOPT_CONFLICT_EXISTING_EXIT) stays BLOCKED.
  * A genuinely OPEN broker position (non-adoptable mismatch type) is never force-adopted.
  * Idempotency — a second click never double-adopts (ALREADY_RECORDED guard) / no error.
  * The adopt loop NEVER forces CLEAN — only the final fresh reconciliation does.
"""
from __future__ import annotations

import types

import pytest

import app.services.live_lifecycle_runtime as llr

_SYM = "NIFTY2672124150CE"
# A FILLED manual Zerodha close order that TradeKit never recorded (the naked-leg close).
_ORDER = {"order_id": "Z9", "tradingsymbol": _SYM, "transaction_type": "BUY",
          "status": "COMPLETE", "filled_quantity": 65, "quantity": 65,
          "average_price": 236.20, "pending_quantity": 0}
_TRADE_FILL = {"order_id": "Z9", "trade_id": "F-1", "tradingsymbol": _SYM,
               "transaction_type": "BUY", "quantity": 65, "average_price": 236.20,
               "fill_timestamp": "2026-07-17 14:16:20"}


def _r1_with_adoptable(order_id="Z9", sym=_SYM, extra=None):
    """Recon #1 result: BLOCKED with a BROKER_ORDER_DB_MISSING that _actionable_mismatches
    will flag adoptable. No broker/local orphans (so runtime-sync + broker-orphan gates are
    no-ops and the flow reaches the adopt loop)."""
    ms = [{"type": "BROKER_ORDER_DB_MISSING", "severity": "BLOCKING",
           "brokerOrderId": order_id, "brokerSymbol": sym,
           "reason": "Broker order exists with no matching DB live_order",
           "recommendedAction": "Manual: adopt into DB or flatten"}]
    if extra:
        ms.extend(extra)
    return {"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
            "blockingReasons": ["BROKER_ORDER_DB_MISSING"],
            "recovery": {"broker_orphans": 0, "orphaned_trades": []},
            "report": {"mismatches": ms}}


def _clean():
    return {"ok": True, "blocked": False, "overallStatus": "OK", "blockingReasons": [],
            "report": {"mismatches": []}}


def _blocked(reasons=("BROKER_ORDER_DB_MISSING",), mismatches=None):
    return {"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
            "blockingReasons": list(reasons),
            "report": {"mismatches": mismatches or []}}


def _wire_recon(monkeypatch, sequence, *, enabled=True):
    """run_position_reconciliation returns each item of `sequence` in call order (Recon #1,
    then each adopt impl's internal re-reconcile, then the final Recon #2)."""
    seq = list(sequence)
    calls = {"n": 0, "force": []}

    async def _run(**kw):
        calls["n"] += 1
        calls["force"].append(bool(kw.get("force_recovery")))
        return seq.pop(0) if seq else _blocked()
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: enabled)
    monkeypatch.setattr(llr, "run_position_reconciliation", _run)
    return calls


def _wire_cancel(monkeypatch, *, open_orders=()):
    async def _open():
        return list(open_orders)

    async def _cancel(**kw):
        return {"sent": True, "reason": "SENT"}
    monkeypatch.setattr("db.live_models.get_open_live_orders", _open)
    monkeypatch.setattr("app.services.live_execution_service.cancel_live_order", _cancel)


def _wire_broker(monkeypatch, *, orders=(_ORDER,), trades=(_TRADE_FILL,), ok=True):
    """The impl falls back to fetch_kite_orderbook/tradebook (no injectors are passed by the
    recover loop), so patch those + creds. Real fetch_kite_orderbook/tradebook ALWAYS return
    the reconciliation contract {"ok", "data", "error"} (see _fetch() in zerodha_readonly.py) —
    this must match that shape exactly, otherwise the test masks the same production defect
    (2026-07-20, order 260720220867610: consuming the wrapped dict as the orders list itself
    iterated its keys as strings and raised AttributeError on the first `.get()` call)."""
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))
    monkeypatch.setattr("app.adapters.zerodha_readonly.fetch_kite_orderbook",
                        lambda **k: {"ok": ok, "data": list(orders), "error": None})
    monkeypatch.setattr("app.adapters.zerodha_readonly.fetch_kite_tradebook",
                        lambda **k: {"ok": ok, "data": list(trades), "error": None})


def _wire_db(monkeypatch, *, existing_by_symbol, trade_orders, recorder=None):
    inserts = recorder if recorder is not None else {"live_orders": 0, "fills": 0}
    inserts.setdefault("live_orders", 0)
    inserts.setdefault("fills", 0)

    async def _find(sym):
        return list(existing_by_symbol)

    async def _for_trade(tid):
        return list(trade_orders)

    async def _insert_lo(order):
        inserts["live_orders"] += 1
        return "LO1"

    async def _insert_fill(fill):
        inserts["fills"] += 1
        return "F1"

    async def _set_tid(lo, tid):
        return True

    async def _get_eid(tid):
        return "EID"

    async def _get_dir(tid):
        # B3B: the mapped trade's strategy side (SHORT|LONG) — DB-linkage attribution.
        return "SHORT"

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _for_trade)
    monkeypatch.setattr("db.live_models.insert_live_order", _insert_lo)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _insert_fill)
    monkeypatch.setattr("db.live_models.set_live_order_trade_id", _set_tid)
    monkeypatch.setattr("db.live_models.get_trade_execution_id", _get_eid)
    monkeypatch.setattr("db.live_models.get_trade_direction", _get_dir)
    return inserts


def _wire_runner_no_trade(monkeypatch):
    """Adopt impl step 6 looks up the runner to book P&L; return a runner with no matching
    trade so booking is skipped (booked stays None) — booking itself is covered elsewhere."""
    fake = types.SimpleNamespace(state=types.SimpleNamespace(active_trades=[]))
    monkeypatch.setattr("app.runtime.registry.get_runner", lambda idx: fake)


# ── Positive: manual naked-leg close → adopted → final recon CLEAN ────────────
@pytest.mark.asyncio
async def test_manual_naked_leg_adopted_then_clean(monkeypatch):
    # Recon #1 (adoptable), adopt impl internal recon (still blocked mid-loop), final CLEAN.
    calls = _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(), _clean()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
                   trade_orders=[{"correlation_id": "g_ENTRY_CE",
                                  "straddle_group_id": "SR_x_ENTRY_y"}])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")

    assert out["clean"] is True and out["blocked"] is False
    assert out["adoptedOrders"] == ["Z9"]
    assert out["adoptSkipped"] == []
    assert rec["live_orders"] == 1 and rec["fills"] == 1     # broker truth recorded once
    assert calls["n"] == 3                                    # r1 + adopt-internal + r2
    assert calls["force"] == [True, False, False]            # only Recon #1 forces recovery


# ── The adopt loop NEVER forces CLEAN — the final recon does ──────────────────
@pytest.mark.asyncio
async def test_adopt_loop_does_not_force_clean_final_recon_decides(monkeypatch):
    """Adoption succeeds (order recorded) but the final Recon #2 still reports BLOCKED
    (broker truth has not converged) → stays BLOCKED. Proves the loop cannot fabricate CLEAN."""
    _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(),
                              _blocked(mismatches=[{"type": "FILL_MISMATCH",
                                                    "severity": "BLOCKING",
                                                    "brokerOrderId": "Z9",
                                                    "brokerSymbol": _SYM}])])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    _wire_db(monkeypatch,
             existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
             trade_orders=[{"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"}])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == ["Z9"]        # it WAS recorded
    assert out["clean"] is False and out["blocked"] is True   # but final recon still blocks


# ── Negative: unrelated/manual order with no DB trade mapping is NOT adopted ──
@pytest.mark.asyncio
async def test_unrelated_order_not_adopted_stays_isolated_and_blocked(monkeypatch):
    _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(), _blocked()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    rec = _wire_db(monkeypatch, existing_by_symbol=[], trade_orders=[])  # no mapping
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == []
    assert out["adoptSkipped"] == [{"brokerOrderId": "Z9", "reason": "NO_TRADE_MAPPING"}]
    assert rec["live_orders"] == 0                # nothing recorded — order stays isolated
    assert out["blocked"] is True


# ── Negative: ambiguous order (>1 candidate trade) stays BLOCKED, not adopted ──
@pytest.mark.asyncio
async def test_ambiguous_order_stays_blocked(monkeypatch):
    _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(), _blocked()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "E1", "trade_id": "T1"},
                                       {"broker_order_id": "E2", "trade_id": "T2"}],
                   trade_orders=[])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == []
    assert out["adoptSkipped"] == [{"brokerOrderId": "Z9", "reason": "AMBIGUOUS_TRADE_MAPPING"}]
    assert rec["live_orders"] == 0
    assert out["blocked"] is True


# ── Negative: adoption conflict (existing EXIT leg) stays BLOCKED ─────────────
@pytest.mark.asyncio
async def test_adopt_conflict_existing_exit_stays_blocked(monkeypatch):
    _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(), _blocked()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
                   # trade already has an EXIT CE leg → tangled/phantom → refuse.
                   trade_orders=[{"correlation_id": "g_EXIT_CE",
                                  "straddle_group_id": "SR_x_EXIT_y"}])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == []
    assert out["adoptSkipped"] == [{"brokerOrderId": "Z9",
                                    "reason": "ADOPT_CONFLICT_EXISTING_EXIT"}]
    assert rec["live_orders"] == 0
    assert out["blocked"] is True


# ── Negative: a genuinely OPEN broker position is never force-adopted ─────────
@pytest.mark.asyncio
async def test_open_broker_position_not_force_adopted(monkeypatch):
    """A BROKER_POSITION_DB_MISSING (real open exposure) is NOT an adoptable mismatch type,
    so the adopt loop skips it entirely — it must never force-adopt an open position — and
    the final recon stays BLOCKED. No broker/DB adopt path is even reached."""
    r1 = {"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
          "blockingReasons": ["BROKER_POSITION_DB_MISSING"],
          "recovery": {"broker_orphans": 0, "orphaned_trades": []},
          "report": {"mismatches": [
              {"type": "BROKER_POSITION_DB_MISSING", "severity": "BLOCKING",
               "brokerSymbol": _SYM, "brokerOrderId": None,
               "reason": "Broker position exists with no matching DB order/fill ownership"}]}}
    calls = _wire_recon(monkeypatch, [r1, _blocked(reasons=["BROKER_POSITION_DB_MISSING"])])
    _wire_cancel(monkeypatch)
    # No broker/DB adopt wiring needed — the loop must not call the adoption impl at all.

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == [] and out["adoptSkipped"] == []
    assert out["clean"] is False and out["blocked"] is True
    assert calls["n"] == 2      # Recon #1 + final Recon #2 only — no per-order adopt recon


# ── Idempotency A: realistic repeat click — already clean, no adopt, no error ──
@pytest.mark.asyncio
async def test_idempotent_second_click_already_clean(monkeypatch):
    calls = _wire_recon(monkeypatch, [_clean(), _clean()])   # r1 clean → nothing to adopt
    _wire_cancel(monkeypatch)
    rec = _wire_db(monkeypatch, existing_by_symbol=[], trade_orders=[])

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is True and out["blocked"] is False
    assert out["adoptedOrders"] == [] and out["adoptSkipped"] == []
    assert rec["live_orders"] == 0
    assert calls["n"] == 2      # r1 + r2, no per-order adopt recon


# ── Idempotency B: order already recorded → guard refuses a double-adopt ──────
@pytest.mark.asyncio
async def test_idempotent_already_recorded_no_double_adopt(monkeypatch):
    """If Recon #1 still lists the order but the DB already has it (a racing double click),
    the ALREADY_RECORDED guard refuses — no second live_order/fill is inserted."""
    _wire_recon(monkeypatch, [_r1_with_adoptable(), _blocked(), _clean()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch)
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "Z9", "trade_id": "TID"}],
                   trade_orders=[])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == []
    assert out["adoptSkipped"] == [{"brokerOrderId": "Z9", "reason": "ALREADY_RECORDED"}]
    assert rec["live_orders"] == 0 and rec["fills"] == 0     # no double-adopt


# ── One bad adopt is skipped, not fatal: mixed adoptable set converges partially ──
@pytest.mark.asyncio
async def test_one_bad_adopt_skipped_flow_continues(monkeypatch):
    """Two adoptable orders: Z9 adopts cleanly, ZBAD has no trade mapping → skipped. The
    flow does not abort; the final recon decides the verdict."""
    sym_bad = "NIFTY2672124150PE"
    order_bad = {**_ORDER, "order_id": "ZBAD", "tradingsymbol": sym_bad}
    fill_bad = {**_TRADE_FILL, "order_id": "ZBAD", "tradingsymbol": sym_bad}
    r1 = _r1_with_adoptable(extra=[{"type": "BROKER_ORDER_DB_MISSING", "severity": "BLOCKING",
                                    "brokerOrderId": "ZBAD", "brokerSymbol": sym_bad,
                                    "reason": "unknown", "recommendedAction": "adopt"}])
    # r1, Z9-internal, ZBAD-internal (only if reached — ZBAD rejects before its own recon), r2.
    _wire_recon(monkeypatch, [r1, _blocked(), _blocked()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch, orders=(_ORDER, order_bad), trades=(_TRADE_FILL, fill_bad))
    _wire_runner_no_trade(monkeypatch)

    # Z9 → mapped to TID (adopts); ZBAD symbol → no mapping (skipped).
    async def _find(sym):
        if sym == _SYM:
            return [{"broker_order_id": "ENTRY1", "trade_id": "TID"}]
        return []

    async def _for_trade(tid):
        return [{"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"}]

    inserts = {"live_orders": 0, "fills": 0}

    async def _insert_lo(order):
        inserts["live_orders"] += 1
        return "LO1"

    async def _insert_fill(fill):
        inserts["fills"] += 1
        return "F1"

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _for_trade)
    monkeypatch.setattr("db.live_models.insert_live_order", _insert_lo)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _insert_fill)
    monkeypatch.setattr("db.live_models.set_live_order_trade_id",
                        lambda lo, tid: _async_true())
    monkeypatch.setattr("db.live_models.get_trade_execution_id", lambda tid: _async_val("EID"))
    monkeypatch.setattr("db.live_models.get_trade_direction", lambda tid: _async_val("SHORT"))

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == ["Z9"]
    assert out["adoptSkipped"] == [{"brokerOrderId": "ZBAD", "reason": "NO_TRADE_MAPPING"}]
    assert inserts["live_orders"] == 1               # only the good one recorded


# ── 2026-07-20 P0 regression: production incident order 260720220867610 ──────
#
# Reproduces the exact production case: reconciliation surfaces the SAME broker order
# as both BROKER_ORDER_DB_MISSING and FILL_MISMATCH (both adoptable). Uses the REAL
# fetch_kite_orderbook/fetch_kite_tradebook contract shape ({"ok","data","error"}) via
# _wire_broker — NOT a stubbed-out operator_adopt_broker_order — so this test exercises
# the actual _operator_adopt_broker_order_impl fetch-unwrap path that crashed with
# AttributeError in production, plus the dedup fix in the adopt loop itself.
_PROD_ORDER_ID = "260720220867610"


def _r1_duplicate_findings_same_order(order_id=_PROD_ORDER_ID, sym=_SYM):
    """The exact production shape: one broker order surfaced via BOTH mismatch types."""
    ms = [
        {"type": "BROKER_ORDER_DB_MISSING", "severity": "BLOCKING",
         "brokerOrderId": order_id, "brokerSymbol": sym,
         "reason": "Broker order exists with no matching DB live_order",
         "recommendedAction": "Manual: adopt into DB or flatten"},
        {"type": "FILL_MISMATCH", "severity": "BLOCKING",
         "brokerOrderId": order_id, "brokerSymbol": sym,
         "reason": "Broker fill exists with no matching DB fill",
         "recommendedAction": "Adopt broker fill as truth"},
    ]
    return {"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
            "blockingReasons": ["BROKER_ORDER_DB_MISSING", "FILL_MISMATCH"],
            "recovery": {"broker_orphans": 0, "orphaned_trades": []},
            "report": {"mismatches": ms}}


@pytest.mark.asyncio
async def test_prod_incident_duplicate_finding_same_order_adopted_exactly_once(monkeypatch):
    """The 2026-07-20 production shape (order 260720220867610, BROKER_ORDER_DB_MISSING +
    FILL_MISMATCH for the SAME order) is adopted exactly once — proves the dedup fix.
    Before the fix this called _operator_adopt_broker_order_impl twice for one order;
    now the second occurrence is skipped by the seen-order-id guard before any fetch."""
    order = {**_ORDER, "order_id": _PROD_ORDER_ID}
    fill = {**_TRADE_FILL, "order_id": _PROD_ORDER_ID}
    r1 = _r1_duplicate_findings_same_order()
    calls = _wire_recon(monkeypatch, [r1, _blocked(), _clean()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch, orders=(order,), trades=(fill,))
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
                   trade_orders=[{"correlation_id": "g_ENTRY_CE",
                                  "straddle_group_id": "SR_x_ENTRY_y"}])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")

    # Adopted exactly once, not twice — the core dedup proof.
    assert out["adoptedOrders"] == [_PROD_ORDER_ID]
    assert out["adoptSkipped"] == []
    assert rec["live_orders"] == 1 and rec["fills"] == 1   # one insert, not two
    assert out["clean"] is True and out["blocked"] is False
    # r1 + ONE adopt-internal recon + final r2 — proves the impl ran once, not twice.
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_prod_attributeerror_fixed_real_impl_no_longer_crashes(monkeypatch):
    """Direct proof the production AttributeError is fixed: calls the REAL
    _operator_adopt_broker_order_impl (not operator_reconcile_and_recover, not a stub)
    with fetch_orderbook/fetch_tradebook returning the real wrapped contract shape
    {"ok","data","error"} — the exact shape fetch_kite_orderbook/tradebook always return.
    Before the fix, consuming that dict directly as the orders/trades list iterated its
    keys as strings and raised AttributeError on the first `.get()` call. This must now
    resolve to a normal ORDER_NOT_FOUND_AT_BROKER / adopted outcome, never an exception."""
    from app.services.live_lifecycle_runtime import _operator_adopt_broker_order_impl

    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _recon(**kw):
        return {"ok": True, "blocked": False, "overallStatus": "OK",
                "report": {"mismatches": []}}
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)

    order = {**_ORDER, "order_id": _PROD_ORDER_ID}
    fill = {**_TRADE_FILL, "order_id": _PROD_ORDER_ID}
    _wire_db(monkeypatch,
             existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
             trade_orders=[{"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"}])
    monkeypatch.setattr("app.runtime.registry.get_runner",
                        lambda idx: types.SimpleNamespace(
                            state=types.SimpleNamespace(active_trades=[])))

    # This is the production contract shape — a dict, never a bare list.
    result = await _operator_adopt_broker_order_impl(
        broker_order_id=_PROD_ORDER_ID, index="NIFTY",
        fetch_orderbook=lambda **k: {"ok": True, "data": [order], "error": None},
        fetch_tradebook=lambda **k: {"ok": True, "data": [fill], "error": None})

    assert result["adopted"] is True
    assert result["reason"] != "ORDER_NOT_FOUND_AT_BROKER"  # would mean iteration broke


@pytest.mark.asyncio
async def test_adopt_fetch_reports_not_ok_stays_blocked_fail_closed(monkeypatch):
    """A real fetch failure (ok=False in the wrapped contract — e.g. a Kite 5xx/timeout)
    must fail closed as FETCH_FAILED, never crash and never adopt. Symbol stays BLOCKED
    at the final reconciliation."""
    _wire_recon(monkeypatch, [_r1_with_adoptable(order_id=_PROD_ORDER_ID), _blocked(),
                              _blocked()])
    _wire_cancel(monkeypatch)
    _wire_broker(monkeypatch, orders=(), trades=(), ok=False)
    rec = _wire_db(monkeypatch,
                   existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
                   trade_orders=[{"correlation_id": "g_ENTRY_CE",
                                  "straddle_group_id": "SR_x_ENTRY_y"}])
    _wire_runner_no_trade(monkeypatch)

    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["adoptedOrders"] == []
    assert out["adoptSkipped"] == [{"brokerOrderId": _PROD_ORDER_ID, "reason": "FETCH_FAILED"}]
    assert rec["live_orders"] == 0                # nothing written on a fetch failure
    assert out["blocked"] is True


async def _async_true():
    return True


async def _async_val(v):
    return v
