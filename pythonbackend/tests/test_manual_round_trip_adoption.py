"""Reconcile & Recover must converge on the operator's OWN broker round-trips.

Production 2026-09-02, NIFTY S2 LIVE. After the engine's exit half-failed, the operator
traded by hand at Zerodha:

    09:16:46   23800CE  SELL 65 @184.55     <- opened a manual short
    09:17:56   23800PE  BUY  65 @106.80     <- closed the engine's naked PE leg
    09:17:56   23800CE  BUY  65 @184.95     <- closed that manual short

The PE close belongs to the strategy trade (adoptable once a cancelled zero-fill exit
stops masking it). The two CE orders belong to NO strategy trade — they are a complete
manual position — so per-order adoption, which only ever records an EXIT leg of an
existing trade, can never absorb them and the button could not converge.

The safety property is FLATNESS: a group of unknown orders on one symbol is proposable
only when it nets EXACTLY zero. A naked leg nets non-zero, so it can never be proposed
away — it stays BLOCKED for a human. Proposals are never auto-recorded; the operator
confirms, and only then is a LIVE manual_trades row written (never a strategy trade).
"""
from __future__ import annotations

import pytest

from app.services import live_lifecycle_runtime as rt

_CE = "NIFTY2690823800CE"
_PE = "NIFTY2690823800PE"


def _order(oid, sym, side, qty, price, ts, status="COMPLETE"):
    return {"order_id": oid, "tradingsymbol": sym, "transaction_type": side,
            "status": status, "filled_quantity": qty, "quantity": qty,
            "average_price": price, "order_timestamp": ts, "pending_quantity": 0}


def _fill(oid, sym, side, qty, price, ts):
    return {"order_id": oid, "trade_id": f"F-{oid}", "tradingsymbol": sym,
            "transaction_type": side, "quantity": qty, "average_price": price,
            "fill_timestamp": ts}


# The real manual CE round-trip from 2026-09-02.
_CE_SELL = _order("78571", _CE, "SELL", 65, 184.55, "2026-09-02 09:16:46")
_CE_BUY = _order("93694", _CE, "BUY", 65, 184.95, "2026-09-02 09:17:56")
_CE_FILLS = [_fill("78571", _CE, "SELL", 65, 184.55, "2026-09-02 09:16:46"),
             _fill("93694", _CE, "BUY", 65, 184.95, "2026-09-02 09:17:56")]


def _books(monkeypatch, orders, fills):
    monkeypatch.setattr(rt, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))
    return (lambda **kw: {"ok": True, "data": orders, "error": None},
            lambda **kw: {"ok": True, "data": fills, "error": None})


def _mismatch(oid, sym):
    return {"type": "BROKER_ORDER_DB_MISSING", "brokerOrderId": oid, "brokerSymbol": sym}


# ── proposals ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_flat_manual_round_trip_is_proposed(monkeypatch):
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY], _CE_FILLS)
    props = await rt._build_manual_roundtrip_proposals(
        [_mismatch("78571", _CE), _mismatch("93694", _CE)],
        fetch_orderbook=ob, fetch_tradebook=tb)

    assert len(props) == 1
    p = props[0]
    assert p["brokerSymbol"] == _CE and p["flat"] is True and p["net"] == 0
    assert p["brokerOrderIds"] == ["78571", "93694"]      # ordered by time
    assert p["direction"] == "SHORT" and p["qty"] == 65
    # sold 184.55, bought back 184.95 -> (184.55-184.95)*65
    assert p["realizedPnl"] == -26.00


@pytest.mark.asyncio
async def test_naked_leg_is_never_proposed(monkeypatch):
    """THE safety property. An unmatched SELL nets -65 and must stay blocked."""
    ob, tb = _books(monkeypatch, [_CE_SELL], [_CE_FILLS[0]])
    props = await rt._build_manual_roundtrip_proposals(
        [_mismatch("78571", _CE)], fetch_orderbook=ob, fetch_tradebook=tb)
    assert props == []


