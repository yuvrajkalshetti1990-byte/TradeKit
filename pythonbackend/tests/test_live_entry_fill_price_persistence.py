"""LIVE entry price must be the BROKER FILL, in the DB, even after the trade closes.

Production incident 2026-08-20 (supervised C6 PE_ONLY validation, S5):

    09:15:11  entry decided, row INSERTed with provisional LTP  entry_price=203.90
    09:15:14  exit triggered
    09:15:15  LIVE_ENTRY_FILL_CONFIRMED  entryPrice=207.65   ← real broker fill
    09:15:15  LIVE_EXIT_FILL_BOOKED      exitPrice=210.10  realizedPnl=159.25

The row ended as entry_price=203.90 / exit_price=210.10 / realized_pnl=159.25 —
internally inconsistent: the price columns imply (210.10-203.90)*65 = Rs.403, the
realized P&L (correct, computed from raw fills) says Rs.159.25.

ROOT CAUSE (not a race): ``db.models.save_trade`` writes ``entry_price`` ONLY in its
INSERT branch. The UPDATE branch does not list the column, so every
LIVE_ENTRY_FILL_CONFIRMED silently dropped the fill price for EVERY LIVE trade of
any shape. P&L looked right only because ``_book_live_close`` derives it from raw
fills on a different path.

Pinned here:
  * the exact decision -> fill -> exit ordering, and the harsher fill-AFTER-close order
  * STR (two legs, summed), CE_ONLY, PE_ONLY
  * a closed trade is never resurrected to ACTIVE by the confirmation
  * PAPER trades are untouched (no live_orders -> the bridge skips them)
  * realized_pnl / exit_price / status / provenance are not disturbed
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import pytest_asyncio

from app.strategy.types import (
    IndexType, OptionType, StrikeLabel, TradeDirection, TradeSource, TradeState,
)

PROVISIONAL = 203.90     # decision-time LTP written by the INSERT
CE_FILL, PE_FILL = 46.55, 207.65


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "entryfill.db")
    await dbase.init_db()
    return dbase


def _trade(option_type: OptionType, *, closed: bool = False) -> TradeState:
    now = datetime(2026, 8, 20, 9, 15, 11)
    t = TradeState(
        trade_id=f"NIFTY_LONG_{option_type.value}",
        index=IndexType.NIFTY,
        strike_label=StrikeLabel.S5,
        strike_price=24400.0,
        option_type=option_type,
        direction=TradeDirection.LONG,
        entry_price=PROVISIONAL,
        entry_time=now,
        lots=1,
        lot_size=65,
        source=TradeSource.LIVE,
    )
    if closed:
        t.exit_time = now + timedelta(seconds=4)
        t.exit_price = 210.10
        t.realized_pnl = 159.25
        t.exit_reason = "FIXED_TARGET"
    return t


async def _row(trade_id: str) -> dict:
    from db.database import get_db_connection
    async with get_db_connection() as conn:
        async with conn.execute(
            "SELECT entry_price, exit_price, realized_pnl, status, option_type "
            "FROM trades WHERE trade_id = ?", (trade_id,)) as cur:
            r = await cur.fetchone()
    return {k: r[i] for i, k in enumerate(
        ("entry_price", "exit_price", "realized_pnl", "status", "option_type"))}


# ── The dedicated writer ──────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.STR, OptionType.CE, OptionType.PE])
async def test_entry_price_is_locked_to_the_fill_while_active(db, opt):
    from db.models import save_trade
    from db.live_models import set_trade_entry_price

    t = _trade(opt)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    assert (await _row(t.trade_id))["entry_price"] == PROVISIONAL

    assert await set_trade_entry_price(t.trade_id, PE_FILL) is True
    assert (await _row(t.trade_id))["entry_price"] == PE_FILL


@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.STR, OptionType.CE, OptionType.PE])
async def test_entry_price_is_locked_to_the_fill_after_the_trade_is_closed(db, opt):
    """THE INCIDENT ORDER: the exit books before the entry fill confirms. The paid
    price is still the fill — gating on status would leave this trade wrong forever."""
    from db.models import save_trade
    from db.live_models import set_trade_entry_price

    t = _trade(opt, closed=True)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    await save_trade(t, status="CLOSED", date_str="2026-08-20")
    before = await _row(t.trade_id)
    assert before["status"] == "CLOSED" and before["entry_price"] == PROVISIONAL

    assert await set_trade_entry_price(t.trade_id, PE_FILL) is True

    after = await _row(t.trade_id)
    assert after["entry_price"] == PE_FILL
    # ONE column moved. Nothing else.
    assert after["status"] == "CLOSED"
    assert after["exit_price"] == before["exit_price"]
    assert after["realized_pnl"] == before["realized_pnl"]
    assert after["option_type"] == opt.value


@pytest.mark.asyncio
async def test_the_row_becomes_internally_consistent(db):
    """The incident's arithmetic: price columns must agree with realized_pnl."""
    from db.models import save_trade
    from db.live_models import set_trade_entry_price

    t = _trade(OptionType.PE, closed=True)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    await save_trade(t, status="CLOSED", date_str="2026-08-20")

    bad = await _row(t.trade_id)
    assert round((bad["exit_price"] - bad["entry_price"]) * 65, 2) == 403.00  # the bug
    assert bad["realized_pnl"] == 159.25

    await set_trade_entry_price(t.trade_id, PE_FILL)
    good = await _row(t.trade_id)
    assert round((good["exit_price"] - good["entry_price"]) * 65, 2) == good["realized_pnl"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, 0.0, None, "207.65", "abc", True,
                                float("nan"), float("inf")])
