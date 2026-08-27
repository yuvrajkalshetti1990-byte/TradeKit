"""Adoption must refuse when a same-symbol order has no trade_id (2026-08-27).

`operator_adopt_broker_order` attributes a manual broker order to "the single open trade
holding this symbol". It built that set with `{o["trade_id"] for o in existing if
o.get("trade_id")}` — silently DROPPING rows whose trade_id was never written.

That turns an ambiguous case into a confident, wrong mapping. On 24300CE there were three
orders on the symbol: two belonging to 99351c2c, and one entry leg of e24e3340 whose
trade_id was never written (its _link_legs_to_trade never ran). Dropping the unlinked row
left exactly one candidate, so the operator's MANUAL exit — which actually belonged to
e24e3340 — was attributed to 99351c2c:

    ADOPT_CONFLICT | trade=NIFTY_SHORT_99351c2c | leg=CE | order=260827220614302
                   — existing EXIT leg; manual repair required

It escaped only by luck: 99351c2c already had a CE exit leg, so the step-4 conflict guard
refused. With no such leg it would have adopted onto the wrong trade and booked another
trade's P&L from those fills.

An unlinked row means local truth is incomplete. The honest answer is to refuse and let an
operator resolve it — exactly what the step-4 conflict guard already does.
"""
from __future__ import annotations

import pytest

from app.services import live_lifecycle_runtime as llr


def _order(oid="260827220614302", sym="NIFTY2690124300CE"):
    return {"order_id": oid, "tradingsymbol": sym, "status": "COMPLETE",
            "filled_quantity": 65, "quantity": 65, "average_price": 65.95,
            "transaction_type": "BUY", "pending_quantity": 0}


def _fill(oid="260827220614302", sym="NIFTY2690124300CE"):
    return {"order_id": oid, "trade_id": "1429114", "tradingsymbol": sym,
            "transaction_type": "BUY", "quantity": 65, "average_price": 65.95,
            "fill_timestamp": "2026-08-27 11:21:38"}


async def _adopt(monkeypatch, existing_rows, *, oid="260827220614302"):
    """Drive the adoption impl through its injection seams with a fake broker."""
    def _ob(**_kw):
        return {"ok": True, "data": [_order(oid)]}

    def _tb(**_kw):
        return {"ok": True, "data": [_fill(oid)]}

    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _by_symbol(_sym):
        return existing_rows

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _by_symbol)
    return await llr._operator_adopt_broker_order_impl(
        broker_order_id=oid, index="NIFTY", strategy_side="SHORT",
        fetch_orderbook=_ob, fetch_tradebook=_tb)


# ── the incident ─────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_unlinked_same_symbol_order_refuses_adoption(monkeypatch):
    """The exact 24300CE shape: two rows on one trade, one row unlinked."""
    existing = [
        {"broker_order_id": "260827220114379", "trade_id": "NIFTY_SHORT_99351c2c"},
        {"broker_order_id": "260827220199900", "trade_id": "NIFTY_SHORT_99351c2c"},
        {"broker_order_id": "260827220207738", "trade_id": None},   # never linked
    ]
    res = await _adopt(monkeypatch, existing)
    assert res["adopted"] is False
    assert res["reason"] == "UNLINKED_SAME_SYMBOL_ORDER"
    assert res["unlinkedOrders"] == ["260827220207738"]


@pytest.mark.asyncio
async def test_refuses_even_when_the_conflict_guard_would_not_have_caught_it(monkeypatch):
    """The dangerous case: only ONE linked row and no existing exit leg, so step 4 would
    have let it adopt onto the wrong trade."""
    existing = [
        {"broker_order_id": "AAA", "trade_id": "NIFTY_SHORT_other"},
        {"broker_order_id": "BBB", "trade_id": ""},                 # unlinked (empty)
    ]
    res = await _adopt(monkeypatch, existing)
    assert res["adopted"] is False and res["reason"] == "UNLINKED_SAME_SYMBOL_ORDER"


# ── the refusal must be narrow ───────────────────────────────────────────────
@pytest.mark.asyncio
async def test_all_rows_linked_to_one_trade_still_proceeds_past_step_3(monkeypatch):
    """No unlinked rows -> the new guard must not fire; adoption continues to the
    existing downstream guards (conflict / side attribution)."""
    existing = [
        {"broker_order_id": "AAA", "trade_id": "NIFTY_SHORT_only"},
        {"broker_order_id": "BBB", "trade_id": "NIFTY_SHORT_only"},
    ]
    res = await _adopt(monkeypatch, existing)
    assert res["reason"] != "UNLINKED_SAME_SYMBOL_ORDER"


@pytest.mark.asyncio
async def test_no_local_rows_still_reports_no_trade_mapping(monkeypatch):
    """An empty local set is NOT an unlinked row — the pre-existing reason must stand."""
    res = await _adopt(monkeypatch, [])
    assert res["reason"] == "NO_TRADE_MAPPING"


@pytest.mark.asyncio
async def test_ambiguous_mapping_reason_is_unchanged(monkeypatch):
    existing = [
        {"broker_order_id": "AAA", "trade_id": "NIFTY_SHORT_a"},
        {"broker_order_id": "BBB", "trade_id": "NIFTY_SHORT_b"},
    ]
    res = await _adopt(monkeypatch, existing)
    assert res["reason"] == "AMBIGUOUS_TRADE_MAPPING"
    assert sorted(res["candidateTrades"]) == ["NIFTY_SHORT_a", "NIFTY_SHORT_b"]
