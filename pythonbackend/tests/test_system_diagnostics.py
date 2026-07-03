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
    from datetime import datetime, timezone
    _patch_all(monkeypatch,
               recon={"status": "MANUAL_INTERVENTION_REQUIRED",
                      "blocking_reasons": ["ZERODHA_TRADING_APIS_UNAUTHORIZED"],
                      "checked_at": datetime.now(timezone.utc).isoformat()},  # current session → real blocker
               readiness=_readiness(live_ready=False, blockers=["NOT_READY_brokerSessionReady"]))
    out = await sd.system_diagnostics("NIFTY")
    recon = _by(out["data"]["components"], "Reconciliation")
    ready = _by(out["data"]["components"], "Readiness")
    assert recon["status"] == "BLOCKED"
    assert recon["reason"] == "ZERODHA_TRADING_APIS_UNAUTHORIZED"
    assert ready["status"] == "BLOCKED"
    assert ready["evidence"]["staticIp"]["match"] is True  # from readiness authority, verbatim


@pytest.mark.asyncio
async def test_no_reconciliation_state_is_not_run_not_clean(monkeypatch):
    # LIVE-19 — a never-run reconciliation must NOT read as CLEAN/OK (the submit gate
    # fails closed on a missing row). Diagnostics shows NOT_RUN (WARN), never a
    # fabricated CLEAN.
    _patch_all(monkeypatch, recon=None)
    out = await sd.system_diagnostics("NIFTY")
    recon = _by(out["data"]["components"], "Reconciliation")
    assert recon["status"] == "WARN" and recon["reason"] == "NOT_RUN"


@pytest.mark.asyncio
async def test_strategy_surfaces_last_signal_and_rejection(monkeypatch):
    _patch_all(monkeypatch)
    out = await sd.system_diagnostics("NIFTY")
    strat = _by(out["data"]["components"], "Strategy")
    assert strat["evidence"]["lastSignal"] == "SHORT"
    assert strat["evidence"]["lastRejection"] == "RECONCILIATION_STATE_BLOCKING"
    assert strat["evidence"]["lastEvaluatedBar"] == 42


# ── LIVE-19: reconciliation lifecycle — current vs historical ────────────────

def _now_utc_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


_PRIOR_SESSION = "2020-01-01T03:45:00+00:00"  # a definitively past IST session


@pytest.mark.asyncio
async def test_recon_current_session_manual_is_blocked(monkeypatch):
    _patch_all(monkeypatch, recon={
        "status": "MANUAL_INTERVENTION_REQUIRED",
        "blocking_reasons": ["ZERODHA_TRADING_APIS_UNAUTHORIZED"],
        "checked_at": _now_utc_iso()})
    out = await sd.system_diagnostics("NIFTY")
    r = _by(out["data"]["components"], "Reconciliation")
    assert r["status"] == "BLOCKED"
    assert r["reason"] == "ZERODHA_TRADING_APIS_UNAUTHORIZED"
    assert r["evidence"]["currentSession"] is True


@pytest.mark.asyncio
async def test_recon_prior_session_blocker_is_historical_not_blocked(monkeypatch):
    # A prior-session MANUAL/REQUIRED is NOT a current blocker — the startup
    # reconciliation re-verifies it on the next LIVE start. Must not read BLOCKED.
    _patch_all(monkeypatch, recon={
        "status": "MANUAL_INTERVENTION_REQUIRED",
        "blocking_reasons": ["ZERODHA_TRADING_APIS_UNAUTHORIZED"],
        "checked_at": _PRIOR_SESSION})
    out = await sd.system_diagnostics("NIFTY")
    r = _by(out["data"]["components"], "Reconciliation")
    assert r["status"] == "WARN"
    assert r["reason"] == "LAST_SESSION_PENDING"
    assert r["evidence"]["historical"] is True


@pytest.mark.asyncio
async def test_recon_current_session_clean_is_ok(monkeypatch):
    _patch_all(monkeypatch, recon={
        "status": "CLEAN", "blocking_reasons": [], "checked_at": _now_utc_iso()})
    out = await sd.system_diagnostics("NIFTY")
    r = _by(out["data"]["components"], "Reconciliation")
    assert r["status"] == "OK" and r["reason"] == "CLEAN"


@pytest.mark.asyncio
async def test_recon_prior_session_clean_waits_for_reverify(monkeypatch):
    # Stale CLEAN — the submit gate blocks it; Diagnostics shows WAITING (re-verify),
    # NOT a false OK and NOT a hard error.
    _patch_all(monkeypatch, recon={
        "status": "CLEAN", "blocking_reasons": [], "checked_at": _PRIOR_SESSION})
    out = await sd.system_diagnostics("NIFTY")
    r = _by(out["data"]["components"], "Reconciliation")
    assert r["status"] == "WAITING"
    assert r["reason"] == "STALE_CLEAN_REVERIFY_AT_STARTUP"


# ── LIVE-19: market-closed readiness ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_market_closed_shows_waiting_not_error(monkeypatch):
    _patch_all(monkeypatch, status=_status(marketOpen=False))
    out = await sd.system_diagnostics("NIFTY")
    market = _by(out["data"]["components"], "Market")
    assert market["status"] == "WAITING"
    assert market["reason"] == "WAITING_FOR_MARKET"


@pytest.mark.asyncio
async def test_readiness_market_closed_freshness_not_a_blocker(monkeypatch):
    # Market closed + the ONLY blocker is market-data freshness → WAITING_FOR_MARKET,
    # never an error.
    _patch_all(monkeypatch,
               status=_status(marketOpen=False),
               readiness=_readiness(live_ready=False, blockers=["NOT_READY_marketDataFresh"]))
    out = await sd.system_diagnostics("NIFTY")
    ready = _by(out["data"]["components"], "Readiness")
    assert ready["status"] == "WAITING"
    assert ready["reason"] == "WAITING_FOR_MARKET"
    assert ready["evidence"]["marketGatedBlockers"] == ["NOT_READY_marketDataFresh"]


@pytest.mark.asyncio
async def test_readiness_real_blocker_still_blocks_when_market_closed(monkeypatch):
    # Safety preserved: a real non-market blocker still drives BLOCKED even when closed.
    _patch_all(monkeypatch,
               status=_status(marketOpen=False),
               readiness=_readiness(live_ready=False,
                                    blockers=["NOT_READY_brokerSessionReady", "NOT_READY_marketDataFresh"]))
    out = await sd.system_diagnostics("NIFTY")
    ready = _by(out["data"]["components"], "Readiness")
    assert ready["status"] == "BLOCKED"
    assert ready["reason"] == "NOT_READY_brokerSessionReady"


@pytest.mark.asyncio
async def test_market_open_stale_feed_still_warns(monkeypatch):
    # During market hours a stale feed is a REAL warning — market-closed leniency
    # must not apply.
    rd = _readiness()
    rd["data"]["evidence"]["marketDataFresh"] = False
    _patch_all(monkeypatch, status=_status(marketOpen=True), readiness=rd)
    out = await sd.system_diagnostics("NIFTY")
    market = _by(out["data"]["components"], "Market")
    assert market["status"] == "WARN" and market["reason"] == "FEED_STALE"
