"""LIVE-14 — runtime readiness injection into ExecutionService.

Proves the execution path consumes the SAME runtime facts the UI/orchestrator use
(market_data_fresh, day_open_ok, static_ipv4_ok) via the single shared collector,
emits NO network call at submit time (cached static-IP proof), stays fail-closed,
and maps blockers to explicit operator reasons (never a bare UNKNOWN_*).

Scenario A — all green → READY.
Scenario B — market data stale → MARKET_DATA_STALE.
Scenario C — day open missing → DAY_OPEN_NOT_AVAILABLE.
Scenario D — static IP invalid → STATIC_IP_NOT_ALLOWED.
Offline; no broker call; no real order.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from app.services import m2_proof
from app.services.live_readiness import collect_runtime_readiness_facts
from app.services.execution_service import ExecutionService, _map_block_reasons
from app.strategy.strategy_runner import MARKET_TZ


def _fresh_runner(*, age_s: int = 5, day_open: float | None = 395.0, confirmed: bool = True):
    ldr = dt.datetime.now(MARKET_TZ) - dt.timedelta(seconds=age_s)
    strike = SimpleNamespace(day_open=day_open, day_open_confirmed=confirmed)
    return SimpleNamespace(
        state=SimpleNamespace(engine_running=True, last_data_received_at=ldr),
        strikes={"S3": strike},
        paper_execution_adapter=SimpleNamespace(),
    )


# ── collector: runtime facts come from the runner the service already holds ──
def test_collector_market_data_fresh_and_day_open_from_runner():
    f = collect_runtime_readiness_facts(runner=_fresh_runner(age_s=10), allow_network_egress=False)
    assert f["market_data_fresh"] is True
    assert f["day_open_ok"] is True


def test_collector_market_data_stale_when_age_over_360():
    f = collect_runtime_readiness_facts(runner=_fresh_runner(age_s=400), allow_network_egress=False)
    assert f["market_data_fresh"] is False


def test_collector_day_open_false_when_unconfirmed():
    f = collect_runtime_readiness_facts(runner=_fresh_runner(confirmed=False), allow_network_egress=False)
    assert f["day_open_ok"] is False


def test_collector_no_network_egress_on_submit_path(monkeypatch):
    """allow_network_egress=False (the submit path) must NEVER call egress_ip_proof."""
    import app.services.m2_preflight as pre
    calls = {"n": 0}

    def _spy(*a, **k):
        calls["n"] += 1
        return {"match": True, "error": None}
    monkeypatch.setattr(pre, "egress_ip_proof", _spy)
    collect_runtime_readiness_facts(runner=_fresh_runner(), allow_network_egress=False)
    assert calls["n"] == 0


def test_collector_static_ip_from_cached_fresh_proof():
    m2_proof.clear_proof()
    m2_proof.write_proof({"tokenValid": True, "brokerSessionReady": True,
                          "staticIpv4Ok": True, "brokerValidationRecent": True})
    try:
        f = collect_runtime_readiness_facts(runner=_fresh_runner(), allow_network_egress=False)
        assert f["static_ipv4_ok"] is True
    finally:
        m2_proof.clear_proof()


def test_collector_static_ip_none_when_proof_missing():
    m2_proof.clear_proof()
    f = collect_runtime_readiness_facts(runner=_fresh_runner(), allow_network_egress=False)
    assert f["static_ipv4_ok"] is None


# ── reason mapping (scenarios B/C/D), never UNKNOWN when value available ──
def test_map_reasons_b_c_d():
    assert _map_block_reasons(["NOT_READY_marketDataFresh"]) == ["MARKET_DATA_STALE"]
    assert _map_block_reasons(["UNKNOWN_dayOpenOk"]) == ["DAY_OPEN_NOT_AVAILABLE"]
    assert _map_block_reasons(["NOT_READY_staticIpv4Ok"]) == ["STATIC_IP_NOT_ALLOWED"]


def test_map_reasons_broker_session():
    assert _map_block_reasons(["NOT_READY_tokenValid"]) == ["BROKER_SESSION_EXPIRED"]


def test_map_reasons_passthrough_unmapped():
    assert _map_block_reasons(["EXECUTION_NOT_ARMED", "KILL_SWITCH:X"]) == \
        ["EXECUTION_NOT_ARMED", "KILL_SWITCH:X"]


def test_map_reasons_never_emit_bare_unknown():
    out = _map_block_reasons(["UNKNOWN_staticIpv4Ok", "UNKNOWN_marketDataFresh", "UNKNOWN_dayOpenOk"])
    assert out == ["STATIC_IP_NOT_ALLOWED", "MARKET_DATA_STALE", "DAY_OPEN_NOT_AVAILABLE"]
    assert not any("UNKNOWN" in r for r in out)


# ── _readiness_ok end-to-end: scenarios A–D (verdict mocked; injection real) ──
def _svc():
    return ExecutionService(_fresh_runner())


def _patch_verdict(monkeypatch, allowed: bool, blockers: list[str]):
    async def _v(**kw):
        return {"strategyRunnerLiveAllowed": allowed, "blockers": blockers}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _v)


@pytest.mark.asyncio
async def test_scenarioA_all_green_ready(monkeypatch):
    _patch_verdict(monkeypatch, True, [])
    ok, reasons = await _svc()._readiness_ok()
    assert ok is True and reasons == []


@pytest.mark.asyncio
async def test_scenarioB_market_data_stale(monkeypatch):
    _patch_verdict(monkeypatch, False, ["NOT_READY_marketDataFresh"])
    ok, reasons = await _svc()._readiness_ok()
    assert ok is False and reasons == ["MARKET_DATA_STALE"]


@pytest.mark.asyncio
async def test_scenarioC_day_open_missing(monkeypatch):
    _patch_verdict(monkeypatch, False, ["UNKNOWN_dayOpenOk"])
    ok, reasons = await _svc()._readiness_ok()
    assert ok is False and reasons == ["DAY_OPEN_NOT_AVAILABLE"]


@pytest.mark.asyncio
async def test_scenarioD_static_ip_invalid(monkeypatch):
    _patch_verdict(monkeypatch, False, ["NOT_READY_staticIpv4Ok"])
    ok, reasons = await _svc()._readiness_ok()
    assert ok is False and reasons == ["STATIC_IP_NOT_ALLOWED"]
