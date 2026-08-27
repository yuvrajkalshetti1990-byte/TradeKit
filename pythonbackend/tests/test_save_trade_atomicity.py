"""``db.models.save_trade`` must decide INSERT-vs-UPDATE atomically.

DEFECT (latent, no production incident yet -- found while reviewing the PR #168
entry path). ``save_trade`` used to read, decide, then write across three
statements on a connection with SQLite's default *deferred* isolation:

    SELECT status FROM trades WHERE trade_id = ?     <- no write lock held
              |
              |  <-- gap: another writer may INSERT the same trade_id here
              v
    INSERT INTO trades ...                            <- own transaction

``get_db_connection()`` sets ``busy_timeout=5000``, which serialises *statements*,
not a read-decide-write *sequence*. At least two callers can overlap on one
trade_id: ``update_floating_pnl`` saves every active trade off the 1 Hz tick loop,
while ``record_trade_entry`` / ``close_trade`` save the same trade from the entry
and exit paths.

``trade_id`` is ``TEXT PRIMARY KEY``, so the loser of the race raised
IntegrityError rather than duplicating the row -- and after PR #168 that exception
surfaces inside the entry path, i.e. *after* broker legs have filled, tripping the
flatten handler on a trade that was actually fine.

FIX: one atomic ``INSERT ... ON CONFLICT(trade_id) DO UPDATE``. The DO UPDATE
clause names only the mutable columns, so provenance immutability is enforced by
the SQL instead of by the Python branch it used to depend on.

Pinned here:
  * concurrent first-saves of one trade_id do not raise, and leave exactly one row
  * the update path still cannot touch origin_type / entry_price / entry_time /
    lots / provenance -- the immutability the old `else:` branch provided by hand
  * TRADE_OPEN is emitted exactly once, STATE_TRANSITION only on a real change,
    and both are classified from what the DB did rather than from the racy SELECT
  * the ordinary open -> close sequence is byte-for-byte what it was before
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
import pytest_asyncio

from app.strategy.types import (
    IndexType, OptionType, StrikeLabel, TradeDirection, TradeSource, TradeState,
)

TID = "NIFTY_SHORT_STR_S3"
DATE = "2026-08-27"


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "atomicity.db")
    await dbase.init_db()
    return dbase


def _trade(*, closed: bool = False) -> TradeState:
    now = datetime(2026, 8, 27, 9, 15, 11)
    t = TradeState(
        trade_id=TID,
        index=IndexType.NIFTY,
        strike_label=StrikeLabel.S3,
        strike_price=24100.0,
        option_type=OptionType.STR,
        direction=TradeDirection.SHORT,
        entry_price=210.50,
        entry_time=now,
        lots=1,
        lot_size=65,
        source=TradeSource.LIVE,
    )
    t.current_price = 210.50
    if closed:
        t.exit_time = now + timedelta(minutes=6)
        t.exit_price = 198.25
        t.realized_pnl = 796.25
        t.exit_reason = "FIXED_TARGET"
    return t


async def _rows(sql: str, params: tuple = ()) -> list[tuple]:
    from db.database import get_db_connection
    async with get_db_connection() as conn:
        async with conn.execute(sql, params) as cur:
            return [tuple(r) for r in await cur.fetchall()]


async def _events() -> list[tuple]:
    return await _rows(
        "SELECT event_type, old_status, new_status FROM trade_audit_events "
        "WHERE trade_id = ? ORDER BY id", (TID,))


# ── the race ──────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_concurrent_first_saves_do_not_raise_and_leave_one_row(db):
    """Both callers see 'no row' and both try to INSERT. Must not raise."""
    from db.models import save_trade

    results = await asyncio.gather(
        save_trade(_trade(), status="ACTIVE", date_str=DATE),
        save_trade(_trade(), status="ACTIVE", date_str=DATE),
        save_trade(_trade(), status="ACTIVE", date_str=DATE),
        return_exceptions=True,
    )
    raised = [r for r in results if isinstance(r, BaseException)]
    assert not raised, f"concurrent save_trade raised: {raised!r}"

    assert await _rows("SELECT COUNT(*) FROM trades WHERE trade_id = ?", (TID,)) == [(1,)]


@pytest.mark.asyncio
async def test_trade_open_is_emitted_exactly_once_under_the_race(db):
    """The audit log must reflect one open, not one per racing caller."""
    from db.models import save_trade

    await asyncio.gather(*[
        save_trade(_trade(), status="ACTIVE", date_str=DATE) for _ in range(4)
    ])

    events = await _events()
    opens = [e for e in events if e[0] == "TRADE_OPEN"]
    assert len(opens) == 1, f"expected one TRADE_OPEN, got {opens}"

    # A racing loser must not log a phantom "None -> ACTIVE" transition on top of
    # the winner's TRADE_OPEN: its SELECT saw no row, but it did not open anything.
    assert [e for e in events if e[0] == "STATE_TRANSITION" and e[1] is None] == []


@pytest.mark.asyncio
async def test_concurrent_saves_over_an_existing_row_do_not_raise(db):
    """The steady state: tick-loop floating-pnl saves piling onto an open trade."""
    from db.models import save_trade

    await save_trade(_trade(), status="ACTIVE", date_str=DATE)

    results = await asyncio.gather(
        *[save_trade(_trade(), status="ACTIVE", date_str=DATE) for _ in range(6)],
        return_exceptions=True,
    )
    assert not [r for r in results if isinstance(r, BaseException)]
    assert await _rows("SELECT COUNT(*) FROM trades WHERE trade_id = ?", (TID,)) == [(1,)]
    # ACTIVE -> ACTIVE is not a transition
    assert [e for e in await _events() if e[0] == "STATE_TRANSITION"] == []


# ── immutability, previously enforced by the `else:` branch ───────────────────
@pytest.mark.asyncio
async def test_update_path_cannot_mutate_provenance_or_entry(db):
    from db.models import save_trade

    await save_trade(_trade(), status="ACTIVE", date_str=DATE)
    before = await _rows(
        "SELECT origin_type, entry_price, entry_time, lots, lot_size, date, "
        "source, created_session_id, market_data_provider, execution_broker "
        "FROM trades WHERE trade_id = ?", (TID,))

    # A later save carrying DIFFERENT immutable values must not move them.
    tampered = _trade(closed=True)
    tampered.entry_price = 999.99
    tampered.entry_time = datetime(2026, 8, 27, 14, 30, 0)
    tampered.lots = 42
    tampered.origin_type = "MANUAL"
    await save_trade(tampered, status="CLOSED", date_str="1999-01-01")

    after = await _rows(
        "SELECT origin_type, entry_price, entry_time, lots, lot_size, date, "
        "source, created_session_id, market_data_provider, execution_broker "
        "FROM trades WHERE trade_id = ?", (TID,))
    assert after == before

    # ...while the mutable columns DID move.
    assert await _rows(
        "SELECT status, exit_price, realized_pnl FROM trades WHERE trade_id = ?",
        (TID,)) == [("CLOSED", 198.25, 796.25)]


# ── the ordinary path is unchanged ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_open_then_close_emits_open_and_one_transition(db):
    from db.models import save_trade

    await save_trade(_trade(), status="ACTIVE", date_str=DATE)
    await save_trade(_trade(closed=True), status="CLOSED", date_str=DATE)

    assert await _events() == [
        ("TRADE_OPEN", None, "ACTIVE"),
        ("STATE_TRANSITION", "ACTIVE", "CLOSED"),
    ]


@pytest.mark.asyncio
async def test_insert_still_stamps_ownership_and_update_does_not_recompute(db, monkeypatch):
    """The BA-3 routing lookup stays insert-only -- a 1 Hz save must not pay for it."""
    import db.models as models

    calls = []

    def _own(role):
        calls.append(role)
        return {
            "market_data_provider": "FYERS",
            "historical_data_provider": "FYERS",
            "execution_broker": "ZERODHA",
            "execution_account_id": "ACC1",
            "execution_mode": "LIVE",
            "execution_role": "PRIMARY",
        }

    monkeypatch.setattr("app.services.broker_registry.ownership_for_role", _own)

    await models.save_trade(_trade(), status="ACTIVE", date_str=DATE)
    assert calls == ["STRATEGY"]
    assert await _rows(
        "SELECT execution_broker, execution_mode FROM trades WHERE trade_id = ?",
        (TID,)) == [("ZERODHA", "LIVE")]

    for _ in range(3):
        await models.save_trade(_trade(), status="ACTIVE", date_str=DATE)
    assert calls == ["STRATEGY"], "ownership_for_role recomputed on the update path"


@pytest.mark.asyncio
async def test_replay_rows_never_do_the_routing_lookup(db, monkeypatch):
    import db.models as models

    def _boom(role):
        raise AssertionError("replay row must not read routing")

    monkeypatch.setattr("app.services.broker_registry.ownership_for_role", _boom)

    t = _trade()
    t.is_replay = True
    await models.save_trade(t, status="ACTIVE", date_str=DATE)

    assert await _rows(
        "SELECT is_replay, execution_broker FROM trades WHERE trade_id = ?",
        (TID,)) == [(1, None)]
