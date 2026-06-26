"""
LIVE-9 tests — simulated restart reconciliation (pure report, no broker call).

Reconciles DB live_orders/broker_fills against SIMULATED broker orders/fills/
positions and classifies match vs blocking RECONCILIATION_REQUIRED conditions.
Throwaway DB only; no broker call; no DB mutation by the engine.
"""

from __future__ import annotations

import inspect

import pytest
import pytest_asyncio

from app.adapters import live_reconciliation as rec
from app.adapters.live_reconciliation import (
    SimulatedBrokerOrder as SO,
    SimulatedBrokerFill as SF,
    SimulatedBrokerPosition as SP,
)
from app.adapters import live_order_ownership as own

SYM = "NIFTY2660923300CE"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "rec.db")
    await dbase.init_db()
    return dbase


async def _acked(oid, boid, qty=65):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": oid, "trade_id": "T", "execution_broker": "ZERODHA", "broker_symbol": SYM,
        "order_side": "SELL", "transaction_type": "SELL", "order_type": "MARKET",
        "requested_qty": qty, "pending_qty": qty, "status": "CREATED",
    })
    await own.record_simulated_broker_submit(oid, boid, "EX", {}, {})


@pytest.mark.asyncio
async def test_matched_acknowledged(db_ready):
    await _acked("O1", "B1")
    r = await rec.reconcile_live_state([SO("B1", SYM, "SELL", "OPEN", 65, 0, 65, None)], [], [])
    assert r.overallStatus == "OK"
    assert any(m["type"] == "MATCHED_ACKNOWLEDGED" for m in r.matches)
    assert not r.blockingReasons


@pytest.mark.asyncio
async def test_matched_filled(db_ready):
    await _acked("O1", "B1")
    await own.record_simulated_broker_fill("O1", "F1", 65, 101.0, "t")
    r = await rec.reconcile_live_state(
        [SO("B1", SYM, "SELL", "COMPLETE", 65, 65, 0, 101.0)],
        [SF("B1", "F1", SYM, "SELL", 65, 101.0, "t")],
        [SP(SYM, -65, 101.0, "NRML")],
    )
    assert r.overallStatus == "OK"
    assert any(m["type"] == "MATCHED_FILLED" for m in r.matches)


@pytest.mark.asyncio
async def test_db_active_broker_missing(db_ready):
    await _acked("O1", "B1")
    r = await rec.reconcile_live_state([], [], [])
    assert r.overallStatus == "RECONCILIATION_REQUIRED"
    assert "DB_ACTIVE_BROKER_MISSING" in r.blockingReasons


@pytest.mark.asyncio
async def test_broker_order_db_missing(db_ready):
    r = await rec.reconcile_live_state([SO("BX", "SYM", "SELL", "OPEN", 65, 0, 65, None)], [], [])
    assert "BROKER_ORDER_DB_MISSING" in r.blockingReasons


@pytest.mark.asyncio
async def test_broker_position_db_missing(db_ready):
    r = await rec.reconcile_live_state([], [], [SP("ORPHAN", -65, 100.0, "NRML")])
    assert "BROKER_POSITION_DB_MISSING" in r.blockingReasons


@pytest.mark.asyncio
async def test_fill_mismatch_db_filled_broker_missing(db_ready):
    await _acked("O1", "B1")
    await own.record_simulated_broker_fill("O1", "F1", 65, 101.0, "t")
    r = await rec.reconcile_live_state([SO("B1", SYM, "SELL", "COMPLETE", 65, 65, 0, 101.0)], [], [])
    assert "FILL_MISMATCH" in r.blockingReasons


@pytest.mark.asyncio
async def test_broker_fill_missing_in_db(db_ready):
    await _acked("O1", "B1")  # ACK, no DB fills
    r = await rec.reconcile_live_state(
        [SO("B1", SYM, "SELL", "OPEN", 65, 65, 0, 101.0)],
        [SF("B1", "F1", SYM, "SELL", 65, 101.0, "t")], [])
    assert r.overallStatus == "RECONCILIATION_REQUIRED"
    assert ("FILL_MISMATCH" in r.blockingReasons) or ("QTY_MISMATCH" in r.blockingReasons)


@pytest.mark.asyncio
async def test_qty_mismatch(db_ready):
    await _acked("O1", "B1")  # DB filled=0
    r = await rec.reconcile_live_state([SO("B1", SYM, "SELL", "OPEN", 65, 30, 35, 100.0)], [], [])
    assert "QTY_MISMATCH" in r.blockingReasons


@pytest.mark.asyncio
async def test_price_mismatch(db_ready):
    await _acked("O1", "B1")
    await own.record_simulated_broker_fill("O1", "F1", 65, 101.0, "t")
    r = await rec.reconcile_live_state(
        [SO("B1", SYM, "SELL", "COMPLETE", 65, 65, 0, 150.0)],
        [SF("B1", "F1", SYM, "SELL", 65, 150.0, "t")], [], price_tolerance=0.01)
    assert "PRICE_MISMATCH" in r.blockingReasons


@pytest.mark.asyncio
async def test_unknown_status(db_ready):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": "U1", "trade_id": "T", "execution_broker": "ZERODHA",
        "order_type": "MARKET", "requested_qty": 65, "pending_qty": 65, "status": "CREATED"})
    await own.mark_live_order_unknown_after_submit_attempt("U1", "TIMEOUT", {}, None)
    r = await rec.reconcile_live_state([], [], [])
    assert "ORDER_UNKNOWN" in r.blockingReasons


