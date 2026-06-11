"""PNL-B — storage + API validation tests for per-row (trade-keyed) PAPER SL/TARGET.

Tests:
- DB CRUD: get/upsert/delete/load_all helpers
- _validate_risk_value: SL neg/zero/pos accepted; TARGET pos accepted; TARGET 0/neg rejected;
  NaN/Infinity rejected
- _require_active_signal_trade: unknown trade_id → 404; MANUAL/QTP → 400; CLOSED → 400
- GET/PUT/DELETE endpoint contracts

Uses a temp SQLite DB (tmp_path) for async fixture-based isolation.
No broker calls, no LIVE mode, no order placement.
"""

from __future__ import annotations

import asyncio
import math
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

# ---------------------------------------------------------------------------
# Path bootstrap — ensure pythonbackend/ is in sys.path
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# ---------------------------------------------------------------------------
# Async fixture: isolate DB to temp file per test
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(autouse=True)
async def _isolate_db(tmp_path, monkeypatch):
    """Point db.database.DB_PATH at a fresh temp file, initialize it, clean up after."""
    import db.database as _db_mod
    tmp_db = tmp_path / "test_row_risk.db"
    monkeypatch.setattr(_db_mod, "DB_PATH", tmp_db)
    await _db_mod.init_db()
    yield tmp_db


# ---------------------------------------------------------------------------
# Helper: insert a minimal trade row into the DB
# ---------------------------------------------------------------------------
async def _insert_trade(
    trade_id: str,
    origin_type: str = "SIGNAL",
    status: str = "ACTIVE",
):
    """Insert a bare-minimum trades row for testing guard behaviour."""
    import aiosqlite
    import db.database as _db_mod
    async with aiosqlite.connect(_db_mod.DB_PATH) as db:
        await db.execute(
            """INSERT INTO trades
               (trade_id, index_name, strike_label, strike_price, direction,
                option_type, entry_price, lots, status, origin_type, source)
               VALUES (?, 'NIFTY', 'S3', 23000.0, 'SHORT',
                       'CE', 100.0, 1, ?, ?, 'PAPER')""",
            (trade_id, status, origin_type),
        )
        await db.commit()


# ===========================================================================
# 1. DB CRUD helpers
# ===========================================================================

@pytest.mark.asyncio
async def test_get_row_risk_controls_returns_none_when_absent():
    from db.models import get_row_risk_controls
    result = await get_row_risk_controls("nonexistent-trade-id")
    assert result is None


@pytest.mark.asyncio
async def test_upsert_and_get_round_trip():
    from db.models import upsert_row_risk_controls, get_row_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    result = await upsert_row_risk_controls(tid, sl=-500.0, target=1000.0)
    assert result["sl"] == -500.0
    assert result["target"] == 1000.0
    assert result["updated_at"] is not None

    fetched = await get_row_risk_controls(tid)
    assert fetched is not None
    assert fetched["sl"] == -500.0
    assert fetched["target"] == 1000.0


@pytest.mark.asyncio
async def test_upsert_sl_zero():
    from db.models import upsert_row_risk_controls, get_row_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await upsert_row_risk_controls(tid, sl=0.0, target=None)
    r = await get_row_risk_controls(tid)
    assert r["sl"] == 0.0
    assert r["target"] is None


@pytest.mark.asyncio
async def test_upsert_sl_negative():
    from db.models import upsert_row_risk_controls, get_row_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await upsert_row_risk_controls(tid, sl=-9999.99, target=None)
    r = await get_row_risk_controls(tid)
    assert r["sl"] == pytest.approx(-9999.99)


@pytest.mark.asyncio
async def test_upsert_idempotent_update():
    """Second upsert updates sl/target, doesn't create duplicate."""
    from db.models import upsert_row_risk_controls, get_row_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await upsert_row_risk_controls(tid, sl=-100.0, target=200.0)
    await upsert_row_risk_controls(tid, sl=-50.0, target=500.0)
    r = await get_row_risk_controls(tid)
    assert r["sl"] == -50.0
    assert r["target"] == 500.0


