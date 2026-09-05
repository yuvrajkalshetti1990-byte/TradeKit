"""An adopted exit leg must correct the money, not just the order book.

`_book_live_close` is the only thing that derives fill-based realized P&L, and it runs
ONLY while the trade is still in `runner.state.active_trades`. So when a manual exit leg
is adopted AFTER the trade has gone terminal, the order and its fills are recorded and
nothing recomputes the money — the row keeps whatever partial figure it had.

That is not a rare corner: the trade goes terminal precisely BECAUSE its own exit leg
failed, which is exactly when an operator closes by hand.

Production 2026-09-02, NIFTY_SHORT_c0aafb98:

    CE  SELL 65 @175.85  ->  BUY 65 @179.60   = -243.75   (engine, booked)
    PE  SELL 65 @103.70  ->  BUY 65 @106.80   = -201.50   (engine exit CANCELLED
                                                           unfilled; operator closed
                                                           by hand, adopted later)
    true strategy P&L                          = -445.25

The DB held all four fills and the row still said -243.75. Nothing would ever have
corrected it.

Pinned here:
  * a terminal trade with a COMPLETE round-trip is rebooked from the full fill set
  * an ACTIVE trade is never rebooked here (_book_live_close owns it — no double-count)
  * an INCOMPLETE round-trip is left alone (an unexited leg is OPEN, not mispriced)
  * idempotent — a correct trade is a no-op, so the recover sweep can run every click
  * strike.banked moves by the DELTA only, and only for a same-day trade
"""
from __future__ import annotations

import types
from datetime import datetime

import pytest

from app.services import live_fill_bridge as fb

_CE, _PE = "NIFTY2690823800CE", "NIFTY2690823800PE"
_TID = "NIFTY_SHORT_c0aafb98"
# Must track the SAME clock the code under test reads. The banked adjustment is
# gated on row["date"] == today (a prior-day trade never moves today's banked),
# so a hardcoded date turns the same-day test into a prior-day test the next
# morning and it silently asserts the wrong branch. Do NOT hardcode this.
_TODAY = datetime.now(fb._IST).strftime("%Y-%m-%d")


def _order(oid, leg, intent, filled=65, price=0.0):
    grp = f"SR_SHORT_{intent}_S2_2026-09-02T09:15"
    return {"id": oid, "broker_symbol": f"NIFTY26908238 00{leg}".replace(" ", ""),
            "straddle_group_id": grp, "correlation_id": f"{grp}_{leg}",
            "filled_qty": filled, "avg_fill_price": price, "status": "FILLED"}


# The real 2026-09-02 leg set, after the manual PE close was adopted.
_ORDERS = [
    _order("ceE", "CE", "ENTRY", 65, 175.85),
    _order("peE", "PE", "ENTRY", 65, 103.70),
    _order("ceX", "CE", "EXIT", 65, 179.60),
    _order("peX", "PE", "EXIT", 65, 106.80),   # adopted after the trade went terminal
]

_FILLS = {
    "ceE": [{"fill_qty": 65, "fill_price": 175.85, "transaction_type": "SELL"}],
    "peE": [{"fill_qty": 65, "fill_price": 103.70, "transaction_type": "SELL"}],
    "ceX": [{"fill_qty": 65, "fill_price": 179.60, "transaction_type": "BUY"}],
    "peX": [{"fill_qty": 65, "fill_price": 106.80, "transaction_type": "BUY"}],
}


def _patch(monkeypatch, *, orders=None, row=None, active_ids=()):
    saved: dict = {}

    async def _get_orders(tid):
        return list(_ORDERS if orders is None else orders)

    async def _fills(lo_id):
        return list(_FILLS.get(lo_id, []))

    async def _get_row(tid):
        return dict(row if row is not None else {
            "direction": "SHORT", "realized_pnl": -243.75, "lots": 1,
            "lot_size": 65, "date": _TODAY, "strike_label": "S2"})

    async def _set_pnl(tid, pnl, exit_price=None):
        saved["trade_id"], saved["pnl"], saved["exit_price"] = tid, pnl, exit_price
        return True

    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _get_orders)
    monkeypatch.setattr("db.live_models.get_trade_accounting_row", _get_row)
    monkeypatch.setattr("db.live_models.set_trade_realized_pnl", _set_pnl)
    monkeypatch.setattr("app.services.live_fill_pnl.fills_for_order", _fills)

    strike = types.SimpleNamespace(banked=-243.75 / 65)
    runner = types.SimpleNamespace(
        state=types.SimpleNamespace(active_trades=[
            types.SimpleNamespace(trade_id=t) for t in active_ids]),
        strikes={}, _index_config=types.SimpleNamespace(lot_size=65))
    monkeypatch.setattr(fb, "_strike_for", lambda r, t: strike)
    return runner, strike, saved


