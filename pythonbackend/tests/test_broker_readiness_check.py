"""BR-DAILY tests — scripts/check_broker_readiness.py.

All broker I/O mocked via the script's DI seams. No network, no order API,
no auto-login. Log output redirected to tmp and scanned for secret leakage.
"""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]

_HDR = ("instrument_token,exchange_token,tradingsymbol,name,last_price,"
        "expiry,strike,tick_size,lot_size,instrument_type,segment,exchange")

_FUT = (date.today() + timedelta(days=5)).isoformat()
_FUT2 = (date.today() + timedelta(days=12)).isoformat()


def _master_csv(tmp_path: Path, *, expiry: str = _FUT, lot: str = "65",
                tick: str = "0.05", token: str = "12345") -> Path:
    rows = [_HDR]
    i = 0
    for name, seg, exch in (("NIFTY", "NFO-OPT", "NFO"),
                            ("BANKNIFTY", "NFO-OPT", "NFO"),
                            ("SENSEX", "BFO-OPT", "BFO")):
        base = 23000 if name == "NIFTY" else (50000 if name == "BANKNIFTY" else 80000)
        for strike in (base, base + 100, base + 200):
            for ot in ("CE", "PE"):
                i += 1
                tok = token if token else ""
                rows.append(f"{tok}{i},1{i},{name}X{strike}{ot},{name},0,"
                            f"{expiry},{strike},{tick},{lot},{ot},{seg},{exch}")
    p = tmp_path / "instruments.csv"
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return p


