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


# ── Execution-mode scoping (2026-08-27) ──────────────────────────────────────
# The day-scoping above fixed prior-day bleed. This fixes MODE bleed: the streak
# counted PAPER and LIVE trades together, so two PAPER losses carried the LIVE streak
# to 6 against a limit of 5 and self-halted the engine seconds after every start:
#
#   RISK HALT: 5 consecutive losses reached (today=2026-08-27, streak=6)
#   LIFECYCLE_SELF_HALT | reason=RISK_LIMIT_BREACH
#
# PAPER losses have no money behind them and must never halt LIVE trading; equally a
# real LIVE losing run must not be masked or extended by paper activity.

from app.strategy.strategy_runner import (  # noqa: E402
    _scope_trades_to_execution_mode, _trailing_closed_loss_streak,
)


def _tm(mode, pnl, status="CLOSED"):
    return {"execution_mode": mode, "realized_pnl": pnl, "status": status}


def test_paper_losses_do_not_halt_live():
    """The exact production list, most-recent-first."""
    day = [
        _tm("PAPER", -848.25), _tm("PAPER", -669.50),      # paper — must not count for LIVE
        _tm("LIVE", -1199.25), _tm("LIVE", -659.75),
        _tm("LIVE", -9.75), _tm("LIVE", -1062.75),
        _tm("LIVE", 370.50),                               # the win that ends the run
    ]
    assert _trailing_closed_loss_streak(day) == 6          # unscoped: trips a limit of 5
    live = _scope_trades_to_execution_mode(day, "LIVE")
    assert _trailing_closed_loss_streak(live) == 4         # scoped: 4 < 5, no halt


def test_live_losses_do_not_halt_paper():
    day = [_tm("LIVE", -100.0), _tm("LIVE", -100.0), _tm("PAPER", 50.0)]
    paper = _scope_trades_to_execution_mode(day, "PAPER")
    assert _trailing_closed_loss_streak(paper) == 0


def test_scoping_preserves_order_and_is_pure():
    day = [_tm("LIVE", -1.0), _tm("PAPER", -2.0), _tm("LIVE", -3.0)]
    out = _scope_trades_to_execution_mode(day, "LIVE")
    assert [t["realized_pnl"] for t in out] == [-1.0, -3.0]
    assert len(day) == 3, "input must not be mutated"


@pytest.mark.parametrize("mode", ["live", "Live", " LIVE "])
def test_mode_matching_is_case_and_whitespace_insensitive(mode):
    day = [_tm("LIVE", -1.0), _tm("PAPER", -2.0)]
    assert len(_scope_trades_to_execution_mode(day, mode)) == 1


def test_legacy_rows_without_a_mode_still_count():
    """Fail-conservative: for a kill switch, halting sooner is the safe direction."""
    day = [_tm(None, -1.0), _tm("LIVE", -2.0), _tm("PAPER", -3.0)]
    live = _scope_trades_to_execution_mode(day, "LIVE")
    assert len(live) == 2 and _trailing_closed_loss_streak(live) == 2


@pytest.mark.parametrize("mode", ["", None, "   "])
def test_unreadable_mode_does_not_filter(mode):
    """If the selected mode cannot be read, count everything rather than under-count."""
    day = [_tm("LIVE", -1.0), _tm("PAPER", -2.0)]
    assert len(_scope_trades_to_execution_mode(day, mode)) == 2


def test_open_trades_still_neither_extend_nor_reset_within_a_mode():
    day = [_tm("LIVE", None, status="ACTIVE"), _tm("LIVE", -1.0), _tm("LIVE", -2.0)]
    live = _scope_trades_to_execution_mode(day, "LIVE")
    assert _trailing_closed_loss_streak(live) == 2


# ── The single-field risk allowlist on PUT /api/v1/strategy/config ───────────
def test_only_max_consecutive_losses_is_editable_from_strategy_settings():
    """`risk` is deliberately NOT strategy-owned (test_config_integrity_merge pins that
    a payload cannot smuggle mtm/broker/risk). Exactly one field is operator-editable
    from Strategy Settings; opening the whole section would weaken that boundary."""
    from app.routes.strategy_routes import (
        _RISK_FIELDS_EDITABLE_FROM_STRATEGY_SETTINGS, _STRATEGY_OWNED_KEYS,
    )
    assert _RISK_FIELDS_EDITABLE_FROM_STRATEGY_SETTINGS == {"maxConsecutiveLosses"}
    assert "risk" not in _STRATEGY_OWNED_KEYS, \
        "risk must stay unowned — the allowlist is per-field, not per-section"