@pytest.mark.asyncio
async def test_terminal_trade_is_rebooked_from_the_full_fill_set(monkeypatch):
    """The 2026-09-02 case: -243.75 booked, -445.25 provable."""
    runner, strike, saved = _patch(monkeypatch)
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)

    assert out["rebooked"] is True
    assert out["oldRealizedPnl"] == -243.75
    assert out["realizedPnl"] == -445.25          # -243.75 (CE) + -201.50 (PE)
    assert out["exitPrice"] == 286.40             # 179.60 + 106.80
    assert saved["pnl"] == -445.25 and saved["trade_id"] == _TID


@pytest.mark.asyncio
async def test_banked_moves_by_the_delta_only(monkeypatch):
    """Adding the whole figure again would double-count the CE leg."""
    runner, strike, _ = _patch(monkeypatch)
    before = strike.banked
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)

    assert out["bankedDelta"] == pytest.approx((-445.25 - -243.75) / 65)
    assert strike.banked == pytest.approx(before + out["bankedDelta"])
    # ...which lands on the true points figure, not double it.
    assert strike.banked == pytest.approx(-445.25 / 65)


@pytest.mark.asyncio
async def test_active_trade_is_never_rebooked_here(monkeypatch):
    """_book_live_close owns a live trade; rebooking too would double-count."""
    runner, _, saved = _patch(monkeypatch, active_ids=(_TID,))
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False and out["reason"] == "TRADE_STILL_ACTIVE"
    assert saved == {}


@pytest.mark.asyncio
async def test_incomplete_round_trip_is_left_alone(monkeypatch):
    """An entry leg with no filled exit is an OPEN leg, not a mispriced one."""
    runner, _, saved = _patch(monkeypatch, orders=[
        _ORDERS[0], _ORDERS[1], _ORDERS[2]])       # no PE exit at all
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False
    assert out["reason"] == "INCOMPLETE_ROUND_TRIP" and out["openLegs"] == ["PE"]
    assert saved == {}


@pytest.mark.asyncio
async def test_unfilled_exit_leg_does_not_count_as_an_exit(monkeypatch):
    """The engine's CANCELLED zero-fill PE exit must not make the trip look complete."""
    cancelled_pe_exit = _order("peX0", "PE", "EXIT", filled=0)
    runner, _, saved = _patch(monkeypatch, orders=[
        _ORDERS[0], _ORDERS[1], _ORDERS[2], cancelled_pe_exit])
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False and out["reason"] == "INCOMPLETE_ROUND_TRIP"
    assert saved == {}


@pytest.mark.asyncio
async def test_rebook_is_idempotent(monkeypatch):
    """The recover sweep runs on every click — a correct trade must be a no-op."""
    runner, strike, saved = _patch(monkeypatch, row={
        "direction": "SHORT", "realized_pnl": -445.25, "lots": 1,
        "lot_size": 65, "date": _TODAY, "strike_label": "S2"})
    before = strike.banked
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False and out["reason"] == "ALREADY_CORRECT"
    assert saved == {} and strike.banked == before


@pytest.mark.asyncio
async def test_prior_day_trade_does_not_touch_todays_banked(monkeypatch):
    """banked is a per-day figure; correcting an old row must not move it."""
    runner, strike, saved = _patch(monkeypatch, row={
        "direction": "SHORT", "realized_pnl": -243.75, "lots": 1,
        "lot_size": 65, "date": "2026-08-31", "strike_label": "S2"})
    before = strike.banked
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is True and saved["pnl"] == -445.25
    assert out["bankedDelta"] is None and strike.banked == before


@pytest.mark.asyncio
async def test_long_trade_uses_buy_entry_side(monkeypatch):
    """Direction comes from the row, so a LONG rebooks with the opposite sign."""
    runner, _, saved = _patch(monkeypatch, row={
        "direction": "LONG", "realized_pnl": 0.0, "lots": 1,
        "lot_size": 65, "date": _TODAY, "strike_label": "S2"})
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is True
    assert out["realizedPnl"] == 445.25, "LONG is the mirror of the SHORT figure"


@pytest.mark.asyncio
async def test_missing_trade_row_fails_safe(monkeypatch):
    runner, _, saved = _patch(monkeypatch)

    async def _none(tid):
        return None
    monkeypatch.setattr("db.live_models.get_trade_accounting_row", _none)

    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False and out["reason"] == "TRADE_ROW_NOT_FOUND"
    assert saved == {}


@pytest.mark.asyncio
async def test_no_live_orders_fails_safe(monkeypatch):
    runner, _, saved = _patch(monkeypatch, orders=[])
    out = await fb.rebook_terminal_trade_pnl(runner, _TID)
    assert out["rebooked"] is False and out["reason"] == "NO_LIVE_ORDERS"
    assert saved == {}


@pytest.mark.asyncio
async def test_never_raises(monkeypatch):
    """This module's contract: booking never crashes adoption."""
    async def _boom(tid):
        raise RuntimeError("db down")
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _boom)
    out = await fb.rebook_terminal_trade_pnl(types.SimpleNamespace(), _TID)
    assert out["rebooked"] is False and out["reason"].startswith("ERROR:")