@pytest.fixture
def br(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "check_broker_readiness",
        _BACKEND / "scripts" / "check_broker_readiness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    logs = tmp_path / "logs"
    monkeypatch.setattr(mod, "LOGS_DIR", logs)
    monkeypatch.setattr(mod, "LOG_ZERODHA", logs / "z.log")
    monkeypatch.setattr(mod, "LOG_FYERS", logs / "f.log")
    monkeypatch.setattr(mod, "LOG_COMBINED", logs / "all.log")
    return mod


def _no_refresh():
    raise AssertionError("refresh must not be called for a healthy master")


# ── Zerodha ──────────────────────────────────────────────────────────────────


def test_zerodha_healthy_no_refresh(br, tmp_path):
    master = _master_csv(tmp_path)
    r = br.check_zerodha_instruments(master_path=master, refresh_fn=_no_refresh)
    assert r["ok"] is True and r["status"] == "PASS"
    assert r["refresh_attempted"] is False
    assert r["nifty_resolver"]["resolve_status"] == "PASS"
    assert r["banknifty_resolver"]["resolve_status"] == "PASS"
    assert r["sensex_bfo_present"] is True
    assert r["lot_size"] == 65 and r["tick_size"] == 0.05


def test_zerodha_missing_file_triggers_refresh(br, tmp_path):
    master = tmp_path / "instruments.csv"  # does not exist
    calls = []

    def _refresh():
        calls.append(1)
        _master_csv(tmp_path)  # refresh writes the file
        return {"status": "OK"}

    r = br.check_zerodha_instruments(master_path=master, refresh_fn=_refresh)
    assert calls == [1]
    assert r["ok"] is True and r["status"] == "PASS_AFTER_REFRESH"


def test_zerodha_stale_file_triggers_refresh(br, tmp_path):
    master = _master_csv(tmp_path)
    old = (date.today() - timedelta(days=10))
    ts = os.path.getmtime(master) - 10 * 86400
    os.utime(master, (ts, ts))
    calls = []

    def _refresh():
        calls.append(1)
        os.utime(master, None)  # refresh = re-download (freshens mtime)
        return {"status": "OK"}

    r = br.check_zerodha_instruments(master_path=master, refresh_fn=_refresh)
    assert calls == [1]
    assert r["ok"] is True


def test_zerodha_resolver_fail_refresh_still_failing_nonzero(br, tmp_path):
    # master has only PAST expiries -> no future expiry -> refresh -> still bad
    past = (date.today() - timedelta(days=3)).isoformat()
    master = _master_csv(tmp_path, expiry=past)

    def _refresh():
        return {"status": "OK"}  # refresh "succeeds" but file stays bad

    r = br.check_zerodha_instruments(master_path=master, refresh_fn=_refresh)
    assert r["ok"] is False
    assert r["refresh_attempted"] is True
    assert r["operator_action_required"] == "ZERODHA_MASTER_INVALID_AFTER_REFRESH"


def test_zerodha_refresh_exception_fails_closed(br, tmp_path):
    master = tmp_path / "missing.csv"

    def _refresh():
        raise RuntimeError("network down")

    r = br.check_zerodha_instruments(master_path=master, refresh_fn=_refresh)
    assert r["ok"] is False
    assert r["refresh_status"].startswith("REFRESH_FAILED")


# ── FYERS ────────────────────────────────────────────────────────────────────

def _quote_ok(symbols):
    return {"s": "ok", "d": [{"n": s, "v": {"lp": 100.0}} for s in symbols]}


def _hist_ok(symbol, range_from, range_to):
    return {"s": "ok", "candles": [[1, 2, 3, 4, 5, 6]] * 125}


def test_fyers_healthy(br, tmp_path):
    master = _master_csv(tmp_path)
    r = br.check_fyers_symbol_data(
        quote_fn=_quote_ok, history_fn=_hist_ok,
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=master)
    assert r["ok"] is True and r["status"] == "PASS"
    assert r["quote_status"] == "OK"
    assert r["history_candle_count"] == 125
    assert r["operator_action_required"] is None
    # CE and PE provider symbols built for NIFTY
    syms = r["tradingsymbol_or_provider_symbol"]
    assert len(syms) == 2 and any("CE" in s for s in syms) and any("PE" in s for s in syms)
    assert all(s.startswith("NSE:NIFTY") for s in syms)


def test_fyers_token_expired_requires_relogin_no_autologin(br, tmp_path):
    calls = []
    r = br.check_fyers_symbol_data(
        quote_fn=lambda s: calls.append(1),
        history_fn=lambda *a: calls.append(1),
        token_loaded_fn=lambda: False, registry_fn=lambda: True,
        master_path=_master_csv(tmp_path))
    assert r["ok"] is False
    assert r["reason"] == br.FYERS_RELOGIN_REQUIRED
    assert r["operator_action_required"] == br.FYERS_RELOGIN_REQUIRED
    assert calls == [], "no quote/history (and no auto-login) on expired token"


def test_fyers_auth_error_on_quote_is_relogin(br, tmp_path):
    def _quote_auth_err(symbols):
        return {"s": "error", "code": -16, "message": "Your token has expired"}

    r = br.check_fyers_symbol_data(
        quote_fn=_quote_auth_err, history_fn=_hist_ok,
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=_master_csv(tmp_path))
    assert r["ok"] is False
    assert r["reason"] == br.FYERS_RELOGIN_REQUIRED


def test_fyers_history_permission_missing_detected(br, tmp_path):
    def _hist_403(symbol, range_from, range_to):
        return {"s": "error", "code": -403,
                "message": "Additional permission required. Please edit the app"}

    r = br.check_fyers_symbol_data(
        quote_fn=_quote_ok, history_fn=_hist_403,
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=_master_csv(tmp_path))
    assert r["ok"] is False
    assert r["reason"] == br.FYERS_HISTORY_PERMISSION_MISSING
    assert r["operator_action_required"] == br.FYERS_HISTORY_PERMISSION_MISSING


def test_fyers_symbol_resolve_failure_no_fake_symbol(br, tmp_path):
    # master with only past expiries -> NIFTY symbols cannot be built
    past = (date.today() - timedelta(days=3)).isoformat()
    r = br.check_fyers_symbol_data(
        quote_fn=_quote_ok, history_fn=_hist_ok,
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=_master_csv(tmp_path, expiry=past))
    assert r["ok"] is False
    assert r["reason"] == "NIFTY_SYMBOLS_UNRESOLVED"
    assert "tradingsymbol_or_provider_symbol" not in r  # nothing invented


def test_fyers_empty_history_fails(br, tmp_path):
    r = br.check_fyers_symbol_data(
        quote_fn=_quote_ok, history_fn=lambda *a: {"s": "ok", "candles": []},
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=_master_csv(tmp_path))
    assert r["ok"] is False and r["reason"] == "FYERS_HISTORY_EMPTY"


# ── logging + secrets ────────────────────────────────────────────────────────


def test_logs_written_with_required_fields_and_no_secrets(br, tmp_path):
    master = _master_csv(tmp_path)
    br.check_zerodha_instruments(master_path=master, refresh_fn=_no_refresh)
    br.check_fyers_symbol_data(
        quote_fn=_quote_ok, history_fn=_hist_ok,
        token_loaded_fn=lambda: True, registry_fn=lambda: True,
        master_path=master)
    combined = (br.LOG_COMBINED).read_text()
    lines = [json.loads(l) for l in combined.splitlines()]
    assert any(l["broker"] == "ZERODHA" for l in lines)
    assert any(l["broker"] == "FYERS" for l in lines)
    for l in lines:
        assert "timestamp_ist" in l and "status" in l and "reason" in l
    # secret-like content must never appear
    low = combined.lower()
    for bad in ("access_token", "api_secret", "apisecret", "tradekit_api_key",
                "authorization"):
        assert bad not in low, f"secret-like field in logs: {bad}"
