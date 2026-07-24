"""Project B1 — observational strategy_side write-path propagation.

Pins the B1 contract: the logical strategy side (SHORT|LONG) is PERSISTED onto
`live_orders` and `broker_fills` at write time, sourced from the trade's direction.
B1 is write-path ONLY — reconciliation does not read `strategy_side` yet (it stays
account-scoped). These tests assert the columns round-trip and that an absent side
persists as NULL (fail-open write; the value is observational, not a gate).

Behavior-change guard: reconciliation keying/verdict is NOT exercised here because
B1 does not touch it — see test_live_reconciliation.py (unchanged) for that.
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


@pytest.mark.asyncio
async def test_live_order_and_fill_persist_strategy_side(_tmp_db):
    from db.database import init_db, get_db_connection
    from db.live_models import insert_live_order, insert_broker_fill

    await init_db()

    loid = await insert_live_order({
        "execution_broker": "ZERODHA", "execution_account_id": "ACC1",
        "broker_symbol": "NSE:NIFTY2660223450CE", "broker_order_id": "BO1",
        "order_side": "SELL", "transaction_type": "SELL",
        "requested_qty": 75, "pending_qty": 75,
        "correlation_id": "SR_SHORT_ENTRY_S3_x_CE",
        "straddle_group_id": "SR_SHORT_ENTRY_S3_x", "execution_id": "EX1",
        "strategy_side": "SHORT", "status": "CREATED",
    })
    fid = await insert_broker_fill({
        "trade_id": "T1", "live_order_id": loid, "execution_broker": "ZERODHA",
        "execution_account_id": "ACC1", "broker_order_id": "BO1", "broker_fill_id": "F1",
        "broker_symbol": "NSE:NIFTY2660223450CE", "transaction_type": "SELL",
        "fill_qty": 75, "fill_price": 96.5, "source": "BROKER",
        "strategy_side": "SHORT",
    })

    async with get_db_connection() as db:
        db.row_factory = None
        async with db.execute(
            "SELECT strategy_side FROM live_orders WHERE id=?", (loid,)) as c:
            assert (await c.fetchone())[0] == "SHORT"
        async with db.execute(
            "SELECT strategy_side FROM broker_fills WHERE id=?", (fid,)) as c:
            assert (await c.fetchone())[0] == "SHORT"


@pytest.mark.asyncio
async def test_absent_strategy_side_persists_null(_tmp_db):
    from db.database import init_db, get_db_connection
    from db.live_models import insert_live_order

    await init_db()

    loid = await insert_live_order({
        "execution_broker": "ZERODHA", "broker_order_id": "BO2",
        "order_side": "BUY", "requested_qty": 75, "status": "CREATED",
    })
    async with get_db_connection() as db:
        db.row_factory = None
        async with db.execute(
            "SELECT strategy_side FROM live_orders WHERE id=?", (loid,)) as c:
            assert (await c.fetchone())[0] is None