@pytest.mark.asyncio
async def test_delete_clears_controls():
    from db.models import upsert_row_risk_controls, delete_row_risk_controls, get_row_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await upsert_row_risk_controls(tid, sl=-100.0, target=500.0)
    await delete_row_risk_controls(tid)
    r = await get_row_risk_controls(tid)
    assert r is None


@pytest.mark.asyncio
async def test_delete_noop_when_absent():
    """Deleting a non-existent trade_id must not raise."""
    from db.models import delete_row_risk_controls
    await delete_row_risk_controls("does-not-exist")  # must not raise


@pytest.mark.asyncio
async def test_load_all_returns_bulk_map():
    from db.models import upsert_row_risk_controls, load_all_row_risk_controls
    tid1 = f"trade-{uuid.uuid4()}"
    tid2 = f"trade-{uuid.uuid4()}"
    await upsert_row_risk_controls(tid1, sl=-100.0, target=500.0)
    await upsert_row_risk_controls(tid2, sl=0.0, target=250.0)
    result = await load_all_row_risk_controls()
    assert tid1 in result
    assert tid2 in result
    assert result[tid1]["sl"] == -100.0
    assert result[tid1]["target"] == 500.0
    assert result[tid2]["sl"] == 0.0


@pytest.mark.asyncio
async def test_load_all_empty_when_no_rows():
    from db.models import load_all_row_risk_controls
    result = await load_all_row_risk_controls()
    assert isinstance(result, dict)
    assert len(result) == 0


# ===========================================================================
# 2. _validate_risk_value — synchronous
# ===========================================================================

def _validate(value, field, positive_only):
    from app.routes.strategy_routes import _validate_risk_value
    return _validate_risk_value(value, field=field, positive_only=positive_only)


def test_validate_sl_negative_accepted():
    assert _validate(-500.0, "sl", False) == pytest.approx(-500.0)


def test_validate_sl_zero_accepted():
    assert _validate(0.0, "sl", False) == pytest.approx(0.0)


def test_validate_sl_positive_accepted():
    assert _validate(1000.0, "sl", False) == pytest.approx(1000.0)


def test_validate_target_positive_accepted():
    assert _validate(500.0, "target", True) == pytest.approx(500.0)


def test_validate_target_zero_rejected():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(0.0, "target", True)
    assert exc_info.value.status_code == 400


def test_validate_target_negative_rejected():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(-1.0, "target", True)
    assert exc_info.value.status_code == 400


def test_validate_nan_rejected_sl():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(float("nan"), "sl", False)
    assert exc_info.value.status_code == 400


def test_validate_nan_rejected_target():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(float("nan"), "target", True)
    assert exc_info.value.status_code == 400


def test_validate_positive_infinity_rejected():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(math.inf, "sl", False)
    assert exc_info.value.status_code == 400


def test_validate_negative_infinity_rejected():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        _validate(-math.inf, "target", True)
    assert exc_info.value.status_code == 400


def test_validate_none_passes_through():
    assert _validate(None, "sl", False) is None
    assert _validate(None, "target", True) is None


# ===========================================================================
# 3. _require_active_signal_trade guard — async, needs DB
# ===========================================================================

@pytest.mark.asyncio
async def test_unknown_trade_id_raises_404():
    from fastapi import HTTPException
    from app.routes.strategy_routes import _require_active_signal_trade
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_signal_trade("unknown-trade-xyz")
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_manual_trade_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import _require_active_signal_trade
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="MANUAL", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_signal_trade(tid)
    assert exc_info.value.status_code == 400
    assert "SIGNAL" in exc_info.value.detail


@pytest.mark.asyncio
async def test_test_origin_raises_400():
    """TEST origin_type should also be rejected (not SIGNAL)."""
    from fastapi import HTTPException
    from app.routes.strategy_routes import _require_active_signal_trade
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="TEST", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_signal_trade(tid)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_closed_signal_trade_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import _require_active_signal_trade
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="CLOSED")
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_signal_trade(tid)
    assert exc_info.value.status_code == 400
    assert "ACTIVE" in exc_info.value.detail