@pytest.mark.asyncio
async def test_dry_run_created_ignored(db_ready):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": "D1", "trade_id": "T", "execution_broker": "ZERODHA",
        "order_type": "MARKET", "requested_qty": 65, "pending_qty": 65, "status": "CREATED"})
    r = await rec.reconcile_live_state([], [], [])
    assert r.overallStatus == "OK" and not r.blockingReasons
    assert any(m["type"] == "DRY_RUN_IGNORED" for m in r.matches)


@pytest.mark.asyncio
async def test_engine_does_not_mutate_db(db_ready):
    await _acked("O1", "B1")
    async def _events_count():
        async with db_ready.get_db_connection() as db:
            async with db.execute("SELECT COUNT(*) FROM live_order_events") as c:
                return (await c.fetchone())[0]
    before = await _events_count()
    await rec.reconcile_live_state([], [], [])  # blocking case
    after = await _events_count()
    assert before == after  # pure report — no events/rows written


def test_no_broker_call_in_reconciliation_source():
    src = inspect.getsource(rec)
    for bad in ("kite.place_order", "place_order(", "cancel_order(", "modify_order(",
                "square_off(", ".orderbook", ".tradebook", ".positions(",
                "api.kite.trade", "requests.get", "requests.post", "httpx.",
                "KiteConnect", "kiteconnect"):
        assert bad not in src, f"reconciliation module references {bad}"


# ── LIVE-9B: persisted reconciliation-blocking state ────────────────────────
from app.adapters.live_reconciliation import (  # noqa: E402
    SimulatedBrokerOrder as _SO, SimulatedBrokerPosition as _SP,
)


@pytest.mark.asyncio
async def test_block_clean_not_blocked(db_ready):
    await _acked("O1", "B1")
    rep = await rec.reconcile_live_state([_SO("B1", SYM, "SELL", "OPEN", 65, 0, 65, None)], [], [])
    st = await rec.persist_reconciliation_state(rep)
    assert st["status"] == "CLEAN"
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is False


@pytest.mark.asyncio
async def test_block_db_active_broker_missing(db_ready):
    await _acked("O1", "B1")
    rep = await rec.reconcile_live_state([], [], [])
    st = await rec.persist_reconciliation_state(rep)
    assert st["status"] == "RECONCILIATION_REQUIRED"
    assert "DB_ACTIVE_BROKER_MISSING" in st["blocking_reasons"]
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is True


@pytest.mark.asyncio
async def test_block_broker_position_unknown(db_ready):
    rep = await rec.reconcile_live_state([], [], [_SP("ORPHAN", -65, 100.0, "MIS")])
    await rec.persist_reconciliation_state(rep)
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is True


@pytest.mark.asyncio
async def test_block_order_unknown(db_ready):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": "U1", "trade_id": "T", "execution_broker": "ZERODHA",
        "order_type": "MARKET", "requested_qty": 65, "pending_qty": 65, "status": "CREATED"})
    await own.mark_live_order_unknown_after_submit_attempt("U1", "TIMEOUT", {}, None)
    rep = await rec.reconcile_live_state([], [], [])
    await rec.persist_reconciliation_state(rep)
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is True


@pytest.mark.asyncio
async def test_block_fill_mismatch(db_ready):
    await _acked("O1", "B1")
    await own.record_simulated_broker_fill("O1", "F1", 65, 101.0, "t")
    rep = await rec.reconcile_live_state([_SO("B1", SYM, "SELL", "COMPLETE", 65, 65, 0, 101.0)], [], [])
    await rec.persist_reconciliation_state(rep)
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is True


@pytest.mark.asyncio
async def test_block_manual_intervention_and_clear(db_ready):
    st = await rec.mark_manual_intervention_required("operator hold")
    assert st["status"] == "MANUAL_INTERVENTION_REQUIRED"
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is True
    await rec.mark_reconciliation_clean()
    assert (await rec.is_live_entry_blocked_by_reconciliation()) is False


# ── LIVE-7C gate hardening: fail-closed on absent / stale; allow only fresh CLEAN ─
@pytest.mark.asyncio
async def test_block_no_state_is_blocked(db_ready):
    # No reconciliation row (NOT_RUN / MISSING) → BLOCK. (distinct broker → no leak)
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_NO_RECON")) is True


@pytest.mark.asyncio
async def test_block_stale_clean_is_blocked(db_ready):
    # A CLEAN verdict from a prior IST session must NOT unblock.
    from db.live_models import save_reconciliation_state
    await save_reconciliation_state({
        "broker": "ZZ_STALE", "execution_account_id": None,
        "status": "CLEAN", "blocking_reasons": [], "reason": "CLEAN",
        "source": "TEST", "mode": "TEST",
        "checked_at": "2000-01-01T00:00:00+00:00",
    })
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_STALE")) is True


@pytest.mark.asyncio
async def test_allow_fresh_clean(db_ready):
    # CLEAN recorded this session (mark_reconciliation_clean stamps current time) → ALLOW.
    await rec.mark_reconciliation_clean(broker="ZZ_FRESH")
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_FRESH")) is False
