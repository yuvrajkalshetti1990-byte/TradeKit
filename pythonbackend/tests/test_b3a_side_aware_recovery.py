"""Project B3A — side-aware broker-truth recovery.

Recovery attributes each adopted broker orphan to a strategy side through the SINGLE
authoritative resolver and stamps strategy_side on the recovery live_orders row ONLY when
the resolver yields one definite side; an ambiguous/unattributable orphan stays NULL
(never guessed). Does NOT switch the production gate or remove A6 (that is B3D).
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
async def test_recovery_stamps_side_when_symbol_owned_by_one_side(_tmp_db):
    from db.database import init_db, get_db_connection
    from db.live_models import insert_live_order
    from app.services.execution_truth_recovery import recover_from_reconciliation

    await init_db()
    # A SHORT-side order today owns NIFTYPE → symbol ownership attributes the orphan.
    await insert_live_order({
        "id": "OWN", "execution_broker": "ZERODHA", "broker_order_id": "OWN1",
        "broker_symbol": "NIFTYPE", "order_side": "SELL", "strategy_side": "SHORT",
        "status": "FILLED", "requested_qty": 65, "filled_qty": 65,
    })
    report = {"mismatches": [
        {"type": "POSITION_BROKER_ORPHAN", "brokerSymbol": "NIFTYPE", "brokerQty": -65},
    ]}
    out = await recover_from_reconciliation(report, force=True)
    assert out["broker_orphans"] == 1
    eid = out["execution_ids"][0]
    async with get_db_connection() as db:
        db.row_factory = None
        async with db.execute(
            "SELECT strategy_side FROM live_orders WHERE execution_id=?", (eid,)) as c:
            assert (await c.fetchone())[0] == "SHORT"


@pytest.mark.asyncio
async def test_recovery_leaves_side_null_when_unattributable(_tmp_db):
    from db.database import init_db, get_db_connection
    from app.services.execution_truth_recovery import recover_from_reconciliation

    await init_db()
    # No DB row owns UNOWNED → orphan → both → NULL (never guessed).
    report = {"mismatches": [
        {"type": "POSITION_BROKER_ORPHAN", "brokerSymbol": "UNOWNED", "brokerQty": -65},
    ]}
    out = await recover_from_reconciliation(report, force=True)
    eid = out["execution_ids"][0]
    async with get_db_connection() as db:
        db.row_factory = None
        async with db.execute(
            "SELECT strategy_side FROM live_orders WHERE execution_id=?", (eid,)) as c:
            assert (await c.fetchone())[0] is None
