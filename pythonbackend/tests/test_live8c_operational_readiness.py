"""LIVE-8C — operational readiness: instruments master status, broker session
truth (registry), and egress-IP verification. All offline/injected. LIVE stays
blocked (no capability change, no kill-switch change, no broker mutation)."""
from __future__ import annotations

import pytest

from app.services import m2_preflight as m2
from app.services import broker_registry as br
from app.services import live_readiness as rd


# ════════════ Phase 3 — egress IP (match / mismatch / service unavailable) ════
def test_ip_default_match(monkeypatch):
    monkeypatch.delenv(m2.EXPECTED_EGRESS_IP_VAR, raising=False)
    monkeypatch.delenv(m2.EXPECTED_EGRESS_ALLOWLIST_VAR, raising=False)
    r = m2.egress_ip_proof(fetch_ip=lambda: m2.EXPECTED_ZERODHA_WHITELIST_IP)
    assert r["match"] is True and r["allowlist"] == [m2.EXPECTED_ZERODHA_WHITELIST_IP]


def test_ip_env_single_match(monkeypatch):
    monkeypatch.setenv(m2.EXPECTED_EGRESS_IP_VAR, "9.9.9.9")
    r = m2.egress_ip_proof(fetch_ip=lambda: "9.9.9.9")
    assert r["match"] is True and r["expectedIp"] == "9.9.9.9"


def test_ip_env_allowlist_match(monkeypatch):
    monkeypatch.delenv(m2.EXPECTED_EGRESS_IP_VAR, raising=False)
    monkeypatch.setenv(m2.EXPECTED_EGRESS_ALLOWLIST_VAR, "1.1.1.1, 2.2.2.2 ,3.3.3.3")
    r = m2.egress_ip_proof(fetch_ip=lambda: "2.2.2.2")
    assert r["match"] is True and set(r["allowlist"]) == {"1.1.1.1", "2.2.2.2", "3.3.3.3"}


def test_ip_mismatch(monkeypatch):
    monkeypatch.setenv(m2.EXPECTED_EGRESS_ALLOWLIST_VAR, "1.1.1.1,2.2.2.2")
    r = m2.egress_ip_proof(fetch_ip=lambda: "9.9.9.9")
    assert r["match"] is False


def test_ip_service_unavailable_fail_closed():
    def _boom():
        raise ConnectionError("ipify down")
    r = m2.egress_ip_proof(fetch_ip=_boom)
    assert r["match"] is False and r["egressIp"] is None and r["error"] == "ConnectionError"


# ════════════ Phase 2 — broker session (valid / expired / missing / stale) ════
def _registry(monkeypatch, accounts):
    monkeypatch.setattr(br, "_load", lambda: {"accounts": accounts})


def _acct(**kw):
    base = {"id": "A1", "enabled": True, "broker": "ZERODHA",
            "roles": {"strategyExecution": True}, "apiKey": "k", "accessToken": "t",
            "clientId": "C1", "tokenStatus": "VALID"}
    base.update(kw)
    return base


def test_session_valid_fresh_connected(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    _registry(monkeypatch, [_acct(tokenStatus="VALID", lastValidatedAt=now)])
    s = br.get_strategy_execution_session_status()
    assert s["connected"] is True and s["tokenStatus"] == "VALID" and s["validationFresh"] is True


def test_session_expired_not_connected(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    _registry(monkeypatch, [_acct(tokenStatus="EXPIRED", lastValidatedAt=now)])
    s = br.get_strategy_execution_session_status()
    assert s["connected"] is False and s["tokenStatus"] == "EXPIRED"


def test_session_missing_account(monkeypatch):
    _registry(monkeypatch, [])
    s = br.get_strategy_execution_session_status()
    assert s["present"] is False and s["connected"] is False and s["tokenStatus"] == "MISSING"


def test_session_stale_prior_day_not_connected(monkeypatch):
    # VALID but validated long ago (prior IST day) → not fresh → not connected.
    _registry(monkeypatch, [_acct(tokenStatus="VALID", lastValidatedAt="2000-01-01T00:00:00+00:00")])
    s = br.get_strategy_execution_session_status()
    assert s["validationFresh"] is False and s["connected"] is False


# ════════════ Phase 1 — instrument master gate (fail-closed) ══════════════════
@pytest.mark.asyncio
async def test_readiness_instrument_master_missing_blocks(monkeypatch):
    # resolver reports not-ready → instrumentMasterReady False → blocker.
    from app.adapters import zerodha_resolver as zr
    monkeypatch.setattr(zr, "resolver_readiness",
                        lambda *a, **k: {"status": "BLOCKED", "masterPresent": False,
                                         "rowCount": 0, "ageHours": None, "stale": None,
                                         "reason": "ZERODHA_INSTRUMENT_MASTER_MISSING"})
    r = await rd.evaluate_live_readiness()
    assert any("instrumentMasterReady" in b for b in r["blockers"])
    assert r["evidence"]["instrumentMaster"]["masterPresent"] is False


@pytest.mark.asyncio
async def test_readiness_instrument_master_stale_blocks(monkeypatch):
    from app.adapters import zerodha_resolver as zr
    monkeypatch.setattr(zr, "resolver_readiness",
                        lambda *a, **k: {"status": "READY", "masterPresent": True,
                                         "rowCount": 5000, "ageHours": 99.0, "stale": True,
                                         "reason": None})
    r = await rd.evaluate_live_readiness()
    assert any("instrumentMasterReady" in b for b in r["blockers"])


@pytest.mark.asyncio
async def test_readiness_instrument_master_ready_clears(monkeypatch):
    from app.adapters import zerodha_resolver as zr
    monkeypatch.setattr(zr, "resolver_readiness",
                        lambda *a, **k: {"status": "READY", "masterPresent": True,
                                         "rowCount": 5000, "ageHours": 1.0, "stale": False,
                                         "reason": None})
    r = await rd.evaluate_live_readiness()
    assert not any("instrumentMasterReady" in b for b in r["blockers"])