@pytest.mark.asyncio
async def test_symbols_are_grouped_independently(monkeypatch):
    """A flat CE pair is proposable even while a PE leg is still naked — but only the CE."""
    pe_naked = _order("93693", _PE, "BUY", 65, 106.80, "2026-09-02 09:17:56")
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY, pe_naked],
                    _CE_FILLS + [_fill("93693", _PE, "BUY", 65, 106.80, "t")])
    props = await rt._build_manual_roundtrip_proposals(
        [_mismatch("78571", _CE), _mismatch("93694", _CE), _mismatch("93693", _PE)],
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert [p["brokerSymbol"] for p in props] == [_CE]


@pytest.mark.asyncio
async def test_unfilled_orders_are_not_proposable(monkeypatch):
    cancelled = _order("99", _CE, "BUY", 65, 0, "t", status="CANCELLED")
    cancelled["filled_quantity"] = 0
    ob, tb = _books(monkeypatch, [_CE_SELL, cancelled], [_CE_FILLS[0]])
    props = await rt._build_manual_roundtrip_proposals(
        [_mismatch("78571", _CE), _mismatch("99", _CE)],
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert props == [], "a cancelled order cannot balance a real fill"


@pytest.mark.asyncio
async def test_broker_fetch_failure_proposes_nothing(monkeypatch):
    monkeypatch.setattr(rt, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))
    props = await rt._build_manual_roundtrip_proposals(
        [_mismatch("78571", _CE)],
        fetch_orderbook=lambda **kw: {"ok": False, "error": "boom"},
        fetch_tradebook=lambda **kw: {"ok": True, "data": []})
    assert props == []


# ── confirmed adoption ───────────────────────────────────────────────────────

def _patch_writes(monkeypatch, *, known=()):
    written: dict = {"manual": None, "orders": [], "fills": []}

    async def _find(sym):
        return [{"broker_order_id": b} for b in known]

    async def _rec(trade):
        written["manual"] = trade

    async def _ins_order(o):
        written["orders"].append(o)
        return f"LO{len(written['orders'])}"

    async def _ins_fill(f):
        written["fills"].append(f)
        return "F1"

    async def _recon(**kw):
        return {"ok": True, "blocked": False, "overallStatus": "OK",
                "report": {"mismatches": []}}

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.insert_live_order", _ins_order)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _ins_fill)
    monkeypatch.setattr("db.manual_models.record_adopted_live_round_trip", _rec)
    monkeypatch.setattr(rt, "run_position_reconciliation", _recon)
    return written


@pytest.mark.asyncio
async def test_confirmed_adoption_books_to_the_manual_book_and_clears(monkeypatch):
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY], _CE_FILLS)
    w = _patch_writes(monkeypatch)

    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571", "93694"], label="hedge",
        fetch_orderbook=ob, fetch_tradebook=tb)

    assert out["adopted"] is True and out["clean"] is True
    assert out["realizedPnl"] == -26.00 and out["qty"] == 65

    m = w["manual"]
    assert m["direction"] == "SHORT"          # opened with a SELL
    assert m["entry_price"] == 184.55 and m["exit_price"] == 184.95
    assert m["realized_pnl"] == -26.00
    assert m["symbol"] == _CE and m["leg"] == "CE"
    assert m["notes"] == "hedge"

    # Both orders recorded, tagged so strategy attribution skips them.
    assert len(w["orders"]) == 2 and len(w["fills"]) == 2
    assert all(o["reconciliation_status"] == rt._MANUAL_STANDALONE for o in w["orders"])
    assert all(o["trade_id"] == out["manualTradeId"] for o in w["orders"])


@pytest.mark.asyncio
async def test_confirmed_adoption_refuses_a_non_flat_group(monkeypatch):
    """The client cannot talk the server into recording a naked leg away."""
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY], _CE_FILLS)
    _patch_writes(monkeypatch)
    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571"],   # SELL only
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert out["adopted"] is False and out["reason"] == "NOT_FLAT" and out["net"] == -65


@pytest.mark.asyncio
async def test_confirmed_adoption_refuses_a_symbol_mismatch(monkeypatch):
    pe = _order("93693", _PE, "BUY", 65, 106.80, "2026-09-02 09:17:56")
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY, pe], _CE_FILLS)
    _patch_writes(monkeypatch)
    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571", "93694", "93693"],
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert out["adopted"] is False and out["reason"] == "SYMBOL_MISMATCH"


@pytest.mark.asyncio
async def test_confirmed_adoption_is_idempotent(monkeypatch):
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY], _CE_FILLS)
    _patch_writes(monkeypatch, known=("78571",))
    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571", "93694"],
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert out["adopted"] is False and out["reason"] == "ALREADY_RECORDED"


@pytest.mark.asyncio
async def test_confirmed_adoption_refuses_an_unknown_order_id(monkeypatch):
    ob, tb = _books(monkeypatch, [_CE_SELL, _CE_BUY], _CE_FILLS)
    _patch_writes(monkeypatch)
    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571", "does-not-exist"],
        fetch_orderbook=ob, fetch_tradebook=tb)
    assert out["adopted"] is False and out["reason"] == "ORDER_NOT_FOUND_AT_BROKER"


@pytest.mark.asyncio
async def test_confirmed_adoption_fails_closed_on_fetch_failure(monkeypatch):
    monkeypatch.setattr(rt, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))
    _patch_writes(monkeypatch)
    out = await rt.operator_adopt_manual_round_trip(
        broker_symbol=_CE, broker_order_ids=["78571", "93694"],
        fetch_orderbook=lambda **kw: {"ok": False, "error": "boom"},
        fetch_tradebook=lambda **kw: {"ok": True, "data": []})
    assert out["adopted"] is False and out["reason"] == "FETCH_FAILED"


# ── the §11 boundary, enforced by construction ───────────────────────────────

def test_tradekit_originated_manual_trades_cannot_be_live():
    """save_manual_trade / upsert_single_leg_trade must keep hardcoding PAPER."""
    import inspect
    import db.manual_models as mm
    for fn in (mm.save_manual_trade, mm.upsert_single_leg_trade):
        src = inspect.getsource(fn)
        assert '"PAPER"' in src, f"{fn.__name__} must hardcode PAPER (CLAUDE.md §11)"
        assert '"LIVE"' not in src, f"{fn.__name__} must never write LIVE"
    adopt_src = inspect.getsource(mm.record_adopted_live_round_trip)
    assert '"LIVE"' in adopt_src, "the adoption writer is the only LIVE path"
