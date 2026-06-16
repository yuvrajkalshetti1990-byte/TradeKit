"""Consecutive-loss risk halt — current-session (IST trading day) scoping.

Root cause fixed here: the `max_consecutive_losses` kill switch previously called
`load_trade_history(limit=N)`, taking the last N closed trades across ALL dates.
A losing streak from prior days permanently blocked a new trading day, because the
engine halted on the first risk check after start — before any new trade could occur.

The fix scopes the streak to the current IST trading day:
  - `db.models.load_trade_history(date=...)` filters by the `trades.date` column;
  - `strategy_runner._trailing_closed_loss_streak()` counts trailing CLOSED losses
    from a most-recent-first list (skips open trades, breaks on the first win).

These tests prove the streak/scoping math directly. They never touch the production
DB, place no orders, and do not enable LIVE.
"""

from __future__ import annotations

import pytest

from app.strategy.strategy_runner import _trailing_closed_loss_streak


# ---------------------------------------------------------------------------
# Pure streak helper (no DB, no clock) — covers same-day streak semantics.
# Input is most-recent-first (entry_time DESC), as load_trade_history returns.
# ---------------------------------------------------------------------------

def _t(pnl, status="CLOSED"):
    return {"realized_pnl": pnl, "status": status}


def test_streak_zero_when_no_trades():
    """Test 1 (helper side): today has no closed trades -> streak 0 -> no halt."""
    assert _trailing_closed_loss_streak([]) == 0


def test_streak_below_threshold():
    """Test 2: fewer than 5 consecutive losses today -> streak < 5."""
    trades = [_t(-10), _t(-20), _t(-30)]  # 3 losses
    assert _trailing_closed_loss_streak(trades) == 3


def test_streak_exactly_five():
    """Test 3: exactly 5 consecutive losses today -> streak == 5 (would halt at thr=5)."""
    trades = [_t(-1), _t(-2), _t(-3), _t(-4), _t(-5)]
    assert _trailing_closed_loss_streak(trades) == 5


def test_streak_resets_on_recent_win():
    """Test 5: most recent closed trade is a win -> streak resets to 0."""
    # most-recent-first: WIN, loss, loss, loss, loss, loss
    trades = [_t(100), _t(-1), _t(-2), _t(-3), _t(-4), _t(-5)]
    assert _trailing_closed_loss_streak(trades) == 0


def test_streak_counts_only_trailing_losses():
    """Test 5 (cont.): loss, loss, WIN, loss, loss -> trailing streak is 2."""
    trades = [_t(-1), _t(-2), _t(50), _t(-9), _t(-9)]
    assert _trailing_closed_loss_streak(trades) == 2


def test_breakeven_ends_streak():
    """A breakeven (0.0) closed trade is not a loss and ends the streak."""
    trades = [_t(0.0), _t(-1), _t(-2)]
    assert _trailing_closed_loss_streak(trades) == 0


def test_open_trade_is_skipped_not_counted():
    """An active/open trade has no realized result: it neither extends nor resets."""
    # most-recent-first: OPEN, loss, loss, loss, loss, loss
    trades = [_t(None, status="OPEN"), _t(-1), _t(-2), _t(-3), _t(-4), _t(-5)]
    assert _trailing_closed_loss_streak(trades) == 5


# ---------------------------------------------------------------------------
# DB date-filter (load_trade_history date=...) — covers cross-day exclusion.
# ---------------------------------------------------------------------------

@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "consec_loss.db")
    return dbase


async def _insert_trade(dbase, trade_id, date, pnl, entry_time, status="CLOSED"):
    async with dbase.get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO trades
              (trade_id, index_name, strike_label, strike_price, direction,
               option_type, entry_price, entry_time, realized_pnl, lots, status, date)
            VALUES (?, 'NIFTY', 'S3', 23900.0, 'SHORT', 'STR', 100.0, ?, ?, 1, ?, ?)
            """,
            (trade_id, entry_time, pnl, status, date),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_prior_day_losses_excluded_today_clean(throwaway_db):
    """Test 1 / Test 4: 5 prior-day losses + 0 today -> today's streak is 0.

    This is the exact production bug: previously load_trade_history(limit=5) returned
    these prior-day losses and halted. Scoped by date, today returns nothing.
    """
    dbase = throwaway_db
    await dbase.init_db()
    from db.models import load_trade_history

    for i in range(5):
        await _insert_trade(dbase, f"prev_{i}", "2026-06-11", -100.0, f"2026-06-11T10:0{i}:00")

    today = await load_trade_history(date="2026-06-16")
    assert today == []
    assert _trailing_closed_loss_streak(today) == 0  # engine would NOT halt today

    # Sanity: the prior-day rows do exist, just not scoped to today.
    prev = await load_trade_history(date="2026-06-11")
    assert len(prev) == 5
    assert _trailing_closed_loss_streak(prev) == 5


@pytest.mark.asyncio
async def test_counts_only_todays_losses(throwaway_db):
    """Test 4: prior-day losses + today's losses -> only today's count toward the streak."""
    dbase = throwaway_db
    await dbase.init_db()
    from db.models import load_trade_history

    # Prior day: 5 losses (irrelevant after fix)
    for i in range(5):
        await _insert_trade(dbase, f"prev_{i}", "2026-06-15", -100.0, f"2026-06-15T10:0{i}:00")
    # Today: only 2 losses
    await _insert_trade(dbase, "today_0", "2026-06-16", -50.0, "2026-06-16T09:20:00")
    await _insert_trade(dbase, "today_1", "2026-06-16", -60.0, "2026-06-16T09:40:00")

    today = await load_trade_history(date="2026-06-16")
    assert len(today) == 2
    assert _trailing_closed_loss_streak(today) == 2  # < 5 -> no halt


@pytest.mark.asyncio
async def test_same_day_five_losses_would_halt(throwaway_db):
    """Test 3 (DB side): 5 closed losses TODAY -> streak 5 -> halt fires correctly."""
    dbase = throwaway_db
    await dbase.init_db()
    from db.models import load_trade_history

    for i in range(5):
        await _insert_trade(dbase, f"t_{i}", "2026-06-16", -10.0, f"2026-06-16T09:{20+i}:00")

    today = await load_trade_history(date="2026-06-16")
    assert _trailing_closed_loss_streak(today) >= 5  # halt would trigger at threshold 5


@pytest.mark.asyncio
async def test_date_filter_backward_compatible(throwaway_db):
    """load_trade_history without date= behaves exactly as before (all rows, DESC)."""
    dbase = throwaway_db
    await dbase.init_db()
    from db.models import load_trade_history

    await _insert_trade(dbase, "a", "2026-06-15", -1.0, "2026-06-15T10:00:00")
    await _insert_trade(dbase, "b", "2026-06-16", -2.0, "2026-06-16T09:20:00")

    all_rows = await load_trade_history()
    assert len(all_rows) == 2
    # ORDER BY entry_time DESC -> most recent first
    assert all_rows[0]["trade_id"] == "b"