async def test_a_bad_price_never_overwrites_a_real_entry(db, bad):
    from db.models import save_trade
    from db.live_models import set_trade_entry_price

    t = _trade(OptionType.PE)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    assert await set_trade_entry_price(t.trade_id, bad) is False
    assert (await _row(t.trade_id))["entry_price"] == PROVISIONAL


@pytest.mark.asyncio
async def test_unknown_trade_id_is_a_no_op(db):
    from db.live_models import set_trade_entry_price
    assert await set_trade_entry_price("NO_SUCH_TRADE", 207.65) is False


# ── The bridge, end to end against the real DB ────────────────────────────────
class _State:
    def __init__(self, trades): self.active_trades = list(trades); self.closed_trades = []


class _Runner:
    def __init__(self, trades): self.state = _State(trades); self.strikes = {}


def _order(trade_id, leg, intent, price, oid):
    # _intent_of() derives ENTRY/EXIT from straddle_group_id, and _leg_of() from the
    # correlation_id suffix (then broker_symbol) — mirror the real row shape.
    return {"id": oid, "trade_id": trade_id, "broker_symbol": f"NIFTY26AUG24400{leg}",
            "straddle_group_id": f"{trade_id}_{intent}_1",
            "correlation_id": f"{trade_id}_{leg}",
            "status": "FILLED", "avg_fill_price": price,
            "filled_qty": 65, "requested_qty": 65}


@pytest.mark.asyncio
@pytest.mark.parametrize("opt,legs,expected", [
    (OptionType.PE, [("PE", PE_FILL)], PE_FILL),
    (OptionType.CE, [("CE", CE_FILL)], CE_FILL),
    (OptionType.STR, [("CE", CE_FILL), ("PE", PE_FILL)], round(CE_FILL + PE_FILL, 2)),
])
async def test_bridge_persists_the_fill_for_every_shape(db, monkeypatch, opt, legs, expected):
    """Entry confirmation through reconcile_trade writes the fill to the DB — the
    STR case proves the combined (CE+PE) sum is unchanged."""
    from db.models import save_trade
    from app.services import live_fill_bridge as bridge

    t = _trade(opt)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    orders = [_order(t.trade_id, leg, "ENTRY", px, f"o{i}") for i, (leg, px) in enumerate(legs)]

    monkeypatch.setattr("db.live_models.get_live_orders_for_trade",
                        lambda tid: _async(orders))
    monkeypatch.setattr(bridge, "_all_filled",
                        lambda o: _async((True, {x["id"]: x for x in o})))

    res = await bridge.reconcile_trade(_Runner([t]), t)
    assert "entry_confirmed" in res["did"]
    row = await _row(t.trade_id)
    assert row["entry_price"] == expected
    assert row["status"] == "ACTIVE", "an open trade must stay ACTIVE"


