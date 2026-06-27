"""LIVE-13 — fill→trade→P&L bridge tests.

Verifies the money path: LIVE realized P&L is computed from broker fills
(``compute_gross_pnl`` over real entry vs exit fills), booked into the trade +
strike.banked, and that ``record_trade_exit`` closes the trade. DB + fill readers
are monkeypatched; ``compute_gross_pnl`` runs for real (pure math). Async entry
points are driven with ``asyncio.run`` (no pytest-asyncio plugin needed).
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import live_fill_bridge as bridge
from app.strategy.types import TradeSource, StrikeLabel
import app.services.live_fill_pnl as lfp
import db.live_models as lm
import app.strategy.trade_state as ts
import db.models as dbm


# ── Fakes ───────────────────────────────────────────────────────────────────────
class _Strike:
    def __init__(self):
        self.banked = 0.0
        self.current_trade_id = "T1"


class _IdxCfg:
    lot_size = 75


class _Daily:
    realized_pnl = 0.0


class _Acct:
    realized_pnl = 0.0


class _State:
    def __init__(self):
        self.active_trades = []
        self.closed_trades = []
        self.daily = _Daily()
        self.account = _Acct()


class _Trade:
    def __init__(self):
        self.trade_id = "T1"
        self.strike_label = "S3"
        self.lots = 1
        self.is_short = True
        self.is_long = False
        self.source = TradeSource.LIVE
        self.entry_price = 0.0
        self.exit_price = None
        self.exit_time = None
        self.exit_reason = None
        self.realized_pnl = None
        self.floating_pnl = None


class _Runner:
    def __init__(self, trade):
        self.state = _State()
        self.state.active_trades.append(trade)
        self.strikes = {StrikeLabel("S3"): _Strike()}
        self._index_config = _IdxCfg()
        self.session_id = "sess1"


def _order(oid, intent, leg):
    gid = f"SR_SHORT_{intent}_S3_t"
    return {"id": oid, "correlation_id": f"{gid}_{leg}",
            "straddle_group_id": gid, "broker_symbol": f"NIFTY...{leg}"}


def _fill(oid, qty, price):
    return [{"broker_fill_id": f"{oid}_f1", "broker_order_id": oid,
             "fill_qty": qty, "fill_price": price, "fill_time": "2026-06-27T10:00:00"}]


@pytest.fixture
def _patched(monkeypatch):
    trade = _Trade()
    runner = _Runner(trade)

    orders = [
        _order("eCE", "ENTRY", "CE"), _order("ePE", "ENTRY", "PE"),
        _order("xCE", "EXIT", "CE"), _order("xPE", "EXIT", "PE"),
    ]

    async def _get_orders(trade_id):
        return orders if trade_id == "T1" else []

    # All four legs FILLED; entry avg 100 each, exit avg 60 each.
    avgs = {"eCE": 100.0, "ePE": 100.0, "xCE": 60.0, "xPE": 60.0}

    async def _summary(live_order_id):
        return {"live_order_id": live_order_id, "status": "FILLED",
                "avg_fill_price": avgs[live_order_id], "filled_qty": 75,
                "requested_qty": 75, "pending_qty": 0, "fill_count": 1}

    async def _fills_for(live_order_id):
        return _fill(live_order_id, 75, avgs[live_order_id])

    saved = {"count": 0}

    async def _save_trade(t, status="CLOSED", date_str=""):
        saved["count"] += 1

    async def _record_exit(state, t, date_str, session_id=None):
        if t in state.active_trades:
            state.active_trades.remove(t)
        state.closed_trades.append(t)

    monkeypatch.setattr(lm, "get_live_orders_for_trade", _get_orders)
    monkeypatch.setattr(lfp, "live_order_fill_summary", _summary)
    monkeypatch.setattr(lfp, "fills_for_order", _fills_for)
    monkeypatch.setattr(dbm, "save_trade", _save_trade)
    monkeypatch.setattr(ts, "record_trade_exit", _record_exit)
    return runner, trade


# ── Tests ─────────────────────────────────────────────────────────────────────
def test_exit_books_realized_pnl_from_fills(_patched):
    runner, trade = _patched
    res = asyncio.run(bridge.reconcile_trade(runner, trade))
    assert res["action"] == "reconciled"
    # SHORT straddle: CE (100→60)*75 = 3000, PE (100→60)*75 = 3000 → 6000 from FILLS.
    assert trade.realized_pnl == 6000.0
    # banked += realized / (lots * lot_size) = 6000 / 75 = 80.0
    strike = runner.strikes[StrikeLabel("S3")]
    assert round(strike.banked, 2) == 80.0
    assert strike.current_trade_id is None
    assert trade not in runner.state.active_trades  # record_trade_exit closed it
    assert trade.exit_price == 120.0               # 60 + 60 combined exit fill avg


def test_entry_confirmation_locks_entry_price(monkeypatch):
    trade = _Trade()
    runner = _Runner(trade)
    # Only entry legs present + FILLED (no exit yet).
    orders = [bridge_order for bridge_order in (_order("eCE", "ENTRY", "CE"),
                                                _order("ePE", "ENTRY", "PE"))]

    async def _get_orders(_tid):
        return orders

    async def _summary(loid):
        return {"status": "FILLED", "avg_fill_price": 100.0}

    async def _save_trade(t, status="CLOSED", date_str=""):
        pass

    monkeypatch.setattr(lm, "get_live_orders_for_trade", _get_orders)
    monkeypatch.setattr(lfp, "live_order_fill_summary", _summary)
    monkeypatch.setattr(dbm, "save_trade", _save_trade)

    res = asyncio.run(bridge.reconcile_trade(runner, trade))
    assert res["action"] == "reconciled"
    assert trade.entry_price == 200.0          # 100 + 100 combined entry fill avg
    assert getattr(trade, "_live_entry_confirmed") is True
    assert trade in runner.state.active_trades  # not closed (no exit legs)


def test_paper_trade_is_skipped(monkeypatch):
    trade = _Trade()
    trade.source = TradeSource.BACKFILL  # not LIVE
    runner = _Runner(trade)
    res = asyncio.run(bridge.reconcile_trade(runner, trade))
    assert res["action"] == "skip"
    assert res["reason"] == "not_live"


def test_noop_when_legs_not_filled(monkeypatch):
    trade = _Trade()
    runner = _Runner(trade)
    orders = [_order("eCE", "ENTRY", "CE"), _order("ePE", "ENTRY", "PE")]

    async def _get_orders(_tid):
        return orders

    async def _summary(loid):
        return {"status": "ACKNOWLEDGED", "avg_fill_price": 0.0}  # not filled yet

    monkeypatch.setattr(lm, "get_live_orders_for_trade", _get_orders)
    monkeypatch.setattr(lfp, "live_order_fill_summary", _summary)
    res = asyncio.run(bridge.reconcile_trade(runner, trade))
    assert res["action"] == "noop"
    assert trade.entry_price == 0.0  # unchanged
