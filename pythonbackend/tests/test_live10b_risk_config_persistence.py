"""LIVE-10B — persisted risk config authority + UI/API + lot ceiling.

Proves: persistence survives restart; runtime gate + readiness + get_risk_config all
read the SAME single authority (the store); lot ceiling blocks; env is bootstrap
fallback only. Offline; LIVE stays blocked (no capability/kill-switch change)."""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import live_risk_config as lrc
from app.services import live_risk_enforcement as lre
from app.services import live_readiness as rd


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Isolate the persisted store to a temp file + clear bootstrap env."""
    path = tmp_path / "live_risk_config.json"
    monkeypatch.setattr(lrc, "_store_path", lambda: path)
    for env in lrc._ENV.values():
        monkeypatch.delenv(env, raising=False)
    return path


VALID = {"dailyMtmLimit": 7500, "dailyLossLimit": 7500,
         "maxLotsPerOrder": 2, "maxOpenLiveOrders": 1}


# ════════════ Persistence + validation + audit ════════════
def test_save_then_load_roundtrip_with_audit(store):
    saved = lrc.save_risk_config_store(VALID, updated_by="tester")
    assert saved["values"]["dailyMtmLimit"] == 7500.0
    assert saved["updatedAt"] and saved["updatedBy"] == "tester"
    assert store.exists()
    loaded = lrc.load_risk_config_store()
    assert loaded["values"]["maxLotsPerOrder"] == 2


def test_save_invalid_fails_closed_nothing_written(store):
    with pytest.raises(ValueError):
        lrc.save_risk_config_store({**VALID, "maxOpenLiveOrders": 0})  # < 1
    assert not store.exists()  # fail-closed: no partial write


def test_get_risk_config_reads_store(store):
    lrc.save_risk_config_store(VALID)
    rc = lrc.get_risk_config()
    assert rc["riskLimitsConfigured"] is True and rc["source"] == "store"
    assert rc["values"]["dailyMtmLimit"] == 7500.0 and rc["updatedAt"]


def test_persistence_survives_restart(store):
    # "Restart" = a fresh read of the same store file (no in-memory state).
    lrc.save_risk_config_store(VALID)
    import importlib
    importlib.reload(lrc)
    # re-point the reloaded module's store path at the same file
    import app.services.live_risk_config as lrc2
    orig = lrc2._store_path
    lrc2._store_path = lambda: store
    try:
        rc = lrc2.get_risk_config()
        assert rc["riskLimitsConfigured"] is True
        assert rc["values"]["maxLotsPerOrder"] == 2
    finally:
        lrc2._store_path = orig


def test_env_is_bootstrap_fallback_when_no_store(tmp_path, monkeypatch):
    monkeypatch.setattr(lrc, "_store_path", lambda: tmp_path / "absent.json")
    for env in lrc._ENV.values():
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("LIVE_DAILY_MTM_LIMIT", "5000")
    monkeypatch.setenv("LIVE_DAILY_LOSS_LIMIT", "5000")
    monkeypatch.setenv("LIVE_MAX_LOTS_PER_ORDER", "1")
    monkeypatch.setenv("LIVE_MAX_OPEN_LIVE_ORDERS", "1")
    rc = lrc.get_risk_config()
    assert rc["source"] == "env" and rc["riskLimitsConfigured"] is True


# ════════════ Single authority: gate + readiness + config agree ════════════
@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "r10b.db")
    await dbase.init_db()
    return dbase


@pytest.mark.asyncio
async def test_single_authority_gate_and_readiness(store, db_ready):
    lrc.save_risk_config_store(VALID)
    # readiness reads the store
    r = await rd.evaluate_live_readiness()
    assert r["evidence"]["riskLimitsConfigured"] is True
    assert r["evidence"]["riskEnforced"] is True
    # runtime gate reads the SAME store
    limits = lre._risk_limits()
    assert limits["dailyMtmLimit"] == 7500.0 and limits["maxLotsPerOrder"] == 2


# ════════════ Lot ceiling enforcement (LIVE-10B) ════════════
def _state(mtm=0.0, realized_loss=0.0, open_orders=0):
    async def _p(_g):
        return {"mtm": mtm, "realized_loss": realized_loss, "open_orders": open_orders}
    return _p


@pytest.mark.asyncio
async def test_lots_exceed_ceiling_blocks(store):
    lrc.save_risk_config_store({**VALID, "maxLotsPerOrder": 2})
    r = await lre.evaluate_runtime_risk(lots=3, state_provider=_state())
    assert r["blocked"] is True and r["reason"] == lre.RISK_MAX_LOTS_PER_ORDER_EXCEEDED


@pytest.mark.asyncio
async def test_lots_within_ceiling_allowed(store):
    lrc.save_risk_config_store({**VALID, "maxLotsPerOrder": 2})
    r = await lre.evaluate_runtime_risk(lots=2, state_provider=_state())
    assert r["blocked"] is False


@pytest.mark.asyncio
async def test_lots_absent_skips_ceiling(store):
    lrc.save_risk_config_store({**VALID, "maxLotsPerOrder": 2})
    r = await lre.evaluate_runtime_risk(lots=None, state_provider=_state())
    assert r["blocked"] is False  # ceiling not applicable when caller omits lots


@pytest.mark.asyncio
async def test_config_missing_blocks_when_no_store_no_env(tmp_path, monkeypatch):
    monkeypatch.setattr(lrc, "_store_path", lambda: tmp_path / "absent.json")
    for env in lrc._ENV.values():
        monkeypatch.delenv(env, raising=False)
    r = await lre.evaluate_runtime_risk(lots=1, state_provider=_state())
    assert r["blocked"] is True and r["reason"] == lre.RISK_CONFIG_MISSING
