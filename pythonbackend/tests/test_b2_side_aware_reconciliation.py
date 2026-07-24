"""Project B2 — per-side reconciliation partitioning + per-side verdicts.

Pins B2's contract WITHOUT touching Project A / A6, adoption, recovery, or UI, and
WITHOUT switching any production submit-gate decision to per-side (that is B3, with A6
removal). What B2 guarantees:

  1. reconcile_live_state partitions BLOCKING mismatches by strategy_side
     (own-side blocks only that side; an unattributable orphan blocks BOTH — fail-closed).
     The account-level report fields are unchanged.
  2. persist_reconciliation_state writes per-side verdict rows in addition to the
     (byte-identical) account-level row.
  3. is_live_entry_blocked_by_reconciliation gains an optional strategy_side:
       - None  → account-level row, BYTE-IDENTICAL to before (single-side unchanged).
       - side  → per-side row, same fail-closed truth table.
  4. Legacy-migration: an account-only (pre-B2) verdict has no per-side row, so the
     per-side gate BLOCKS both sides until the first per-side verdict is written.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def _tmp_db(monkeypatch):
    import db.database as dbmod
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setattr(dbmod, "DB_PATH", tmp.name, raising=False)
    yield tmp.name
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


# ── 1) Engine partition: own-side attribution + orphan → both ────────────────
@pytest.mark.asyncio
async def test_engine_partitions_blocking_by_side(_tmp_db):
    from db.database import init_db
    from db.live_models import insert_live_order, insert_broker_fill
    from app.adapters.live_reconciliation import (
        reconcile_live_state, SimulatedBrokerOrder, SimulatedBrokerFill,
    )
    await init_db()

    # A SHORT-side DB order+fill that the broker will disagree with (qty mismatch).
    await insert_live_order({
        "id": "LO_S", "execution_broker": "ZERODHA", "broker_order_id": "BOS",
        "broker_symbol": "NSE:CE_S", "order_side": "SELL", "transaction_type": "SELL",
        "requested_qty": 75, "filled_qty": 75, "avg_fill_price": 100.0,
        "strategy_side": "SHORT", "status": "FILLED",
    })
    await insert_broker_fill({
        "trade_id": "T_S", "live_order_id": "LO_S", "execution_broker": "ZERODHA",
        "broker_order_id": "BOS", "broker_fill_id": "FS", "broker_symbol": "NSE:CE_S",
        "transaction_type": "SELL", "fill_qty": 75, "fill_price": 100.0,
        "source": "BROKER", "strategy_side": "SHORT",
    })

    report = await reconcile_live_state(
        simulated_orders=[
            SimulatedBrokerOrder(broker_order_id="BOS", broker_symbol="NSE:CE_S",
                                 status="COMPLETE", requested_qty=75, filled_qty=50,
                                 avg_fill_price=100.0),
            # Orphan broker order with NO DB row → unattributable → BOTH sides.
            SimulatedBrokerOrder(broker_order_id="BOX", broker_symbol="NSE:PE_X",
                                 status="COMPLETE", requested_qty=75, filled_qty=75),
        ],
        simulated_fills=[
            SimulatedBrokerFill(broker_order_id="BOS", broker_fill_id="FS",
                                broker_symbol="NSE:CE_S", fill_qty=50, fill_price=100.0),
        ],
    )

    assert report.overallStatus == "RECONCILIATION_REQUIRED"
    short = report.perSideBlockingReasons["SHORT"]
    long = report.perSideBlockingReasons["LONG"]
    # QTY_MISMATCH belongs to SHORT only (DB order BOS is SHORT).
    assert "QTY_MISMATCH" in short
    assert "QTY_MISMATCH" not in long
    # The orphan (BROKER_ORDER_DB_MISSING) is unattributable → BOTH sides.
    assert "BROKER_ORDER_DB_MISSING" in short
    assert "BROKER_ORDER_DB_MISSING" in long


# ── 2) Clean own-side isolation: SHORT mismatch, LONG stays clean ────────────
@pytest.mark.asyncio
async def test_own_side_block_leaves_other_side_clean_and_gates(_tmp_db):
    from db.database import init_db
    from db.live_models import insert_live_order, insert_broker_fill
    from app.adapters.live_reconciliation import (
        reconcile_live_state, persist_reconciliation_state,
        is_live_entry_blocked_by_reconciliation, SimulatedBrokerOrder,
        SimulatedBrokerFill,
    )
    await init_db()

    await insert_live_order({
        "id": "LO_S", "execution_broker": "ZERODHA", "broker_order_id": "BOS",
        "broker_symbol": "NSE:CE_S", "order_side": "SELL", "transaction_type": "SELL",
        "requested_qty": 75, "filled_qty": 75, "avg_fill_price": 100.0,
        "strategy_side": "SHORT", "status": "FILLED",
    })
    await insert_broker_fill({
        "trade_id": "T_S", "live_order_id": "LO_S", "execution_broker": "ZERODHA",
        "broker_order_id": "BOS", "broker_fill_id": "FS", "broker_symbol": "NSE:CE_S",
        "transaction_type": "SELL", "fill_qty": 75, "fill_price": 100.0,
        "source": "BROKER", "strategy_side": "SHORT",
    })
    report = await reconcile_live_state(
        simulated_orders=[SimulatedBrokerOrder(
            broker_order_id="BOS", broker_symbol="NSE:CE_S", status="COMPLETE",
            requested_qty=75, filled_qty=50, avg_fill_price=100.0)],
        simulated_fills=[SimulatedBrokerFill(
            broker_order_id="BOS", broker_fill_id="FS", broker_symbol="NSE:CE_S",
            fill_qty=50, fill_price=100.0)],
    )
    assert report.perSideBlockingReasons["SHORT"] == ["QTY_MISMATCH"]
    assert report.perSideBlockingReasons["LONG"] == []

    await persist_reconciliation_state(report, broker="ZERODHA")

    # Per-side gate: SHORT blocked, LONG clean+fresh → allowed.
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is True
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "LONG") is False
    # Account-level (None) gate: the combined verdict is REQUIRED → blocked (unchanged).
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None) is True


# ── 3) Legacy-migration: account-only verdict blocks BOTH sides until per-side write ─
@pytest.mark.asyncio
async def test_legacy_account_row_blocks_both_sides_until_per_side_write(_tmp_db):
    from db.database import init_db
    from db.live_models import save_reconciliation_state
    from app.adapters.live_reconciliation import (
        is_live_entry_blocked_by_reconciliation, mark_reconciliation_clean,
    )
    from datetime import datetime, timezone
    await init_db()

    # A legacy account-level CLEAN row (pre-B2 shape: no strategy_side).
    await save_reconciliation_state({
        "broker": "ZERODHA", "execution_account_id": None, "status": "CLEAN",
        "blocking_reasons": [], "reason": "CLEAN", "source": "TEST",
        "mode": "TEST", "checked_at": datetime.now(timezone.utc).isoformat(),
    })
    # Account-level gate allows (fresh CLEAN) — unchanged.
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None) is False
    # But per-side gate BLOCKS both sides — no per-side row exists yet (fail-closed).
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is True
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "LONG") is True

    # First per-side write (an explicit account CLEAN now also writes both side rows).
    await mark_reconciliation_clean(broker="ZERODHA")
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is False
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "LONG") is False


# ── 4) Per-side fail-closed truth table ──────────────────────────────────────
@pytest.mark.asyncio
async def test_per_side_fail_closed_truth_table(_tmp_db):
    from db.database import init_db
    from db.live_models import save_reconciliation_state
    from app.adapters.live_reconciliation import is_live_entry_blocked_by_reconciliation
    from datetime import datetime, timezone, timedelta
    from zoneinfo import ZoneInfo
    await init_db()

    fresh = datetime.now(timezone.utc).isoformat()
    stale = (datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(days=2)).isoformat()

    # no per-side row at all → BLOCK
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is True

    # fresh per-side CLEAN → ALLOW
    await save_reconciliation_state({
        "broker": "ZERODHA", "strategy_side": "SHORT", "status": "CLEAN",
        "blocking_reasons": [], "reason": "CLEAN", "checked_at": fresh})
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is False

    # per-side REQUIRED → BLOCK
    await save_reconciliation_state({
        "broker": "ZERODHA", "strategy_side": "LONG",
        "status": "RECONCILIATION_REQUIRED", "blocking_reasons": ["QTY_MISMATCH"],
        "reason": "RECONCILIATION_REQUIRED", "checked_at": fresh})
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "LONG") is True

    # stale per-side CLEAN → BLOCK
    await save_reconciliation_state({
        "broker": "ZERODHA", "strategy_side": "SHORT", "status": "CLEAN",
        "blocking_reasons": [], "reason": "CLEAN", "checked_at": stale})
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is True


# ── 5) Manual block also blocks both per-side verdicts ───────────────────────
@pytest.mark.asyncio
async def test_manual_intervention_blocks_both_sides(_tmp_db):
    from db.database import init_db
    from app.adapters.live_reconciliation import (
        mark_manual_intervention_required, is_live_entry_blocked_by_reconciliation,
    )
    await init_db()
    await mark_manual_intervention_required("fetch failed", broker="ZERODHA")
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None) is True
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "SHORT") is True
    assert await is_live_entry_blocked_by_reconciliation("ZERODHA", None, "LONG") is True