@pytest.mark.asyncio
async def test_bridge_confirming_after_close_does_not_resurrect_the_trade(db, monkeypatch):
    """Hardcoding status='ACTIVE' on confirmation flipped a CLOSED row back to ACTIVE,
    which restart rehydration would reload as a phantom open position."""
    from db.models import save_trade
    from app.services import live_fill_bridge as bridge

    t = _trade(OptionType.PE, closed=True)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    await save_trade(t, status="CLOSED", date_str="2026-08-20")
    orders = [_order(t.trade_id, "PE", "ENTRY", PE_FILL, "o1")]

    monkeypatch.setattr("db.live_models.get_live_orders_for_trade",
                        lambda tid: _async(orders))
    monkeypatch.setattr(bridge, "_all_filled",
                        lambda o: _async((True, {x["id"]: x for x in o})))

    # trade is NOT in active_trades — it was already closed and removed
    await bridge.reconcile_trade(_Runner([]), t)

    row = await _row(t.trade_id)
    assert row["entry_price"] == PE_FILL, "the fill is authoritative after close"
    assert row["status"] == "CLOSED", "a closed trade must never be reopened"
    assert row["realized_pnl"] == 159.25


@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.STR, OptionType.CE, OptionType.PE])
async def test_paper_trades_are_untouched(db, monkeypatch, opt):
    """A PAPER strategy trade carries source=TradeSource.LIVE exactly like a real one —
    what separates them is that PAPER writes NO live_orders rows. So the bridge no-ops
    and a PAPER entry price is never rewritten, for any shape."""
    from db.models import save_trade
    from app.services import live_fill_bridge as bridge

    t = _trade(opt)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", lambda tid: _async([]))

    res = await bridge.reconcile_trade(_Runner([t]), t)
    assert res == {"action": "skip", "reason": "no_live_orders"}
    assert (await _row(t.trade_id))["entry_price"] == PROVISIONAL


@pytest.mark.asyncio
async def test_live_trade_with_no_live_orders_is_a_no_op(db, monkeypatch):
    from db.models import save_trade
    from app.services import live_fill_bridge as bridge

    t = _trade(OptionType.PE)
    await save_trade(t, status="ACTIVE", date_str="2026-08-20")
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", lambda tid: _async([]))

    res = await bridge.reconcile_trade(_Runner([t]), t)
    assert res["reason"] == "no_live_orders"
    assert (await _row(t.trade_id))["entry_price"] == PROVISIONAL


# ── Structural: the frozen save_trade path is NOT the fix ─────────────────────
def test_save_trade_update_still_omits_entry_price():
    """This pins the reason the additive UPDATE has to exist — if someone later lets
    save_trade's update path write entry_price, this test fails and the two writers
    must be reconciled deliberately.

    save_trade's update path used to be a separate ``UPDATE trades SET`` statement.
    It is now the ``ON CONFLICT ... DO UPDATE SET`` clause of a single atomic upsert
    (see tests/test_save_trade_atomicity.py); the column list is what matters, not
    which statement carries it."""
    import ast
    import pathlib
    src = pathlib.Path("db/models.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "save_trade")
    sql = [n.value for n in ast.walk(fn)
           if isinstance(n, ast.Constant) and isinstance(n.value, str)
           and ("UPDATE trades SET" in n.value or "DO UPDATE SET" in n.value)]
    assert sql, "save_trade update path not found — re-verify this fix"

    marker = "DO UPDATE SET" if "DO UPDATE SET" in sql[0] else "UPDATE trades SET"
    update_clause = sql[0].split(marker, 1)[1]
    assert "entry_price" not in update_clause, \
        "save_trade's update path now writes entry_price — two writers; reconcile deliberately"


def _async(value):
    async def _c():
        return value
    return _c()
