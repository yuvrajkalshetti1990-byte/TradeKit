"""Regression tests — session-scoped unresolved LIVE exposure (LIVE-20 fix).

Root cause being guarded:
  get_open_live_orders() (all-time) was used inside unresolved_live_exposure().
  Any prior-session live_orders row with a non-terminal status caused the
  EXEC_MODE_INVARIANT_HEAL to fire on every orchestrator tick, forcing
  selectedMode PAPER→LIVE even when the operator explicitly selected PAPER.

Fix: unresolved_live_exposure() now uses get_current_session_live_orders() +
     filters non-terminal statuses. Single session-truth source, same as LIVE-20
     reconcile_live_state().

Three regression tests:
  1. Prior-day (historical) non-terminal rows do NOT block PAPER mode or trigger
     the auto-heal.
  2. Current-session non-terminal rows still block PAPER mode correctly.
  3. archive_prior_day_open_orders() is idempotent and never touches current-session
     rows (only sets reconciliation_status on prior-day rows).

All offline; no real broker call; no mutation of broker state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio


# ── DB fixture (isolated temp DB per test) ──────────────────────────────────

@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "exposure_test.db")
    await dbase.init_db()
    return dbase


# ── Timestamp helpers ────────────────────────────────────────────────────────

def _ts_today() -> str:
    """UTC ISO timestamp for the current moment (today's IST session)."""
    return datetime.now(timezone.utc).isoformat()


def _ts_yesterday() -> str:
    """UTC ISO timestamp 25 hours ago (always a prior IST session date)."""
    return (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()


# ── live_orders row insertion helper ────────────────────────────────────────

async def _insert_order(
    *,
    oid: str,
    status: str,
    created_at: str,
    symbol: str = "NIFTY2660923300CE",
) -> None:
    """Insert a minimal live_orders row, bypassing the status-transition guard
    (test only — status is set directly so we can seed any desired state)."""
    import db.live_models as lm
    from db.database import get_db_connection

    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_orders
               (id, status, execution_broker, broker_symbol, order_side,
                transaction_type, requested_qty, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (oid, status, "ZERODHA", symbol, "BUY", "BUY", 50, created_at, created_at),
        )
        await db.commit()


# ── Test 1: prior-day rows do NOT block PAPER ────────────────────────────────

@pytest.mark.asyncio
async def test_prior_day_orders_do_not_block_paper(db_ready, monkeypatch):
    """Historical unresolved LIVE rows from a prior IST session must NOT trigger
    the EXEC_MODE_INVARIANT_HEAL.  Before the fix, any non-terminal row in the
    all-time get_open_live_orders() caused unresolved_live_exposure() to return
    blocked=True, forcing PAPER→LIVE on every orchestrator tick.

    After the fix: session-scoped query excludes prior-day rows → blocked=False."""
    # Seed non-terminal rows from yesterday (prior IST session).
    for i, st in enumerate(("SUBMITTED", "ACKNOWLEDGED", "RECONCILIATION_REQUIRED")):
        await _insert_order(oid=f"old-{i}", status=st, created_at=_ts_yesterday())

    from app.services.live_preparation import unresolved_live_exposure

    # No active in-memory positions.
    monkeypatch.setattr(
        "app.services.live_preparation.has_active_positions", lambda _: False)

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is False, (
        f"Prior-day rows must NOT block PAPER. Got: {result}")
    assert "PENDING_LIVE_ORDERS" not in result["reasons"]
    assert "RECONCILIATION_REQUIRED" not in result["reasons"]
    assert result["evidence"]["openOrders"] == 0
    assert result["evidence"]["reconRequired"] == 0


# ── Test 2: current-session rows still block PAPER ───────────────────────────

@pytest.mark.asyncio
async def test_current_session_pending_order_blocks_paper(db_ready, monkeypatch):
    """A non-terminal live_order created in the CURRENT IST session must still
    block a PAPER mode switch — the session-scope fix must not weaken real safety."""
    await _insert_order(oid="today-sub", status="SUBMITTED", created_at=_ts_today())

    from app.services.live_preparation import unresolved_live_exposure

    monkeypatch.setattr(
        "app.services.live_preparation.has_active_positions", lambda _: False)

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is True
    assert "PENDING_LIVE_ORDERS" in result["reasons"]
    assert result["evidence"]["openOrders"] == 1


@pytest.mark.asyncio
async def test_current_session_recon_required_blocks_paper(db_ready, monkeypatch):
    """A current-session RECONCILIATION_REQUIRED row must surface as a distinct
    blocking reason — classified separately from plain PENDING orders."""
    await _insert_order(
        oid="today-recon", status="RECONCILIATION_REQUIRED", created_at=_ts_today())

    from app.services.live_preparation import unresolved_live_exposure

    monkeypatch.setattr(
        "app.services.live_preparation.has_active_positions", lambda _: False)

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is True
    assert "RECONCILIATION_REQUIRED" in result["reasons"]
    # Classified under recon, not pending.
    assert result["evidence"]["reconRequired"] == 1
    assert result["evidence"]["openOrders"] == 0


@pytest.mark.asyncio
async def test_mixed_sessions_only_today_blocks(db_ready, monkeypatch):
    """Prior-day rows must be invisible even when mixed with current-session rows.
    The blocking reason and count must reflect ONLY today's orders."""
    # Yesterday — should be ignored.
    await _insert_order(oid="old-1", status="SUBMITTED", created_at=_ts_yesterday())
    await _insert_order(
        oid="old-recon", status="RECONCILIATION_REQUIRED", created_at=_ts_yesterday())
    # Today — must block.
    await _insert_order(oid="today-1", status="ACKNOWLEDGED", created_at=_ts_today())

    from app.services.live_preparation import unresolved_live_exposure

    monkeypatch.setattr(
        "app.services.live_preparation.has_active_positions", lambda _: False)

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is True
    assert "PENDING_LIVE_ORDERS" in result["reasons"]
    # Only the one today row, not three.
    assert result["evidence"]["openOrders"] == 1
    assert result["evidence"]["reconRequired"] == 0


# ── Test 3: archive_prior_day_open_orders — idempotent, session-safe ─────────

@pytest.mark.asyncio
async def test_archive_prior_day_idempotent(db_ready):
    """archive_prior_day_open_orders() is idempotent: calling it twice stamps
    the same prior-day rows but does not double-archive or error."""
    await _insert_order(oid="old-a", status="SUBMITTED", created_at=_ts_yesterday())
    await _insert_order(oid="old-b", status="UNKNOWN", created_at=_ts_yesterday())

    from db.live_models import archive_prior_day_open_orders
    r1 = await archive_prior_day_open_orders()
    r2 = await archive_prior_day_open_orders()  # idempotent — already archived

    assert r1["archived_count"] == 2
    assert r2["archived_count"] == 0  # second pass: already stamped, skipped


@pytest.mark.asyncio
async def test_archive_preserves_current_session_rows(db_ready):
    """archive_prior_day_open_orders() must NEVER touch rows from the current IST
    session — only prior-day rows receive the ARCHIVED_PRIOR_DAY stamp."""
    await _insert_order(oid="old-x", status="SUBMITTED", created_at=_ts_yesterday())
    await _insert_order(oid="today-x", status="SUBMITTED", created_at=_ts_today())

    from db.live_models import archive_prior_day_open_orders, get_all_live_orders
    result = await archive_prior_day_open_orders()

    assert result["archived_count"] == 1
    assert "old-x" in result["archived_ids"]
    assert "today-x" not in result["archived_ids"]

    # Verify DB state directly.
    all_rows = {r["id"]: r for r in await get_all_live_orders()}
    assert all_rows["old-x"]["reconciliation_status"] == "ARCHIVED_PRIOR_DAY"
    # Today's row's reconciliation_status must be untouched (NULL / empty).
    assert (all_rows["today-x"].get("reconciliation_status") or "") == ""


@pytest.mark.asyncio
async def test_archive_then_exposure_is_clean(db_ready, monkeypatch):
    """Full pipeline: archive prior-day rows on startup, then verify that
    unresolved_live_exposure() reports blocked=False even though the non-terminal
    rows still exist in the DB (their reconciliation_status is archived, and the
    session filter excludes them by date)."""
    await _insert_order(oid="old-p", status="SUBMITTED", created_at=_ts_yesterday())
    await _insert_order(oid="old-r", status="RECONCILIATION_REQUIRED",
                        created_at=_ts_yesterday())

    from db.live_models import archive_prior_day_open_orders
    await archive_prior_day_open_orders()

    from app.services.live_preparation import unresolved_live_exposure
    monkeypatch.setattr(
        "app.services.live_preparation.has_active_positions", lambda _: False)

    result = await unresolved_live_exposure("NIFTY")
    assert result["blocked"] is False, (
        f"After archiving, prior-day rows must not block. Got: {result}")
    assert result["evidence"]["openOrders"] == 0
    assert result["evidence"]["reconRequired"] == 0
