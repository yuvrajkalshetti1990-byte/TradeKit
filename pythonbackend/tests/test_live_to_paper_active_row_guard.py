"""A LIVE trade row that is still ACTIVE must block the LIVE -> PAPER switch.

INCIDENT 2026-08-27. Trade e24e3340 filled at the broker, its trades row was written,
then the exception that followed meant `_link_legs_to_trade` never ran — leaving an
ACTIVE row with `execution_mode='LIVE'` and ZERO linked broker orders.

All three existing exposure signals read broker or runtime state, so none of them saw it:

  1. has_active_positions()  -> requires the trade to be BROKER-BACKED; unlinked, so no
  2. open live_orders        -> none linked to the trade, so no
  3. reconciliation required -> not yet escalated at that moment

The LIVE -> PAPER switch was therefore permitted, and the PAPER book then closed a LIVE
trade at an LTP: `exit_reason=PAPER_BOOK`, exit 204.25, fabricating +539.50 against a
true -1199.25 from broker fills. Real money, invented number.

A fourth signal now reads the trades table directly. Deliberately NOT date-scoped — an
ACTIVE LIVE row is exposure however old it is. ORPHANED / CLOSED are resolved states and
are excluded.
"""
from __future__ import annotations

import pathlib
import tempfile
from datetime import datetime

import pytest
import pytest_asyncio

from app.strategy.types import (
    IndexType, OptionType, StrikeLabel, TradeDirection, TradeSource, TradeState,
)


@pytest_asyncio.fixture
async def db(monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", pathlib.Path(tempfile.mkdtemp()) / "guard.db")
    await dbase.init_db()
    return dbase


async def _row(trade_id: str, *, status: str, mode: str | None):
    from db.models import save_trade
    t = TradeState(
        trade_id=trade_id, index=IndexType.NIFTY, strike_label=StrikeLabel.S3,
        strike_price=24300.0, option_type=OptionType.STR, direction=TradeDirection.SHORT,
        entry_price=212.55, entry_time=datetime(2026, 8, 27, 9, 33, 7),
        lots=1, lot_size=65, source=TradeSource.LIVE)
    if status != "ACTIVE":
        t.exit_time = datetime(2026, 8, 27, 11, 21, 38)
        t.exit_price = 230.40
        t.realized_pnl = -1199.25
    await save_trade(t, status=status, date_str="2026-08-27")
    if mode is not None:
        from db.database import get_db_connection
        async with get_db_connection() as c:
            await c.execute("UPDATE trades SET execution_mode=? WHERE trade_id=?", (mode, trade_id))
            await c.commit()


# ── the counter ──────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_counts_an_active_live_row(db):
    from db.live_models import count_active_live_trades
    await _row("NIFTY_SHORT_e24e3340", status="ACTIVE", mode="LIVE")
    assert await count_active_live_trades() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CLOSED", "ORPHANED"])
async def test_resolved_states_are_not_exposure(db, status):
    from db.live_models import count_active_live_trades
    await _row("NIFTY_SHORT_x", status=status, mode="LIVE")
    assert await count_active_live_trades() == 0


@pytest.mark.asyncio
async def test_active_paper_row_is_not_live_exposure(db):
    """PAPER trades are not LIVE exposure — they must never block a mode switch."""
    from db.live_models import count_active_live_trades
    await _row("NIFTY_SHORT_paper", status="ACTIVE", mode="PAPER")
    assert await count_active_live_trades() == 0


@pytest.mark.asyncio
async def test_empty_db_is_not_exposure(db):
    from db.live_models import count_active_live_trades
    assert await count_active_live_trades() == 0


# ── the exposure authority ───────────────────────────────────────────────────
async def _exposure(monkeypatch, *, active_live_rows):
    """Neutralise signals 1-3 so the new one is what is under test."""
    from app.services import live_preparation as lp

    async def _noop(_index):
        return None

    monkeypatch.setattr(lp, "refresh_broker_backed_positions", _noop)
    monkeypatch.setattr(lp, "has_active_positions", lambda _i: False)

    async def _no_orders():
        return []

    monkeypatch.setattr("db.live_models.get_current_session_live_orders", _no_orders)

    async def _count():
        return active_live_rows

    monkeypatch.setattr("db.live_models.count_active_live_trades", _count)
    return await lp.unresolved_live_exposure("NIFTY")


@pytest.mark.asyncio
async def test_active_live_row_blocks_the_switch(monkeypatch):
    """THE INCIDENT: broker flat, no open orders, no runtime position — previously
    'no exposure', which let the PAPER book close a LIVE trade."""
    res = await _exposure(monkeypatch, active_live_rows=1)
    assert res["blocked"] is True
    assert "ACTIVE_LIVE_TRADE_ROWS" in res["reasons"]
    assert res["evidence"]["activeLiveTradeRows"] == 1


@pytest.mark.asyncio
async def test_no_active_live_rows_does_not_block(monkeypatch):
    """The switch must still be permitted when nothing is genuinely open."""
    res = await _exposure(monkeypatch, active_live_rows=0)
    assert res["blocked"] is False
    assert res["reasons"] == []
    assert res["evidence"]["activeLiveTradeRows"] == 0


@pytest.mark.asyncio
async def test_unreadable_count_fails_closed(monkeypatch):
    from app.services import live_preparation as lp

    async def _noop(_index):
        return None

    monkeypatch.setattr(lp, "refresh_broker_backed_positions", _noop)
    monkeypatch.setattr(lp, "has_active_positions", lambda _i: False)

    async def _no_orders():
        return []

    monkeypatch.setattr("db.live_models.get_current_session_live_orders", _no_orders)

    async def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr("db.live_models.count_active_live_trades", _boom)
    res = await lp.unresolved_live_exposure("NIFTY")
    assert res["blocked"] is True
    assert "ACTIVE_LIVE_TRADE_ROWS_UNKNOWN" in res["reasons"]