@pytest.mark.asyncio
async def test_cancelled_signal_trade_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import _require_active_signal_trade
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="CANCELLED")
    with pytest.raises(HTTPException) as exc_info:
        await _require_active_signal_trade(tid)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_active_signal_trade_passes():
    from app.routes.strategy_routes import _require_active_signal_trade
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    result = await _require_active_signal_trade(tid)
    assert result["trade_id"] == tid


# ===========================================================================
# 4. GET/PUT/DELETE endpoint contracts (call route handlers directly)
# ===========================================================================

@pytest.mark.asyncio
async def test_get_endpoint_returns_null_when_no_controls():
    from app.routes.strategy_routes import get_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    result = await get_trade_risk_controls(tid)
    assert result == {"tradeId": tid, "sl": None, "target": None, "updatedAt": None}


@pytest.mark.asyncio
async def test_put_endpoint_stores_and_returns_values():
    from app.routes.strategy_routes import put_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    req = SimpleNamespace(sl=-300.0, target=800.0)
    result = await put_trade_risk_controls(tid, req)
    assert result["tradeId"] == tid
    assert result["sl"] == -300.0
    assert result["target"] == 800.0
    assert result["updatedAt"] is not None


@pytest.mark.asyncio
async def test_put_then_get_round_trip():
    from app.routes.strategy_routes import put_trade_risk_controls, get_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    await put_trade_risk_controls(tid, SimpleNamespace(sl=-100.0, target=500.0))
    fetched = await get_trade_risk_controls(tid)
    assert fetched["sl"] == -100.0
    assert fetched["target"] == 500.0


@pytest.mark.asyncio
async def test_put_unknown_trade_raises_404():
    from fastapi import HTTPException
    from app.routes.strategy_routes import put_trade_risk_controls
    with pytest.raises(HTTPException) as exc_info:
        await put_trade_risk_controls("no-such-trade", SimpleNamespace(sl=-100.0, target=500.0))
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_put_target_zero_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import put_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await put_trade_risk_controls(tid, SimpleNamespace(sl=None, target=0.0))
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_put_target_negative_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import put_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await put_trade_risk_controls(tid, SimpleNamespace(sl=None, target=-1.0))
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_put_nan_sl_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import put_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await put_trade_risk_controls(tid, SimpleNamespace(sl=float("nan"), target=500.0))
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_put_inf_target_raises_400():
    from fastapi import HTTPException
    from app.routes.strategy_routes import put_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    with pytest.raises(HTTPException) as exc_info:
        await put_trade_risk_controls(tid, SimpleNamespace(sl=None, target=math.inf))
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_delete_endpoint_clears_controls():
    from app.routes.strategy_routes import put_trade_risk_controls, delete_trade_risk_controls, get_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    await put_trade_risk_controls(tid, SimpleNamespace(sl=-100.0, target=500.0))
    del_result = await delete_trade_risk_controls(tid)
    assert del_result == {"tradeId": tid, "sl": None, "target": None, "updatedAt": None}
    # After delete, GET must return nulls
    get_result = await get_trade_risk_controls(tid)
    assert get_result["sl"] is None and get_result["target"] is None


@pytest.mark.asyncio
async def test_delete_unknown_trade_raises_404():
    from fastapi import HTTPException
    from app.routes.strategy_routes import delete_trade_risk_controls
    with pytest.raises(HTTPException) as exc_info:
        await delete_trade_risk_controls("no-such-trade")
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_put_sl_null_target_only():
    """Partial update: only target set, sl=None."""
    from app.routes.strategy_routes import put_trade_risk_controls, get_trade_risk_controls
    tid = f"trade-{uuid.uuid4()}"
    await _insert_trade(tid, origin_type="SIGNAL", status="ACTIVE")
    await put_trade_risk_controls(tid, SimpleNamespace(sl=None, target=750.0))
    result = await get_trade_risk_controls(tid)
    assert result["sl"] is None
    assert result["target"] == 750.0
