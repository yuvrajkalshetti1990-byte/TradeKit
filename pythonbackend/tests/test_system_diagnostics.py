"""LIVE-18 — GET /api/v1/system/diagnostics is the SINGLE operational source of
truth. It AGGREGATES existing authorities (strategy status, execution orchestrator,
broker capability authority, reconciliation state, live readiness) into one
snapshot and introduces NO new evaluation. These tests prove:

  * exactly the 7 declared components are returned,
  * each row's status/reason is DERIVED FROM the authority snapshot verbatim
    (no independent recomputation), and
  * broker rows come straight from the Broker Capability Authority (login-only +
    403 protected APIs → Broker BLOCKED, matching /auth/status and reconciliation).

All authorities are monkeypatched — no DB, no broker call, offline.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.routes.system_info_routes as sd  # noqa: E402


def _broker_report(login="OK", ob="OK", tb="OK", ps="OK"):
    def cap(s, code):
        return {"status": s, "httpCode": code, "error": None if s == "OK" else "HTTP_403:TokenException",
                "timestamp": "2026-07-03T09:20:00Z"}
    caps = {
        "loginSession": cap(login, 200 if login == "OK" else None),
        "orderBook": cap(ob, 200 if ob == "OK" else 403),
        "tradeBook": cap(tb, 200 if tb == "OK" else 403),
        "positions": cap(ps, 200 if ps == "OK" else 403),
    }
    login_ok = login == "OK"
    trading_ok = ob == "OK" and tb == "OK" and ps == "OK"
    return {"broker": "ZERODHA", "capabilities": caps, "loginOk": login_ok,
            "tradingOk": trading_ok, "liveReady": login_ok and trading_ok,
            "checkedAt": "2026-07-03T09:20:01Z"}


def _status(**over):
    base = {
        "engineRunning": True, "invariant_breach": False,
        "lastDataReceivedAt": "2026-07-03T09:19:00Z", "index": "NIFTY",
        "marketOpen": True, "regime": "TRENDING", "directionalState": "SHORT",
        "barIndex": 42, "currentTime": "2026-07-03T09:18:00Z",
        "readyForNormalSignals": True, "strategyWarmingUp": False,
        "readinessReason": "READY_FOR_NORMAL_SIGNALS",
        "executionStatus": "READY", "selectedMode": "PAPER", "effectiveMode": "PAPER",
        "emergencyStop": False, "executionReason": "PAPER_OK", "executionWarnings": [],
        "strikes": {"S3": {"dayOpen": 120.5, "dayOpenSource": "BROKER_OPTION_OPEN_0915",
                            "dayOpenTimestamp": "2026-07-03T09:15:03Z"}},
    }
    base.update(over)
    return {"status": "success", "data": base}


def _readiness(live_ready=False, blockers=None):
    return {"status": "success", "data": {
        "liveReady": live_ready,
        "blockers": blockers if blockers is not None else ["NOT_READY_brokerSessionReady"],
        "killSwitchEngaged": False, "executionArmed": False,
        "evidence": {"marketDataFresh": True,
                     "egressIp": {"egressIp": "72.60.202.180", "expectedIp": "72.60.202.180", "match": True},
                     "instrumentMaster": {"status": "READY"}},
    }}


def _patch_all(monkeypatch, *, status=None, readiness=None, broker=None, recon=None):
    import app.routes.strategy_routes as sr
    import app.routes.live_readiness_routes as lr
    import app.services.broker_capability_authority as cap
    import db.live_models as lm
    import app.services.broker_registry as reg

    async def _fake_status(index="NIFTY"):
        return status if status is not None else _status()

    async def _fake_readiness():
        return readiness if readiness is not None else _readiness()

    async def _fake_recon(*a, **k):
        return recon

    monkeypatch.setattr(sr, "strategy_status", _fake_status)
    monkeypatch.setattr(lr, "live_readiness", _fake_readiness)
    monkeypatch.setattr(cap, "public_capability_report",
                        lambda *a, **k: broker if broker is not None else _broker_report())
    monkeypatch.setattr(lm, "load_reconciliation_state", _fake_recon)
    monkeypatch.setattr(reg, "get_strategy_execution_session_status",
                        lambda: {"clientId": "ZAB123"})
    # DB read helpers — offline stubs.
    async def _audit(index):
        return {"timestamp": "2026-07-03T09:18:30Z", "signal": "SHORT",
                "decision": "REJECTED", "rejection_reason": "RECONCILIATION_STATE_BLOCKING"}
    async def _ack():
        return {}
    monkeypatch.setattr(sd, "_latest_audit", _audit)
    monkeypatch.setattr(sd, "_latest_broker_ack", _ack)


def _by(items, name):
    return next(i for i in items if i["component"] == name)


@pytest.mark.asyncio
async def test_returns_exactly_seven_components(monkeypatch):
    _patch_all(monkeypatch)
    out = await sd.system_diagnostics("NIFTY")
    comps = [i["component"] for i in out["data"]["components"]]
    assert comps == ["Engine", "Market", "Strategy", "Execution",
                     "Broker", "Reconciliation", "Readiness"]
    for it in out["data"]["components"]:
        assert set(it.keys()) == {"component", "status", "reason", "evidence", "lastUpdated"}


@pytest.mark.asyncio
async def test_broker_row_is_authority_verbatim_login_only_blocked(monkeypatch):
    # Login OK but protected APIs 403 → Broker Capability Authority liveReady=False.
    # Diagnostics must mark Broker BLOCKED (same verdict as /auth/status + recon).
    _patch_all(monkeypatch, broker=_broker_report(login="OK", ob="FAILED", tb="FAILED", ps="FAILED"))
    out = await sd.system_diagnostics("NIFTY")
    broker = _by(out["data"]["components"], "Broker")
    assert broker["status"] == "BLOCKED"
    assert broker["reason"] == "LOGIN_ONLY_NOT_TRADING_AUTHORIZED"
    # capabilities passed through verbatim (not recomputed)
    assert broker["evidence"]["orderBook"]["httpCode"] == 403
    assert broker["evidence"]["loginSession"]["status"] == "OK"
    assert broker["evidence"]["clientId"] == "ZAB123"


@pytest.mark.asyncio
async def test_broker_row_live_ready_ok(monkeypatch):
    _patch_all(monkeypatch, broker=_broker_report())  # all OK
    out = await sd.system_diagnostics("NIFTY")
    broker = _by(out["data"]["components"], "Broker")
    assert broker["status"] == "OK" and broker["reason"] == "LIVE_READY"


@pytest.mark.asyncio
async def test_engine_breach_blocks(monkeypatch):
    _patch_all(monkeypatch, status=_status(invariant_breach=True))
    out = await sd.system_diagnostics("NIFTY")
    eng = _by(out["data"]["components"], "Engine")
    assert eng["status"] == "BLOCKED" and eng["reason"] == "INVARIANT_BREACH"


@pytest.mark.asyncio
async def test_reconciliation_blocking_and_readiness_nogo(monkeypatch):
    _patch_all(monkeypatch,
               recon={"state": "MANUAL_INTERVENTION_REQUIRED",
                      "blocking_reasons": ["ZERODHA_TRADING_APIS_UNAUTHORIZED"],
                      "blocking": True, "updated_at": "2026-07-03T09:17:00Z"},
               readiness=_readiness(live_ready=False, blockers=["NOT_READY_brokerSessionReady"]))
    out = await sd.system_diagnostics("NIFTY")
    recon = _by(out["data"]["components"], "Reconciliation")
    ready = _by(out["data"]["components"], "Readiness")
    assert recon["status"] == "BLOCKED"
    assert recon["reason"] == "ZERODHA_TRADING_APIS_UNAUTHORIZED"
    assert ready["status"] == "BLOCKED"
    assert ready["evidence"]["staticIp"]["match"] is True  # from readiness authority, verbatim


@pytest.mark.asyncio
async def test_no_reconciliation_state_is_clean(monkeypatch):
    _patch_all(monkeypatch, recon=None)
    out = await sd.system_diagnostics("NIFTY")
    recon = _by(out["data"]["components"], "Reconciliation")
    assert recon["status"] == "OK" and recon["reason"] == "NO_BLOCKING_STATE"


@pytest.mark.asyncio
async def test_strategy_surfaces_last_signal_and_rejection(monkeypatch):
    _patch_all(monkeypatch)
    out = await sd.system_diagnostics("NIFTY")
    strat = _by(out["data"]["components"], "Strategy")
    assert strat["evidence"]["lastSignal"] == "SHORT"
    assert strat["evidence"]["lastRejection"] == "RECONCILIATION_STATE_BLOCKING"
    assert strat["evidence"]["lastEvaluatedBar"] == 42
