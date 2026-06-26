"""LIVE-10A — operational readiness completion.

P1 master provisioning (refresh metadata + fail-closed), P2 risk single-authority
(UI→authority→gate→readiness), P4 egress config validation. All offline/injected.
LIVE stays blocked (no capability/kill-switch change, no broker order)."""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
import pytest_asyncio

from app.services import m2_preflight as m2
from app.services import live_readiness as rd

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_refresh():
    spec = importlib.util.spec_from_file_location(
        "refresh_zi", _ROOT / "scripts" / "refresh_zerodha_instruments.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_KITE_CSV = (
    "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
    "tick_size,lot_size,instrument_type,segment,exchange\n"
    "1,1,NIFTY2662324000CE,NIFTY,0,2026-06-23,24000,0.05,65,CE,NFO-OPT,NFO\n"
    "2,2,NIFTY2662324000PE,NIFTY,0,2026-06-23,24000,0.05,65,PE,NFO-OPT,NFO\n"
).encode()


# ════════════ P1 — master provisioning metadata + fail-closed ════════════
def test_refresh_writes_metadata(tmp_path):
    mod = _load_refresh()
    dest = tmp_path / "instruments.csv"
    res = mod.refresh_instruments(api_key="k", access_token="t", dest=dest,
                                  http_get=lambda url, h: (200, _KITE_CSV))
    assert res["status"] == "OK"
    for k in ("generatedAt", "rowCount", "ageHours", "source"):
        assert k in res, k
    assert res["rowCount"] == 2 and res["source"].startswith("http")
    assert dest.exists() and dest.read_bytes() == _KITE_CSV


def test_refresh_download_failure_fails_closed(tmp_path):
    mod = _load_refresh()
    dest = tmp_path / "x.csv"
    with pytest.raises(mod.InstrumentRefreshError) as ei:
        mod.refresh_instruments(api_key="k", access_token="t", dest=dest,
                                http_get=lambda url, h: (500, b"boom"))
    assert "DOWNLOAD_FAILED" in ei.value.code
    assert not dest.exists()  # nothing written


def test_refresh_empty_response_fails_closed(tmp_path):
    mod = _load_refresh()
    dest = tmp_path / "x.csv"
    with pytest.raises(mod.InstrumentRefreshError):
        mod.refresh_instruments(api_key="k", access_token="t", dest=dest,
                                http_get=lambda url, h: (200, b""))
    assert not dest.exists()


def test_refresh_validation_failure_fails_closed(tmp_path):
    mod = _load_refresh()
    dest = tmp_path / "x.csv"
    with pytest.raises(mod.InstrumentRefreshError):
        mod.refresh_instruments(api_key="k", access_token="t", dest=dest,
                                http_get=lambda url, h: (200, b"wrong,header\n1,2\n"))
    assert not dest.exists()  # no partial write on validation failure


# ════════════ P4 — egress config validation ════════════
def test_egress_config_default_valid(monkeypatch):
    monkeypatch.delenv(m2.EXPECTED_EGRESS_IP_VAR, raising=False)
    monkeypatch.delenv(m2.EXPECTED_EGRESS_ALLOWLIST_VAR, raising=False)
    c = m2.validate_egress_config()
    assert c["valid"] is True and c["usingDefault"] is True


def test_egress_config_allowlist_valid(monkeypatch):
    monkeypatch.delenv(m2.EXPECTED_EGRESS_IP_VAR, raising=False)
    monkeypatch.setenv(m2.EXPECTED_EGRESS_ALLOWLIST_VAR, "1.1.1.1,2.2.2.2")
    c = m2.validate_egress_config()
    assert c["valid"] is True and set(c["allowlist"]) == {"1.1.1.1", "2.2.2.2"}


def test_egress_config_invalid_ip_fails_closed(monkeypatch):
    monkeypatch.setenv(m2.EXPECTED_EGRESS_IP_VAR, "not.an.ip")
    c = m2.validate_egress_config()
    assert c["valid"] is False and c["error"] == "INVALID_IPV4"


# ════════════ P2 — risk single authority: configured AND enforced TRUE ════════════
@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "r10a.db")
    await dbase.init_db()
    return dbase


@pytest.mark.asyncio
async def test_risk_configured_and_enforced_both_true(db_ready, tmp_path, monkeypatch):
    # Settings exist (env = the single authority) → readiness reports BOTH
    # riskLimitsConfigured AND riskEnforced True, and the runtime gate consumes the
    # SAME get_risk_config values.
    # Isolate the persisted store to an absent temp file so env is the authority
    # (store > env would otherwise let a developer-machine config shadow these values).
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    for v, x in (("LIVE_DAILY_MTM_LIMIT", "7500"), ("LIVE_DAILY_LOSS_LIMIT", "7500"),
                 ("LIVE_MAX_LOTS_PER_ORDER", "1"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "1")):
        monkeypatch.setenv(v, x)
    r = await rd.evaluate_live_readiness()
    assert r["evidence"]["riskLimitsConfigured"] is True
    assert r["evidence"]["riskEnforced"] is True
    # Same authority feeds the runtime gate:
    from app.services.live_risk_config import get_risk_config
    from app.services.live_risk_enforcement import _risk_limits
    rc = get_risk_config()
    limits = _risk_limits()
    assert rc["values"]["dailyMtmLimit"] == 7500.0
    assert limits["dailyMtmLimit"] == 7500.0  # gate reads the same value
    assert limits["dailyLossLimit"] == 7500.0 and limits["maxOpenLiveOrders"] == 1
