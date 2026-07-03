"""M2 proof + risk-config wiring into readiness. Offline; no broker call; no
capability flip. Production stays NO-GO (capability/env/kill closed).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from app.services import live_readiness as rd
from app.services import live_risk_config as rc
from app.services import m2_proof
from app.services import m2_preflight as m2


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "m2pw.db")
    await dbase.init_db()
    return dbase


@pytest.fixture(autouse=True)
def _isolate_proof(tmp_path, monkeypatch):
    # isolate the proof artifact + clear all risk env so every test starts clean
    monkeypatch.setattr(m2_proof, "_proof_path", lambda: tmp_path / "m2_proof.json")
    # Isolate the persisted risk-config store to an absent temp file so env is the
    # authority (store > env otherwise lets a developer-machine config shadow these
    # env-driven assertions).
    monkeypatch.setattr(rc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    for v in ("LIVE_DAILY_MTM_LIMIT", "LIVE_DAILY_LOSS_LIMIT",
              "LIVE_MAX_LOTS_PER_ORDER", "LIVE_MAX_OPEN_LIVE_ORDERS"):
        monkeypatch.delenv(v, raising=False)
    yield


def _set_risk(monkeypatch, mtm="7500", loss="7500", lots="1", openn="1"):
    monkeypatch.setenv("LIVE_DAILY_MTM_LIMIT", mtm)
    monkeypatch.setenv("LIVE_DAILY_LOSS_LIMIT", loss)
    monkeypatch.setenv("LIVE_MAX_LOTS_PER_ORDER", lots)
    monkeypatch.setenv("LIVE_MAX_OPEN_LIVE_ORDERS", openn)


# ── Risk config ──────────────────────────────────────────────────────────────

def test_risk_missing_is_none():
    r = rc.get_risk_config()
    assert r["dailyMtmLimitConfigured"] is None and r["riskLimitsConfigured"] is None


def test_risk_invalid_is_false(monkeypatch):
    _set_risk(monkeypatch, lots="0")  # lots must be >0
    r = rc.get_risk_config()
    assert r["maxLotsPerOrderConfigured"] is False and r["riskLimitsConfigured"] is False


def test_risk_valid_is_true(monkeypatch):
    _set_risk(monkeypatch)
    r = rc.get_risk_config()
    assert r["riskLimitsConfigured"] is True and r["values"]["maxLotsPerOrder"] == 1


@pytest.mark.asyncio
async def test_readiness_autosources_risk(db_ready, monkeypatch):
    _set_risk(monkeypatch)
    r = await rd.evaluate_live_readiness()
    # risk blockers gone…
    assert not any("dailyMtmLimitConfigured" in b for b in r["blockers"])
    assert not any("riskLimitsConfigured" in b for b in r["blockers"])
    # …but still NO-GO (capability/env/kill closed)
    assert r["liveReady"] is False


@pytest.mark.asyncio
async def test_readiness_risk_missing_blocks(db_ready):
    r = await rd.evaluate_live_readiness()
    assert any("dailyMtmLimitConfigured" in b for b in r["blockers"])


# ── M2 proof artifact ────────────────────────────────────────────────────────

_GOOD_PROOF = {"tokenValid": True, "brokerSessionReady": True, "staticIpv4Ok": True,
               "brokerValidationRecent": True, "source": "test",
               "observedIp": "72.60.202.180", "expectedIp": "72.60.202.180",
               "access_token": "SECRET", "api_key": "SECRET"}


def test_proof_write_strips_secrets():
    saved = m2_proof.write_proof(dict(_GOOD_PROOF))
    assert "access_token" not in saved and "api_key" not in saved
    txt = Path(m2_proof._proof_path()).read_text()
    assert "SECRET" not in txt and saved["readOnly"] is True


def test_fresh_proof_loads():
    m2_proof.write_proof(dict(_GOOD_PROOF))
    assert m2_proof.load_fresh_proof() is not None


def test_stale_proof_blocked(monkeypatch):
    m2_proof.write_proof(dict(_GOOD_PROOF))
    # force staleness
    monkeypatch.setattr(m2_proof, "proof_age_seconds", lambda p: m2_proof.PROOF_TTL_SECONDS + 100)
    assert m2_proof.load_fresh_proof() is None


def test_failed_proof_blocked():
    bad = dict(_GOOD_PROOF); bad["tokenValid"] = False
    m2_proof.write_proof(bad)
    assert m2_proof.load_fresh_proof() is None


@pytest.mark.asyncio
async def test_readiness_sources_session_from_registry(db_ready, monkeypatch):
    # LIVE-8C P2: token/validation truth comes from the LIVE registry session status
    # (output of the real validate_zerodha_profile call). LIVE-17: brokerSessionReady
    # is now the Broker Capability Authority's verdict (login AND protected
    # orderbook/tradebook/positions), NOT the registry `connected` flag — so patch both
    # to clear the session blockers.
    from app.services import broker_registry as br
    from app.services import broker_capability_authority as cap_auth
    monkeypatch.setattr(br, "get_strategy_execution_session_status",
                        lambda: {"present": True, "connected": True, "tokenStatus": "VALID",
                                 "lastValidatedAt": "x", "validationStaleHours": 0.0,
                                 "validationFresh": True, "clientId": "C"})
    monkeypatch.setattr(cap_auth, "is_broker_live_ready", lambda *a, **k: True)
    r = await rd.evaluate_live_readiness()
    for k in ("tokenValid", "brokerSessionReady", "brokerValidationRecent"):
        assert not any(f"UNKNOWN_{k}" in b or f"NOT_READY_{k}" in b for b in r["blockers"]), k
    assert r["liveReady"] is False  # still NO-GO (capability/kill-switch/IP/master/etc.)


@pytest.mark.asyncio
async def test_readiness_no_session_blocks(db_ready, monkeypatch):
    # No registry session → tokenStatus MISSING → token blocker (fail-closed).
    from app.services import broker_registry as br
    monkeypatch.setattr(br, "get_strategy_execution_session_status",
                        lambda: {"present": False, "connected": False, "tokenStatus": "MISSING",
                                 "lastValidatedAt": None, "validationStaleHours": None,
                                 "validationFresh": False, "clientId": None})
    r = await rd.evaluate_live_readiness()
    assert any("tokenValid" in b for b in r["blockers"])


# ── recon/poller health ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_recon_poller_health_clean_db_off(db_ready, monkeypatch):
    monkeypatch.delenv("LIVE_LIFECYCLE_RUNTIME_ENABLED", raising=False)
    r = await rd.evaluate_live_readiness()
    assert r["evidence"]["reconLoopHealthyOrOff"] is True
    assert r["evidence"]["pollerHealthy"] is True


@pytest.mark.asyncio
async def test_recon_health_active_order_off_blocks(db_ready, monkeypatch):
    monkeypatch.delenv("LIVE_LIFECYCLE_RUNTIME_ENABLED", raising=False)
    import db.live_models as lm
    await lm.insert_live_order({"id": "A1", "status": "CREATED", "execution_broker": "ZERODHA",
                                "broker_symbol": "X", "order_side": "BUY", "requested_qty": 65})
    await lm.update_live_order_status("A1", "ACKNOWLEDGED", enforce_transition=False)
    r = await rd.evaluate_live_readiness()
    assert r["evidence"]["reconLoopHealthyOrOff"] is False


# ── M2 preflight build_and_write_proof (mocked) ──────────────────────────────

def test_build_and_write_proof_mocked(monkeypatch):
    monkeypatch.setattr(m2, "egress_ip_proof",
                        lambda **k: {"match": True, "egressIp": "72.60.202.180", "expectedIp": "72.60.202.180"})
    monkeypatch.setattr(m2, "readonly_broker_proof",
                        lambda **k: {"ok": True, "tokenSource": "BROKER_REGISTRY", "orders": 0, "trades": 0})
    status = m2.build_and_write_proof()
    assert status["state"] == "FRESH"
    txt = Path(m2_proof._proof_path()).read_text()
    assert "SECRET" not in txt and "access_token" not in txt


def test_capability_still_false():
    import importlib
    from app.adapters import zerodha_live_adapter as zla
    importlib.reload(zla)
    assert zla.live_send_allowed() is False
