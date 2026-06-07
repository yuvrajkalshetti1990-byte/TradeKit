"""
LIVE-6B-PRE1 / LIVE-6B-PRE1B tests — Zerodha instrument master refresh (all mocked).

Covers: happy-path write, HTTP failures, missing columns, empty CSV,
no NFO options, no NIFTY options, atomic write failure, stale-lot-size warning,
validate_instruments_csv helper, and (PRE1B) credential source resolution.

DOES NOT place orders. DOES NOT touch StrategyRunner. DOES NOT call real HTTP.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.refresh_zerodha_instruments import (
    InstrumentRefreshError,
    refresh_instruments,
    validate_instruments_csv,
    load_zerodha_instrument_refresh_credentials,
    REQUIRED_COLUMNS,
)
from app.adapters.zerodha_resolver import EXPECTED_NIFTY_LOT_SIZE


# ── helpers ──────────────────────────────────────────────────────────────────

def _make_csv(rows: list[dict], extra_cols: list[str] | None = None) -> bytes:
    cols = sorted(REQUIRED_COLUMNS) + (extra_cols or [])
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode()


def _nifty_row(**overrides) -> dict:
    base = {
        "instrument_token": "1001",
        "exchange_token": "A1",
        "tradingsymbol": "NIFTY2660923300CE",
        "name": "NIFTY",
        "expiry": "2026-06-09",
        "strike": "23300.0",
        "tick_size": "0.05",
        "lot_size": str(EXPECTED_NIFTY_LOT_SIZE),
        "instrument_type": "CE",
        "segment": "NFO-OPT",
        "exchange": "NFO",
    }
    base.update(overrides)
    return base


def _mock_get_ok(csv_bytes: bytes):
    def _get(url: str, headers: dict) -> tuple[int, bytes]:
        return 200, csv_bytes
    return _get


def _mock_get_status(status: int, body: bytes = b"error"):
    def _get(url: str, headers: dict) -> tuple[int, bytes]:
        return status, body
    return _get


# ── test_1: happy path ────────────────────────────────────────────────────────

def test_happy_path_writes_file(tmp_path):
    dest = tmp_path / "instruments.csv"
    csv_bytes = _make_csv([_nifty_row()])
    result = refresh_instruments(
        api_key="k", access_token="t",
        dest=dest,
        http_get=_mock_get_ok(csv_bytes),
    )
    assert result["status"] == "OK"
    assert Path(result["path"]) == dest
    assert dest.exists()
    assert result["totalRows"] == 1
    assert result["nfoOptionsCount"] == 1
    assert result["niftyOptionsCount"] == 1
    assert result["niftyLotSize"] == EXPECTED_NIFTY_LOT_SIZE
    assert result["warnings"] == []
    # Verify the file content is the exact bytes downloaded
    assert dest.read_bytes() == csv_bytes


# ── test_2: HTTP non-200 raises ───────────────────────────────────────────────

def test_http_non200_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_status(401),
        )
    assert ei.value.code == "ZERODHA_MASTER_DOWNLOAD_FAILED"


# ── test_3: empty response body raises ───────────────────────────────────────

def test_empty_response_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_status(200, b""),
        )
    assert ei.value.code == "ZERODHA_MASTER_EMPTY_RESPONSE"


# ── test_4: missing required column raises ────────────────────────────────────

def test_missing_column_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    # Build CSV without "exchange" column
    cols = sorted(REQUIRED_COLUMNS - {"exchange"})
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    row = _nifty_row()
    row.pop("exchange", None)
    writer.writerow(row)
    csv_bytes = buf.getvalue().encode()

    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_ok(csv_bytes),
        )
    assert ei.value.code == "ZERODHA_MASTER_MISSING_COLUMNS"


# ── test_5: header-only CSV (no data rows) raises ────────────────────────────

def test_empty_data_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    csv_bytes = _make_csv([])  # header only
    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_ok(csv_bytes),
        )
    assert ei.value.code == "ZERODHA_MASTER_EMPTY"


# ── test_6: no NFO options raises ────────────────────────────────────────────

def test_no_nfo_options_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    # Only EQ rows — no CE/PE in NFO
    csv_bytes = _make_csv([
        _nifty_row(instrument_type="EQ", exchange="NSE", segment="NSE"),
    ])
    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_ok(csv_bytes),
        )
    assert ei.value.code == "ZERODHA_MASTER_NO_NFO_OPTIONS"


# ── test_7: no NIFTY options raises ──────────────────────────────────────────

def test_no_nifty_options_raises(tmp_path):
    dest = tmp_path / "instruments.csv"
    # Only BANKNIFTY in NFO, no NIFTY
    csv_bytes = _make_csv([
        _nifty_row(name="BANKNIFTY", tradingsymbol="BANKNIFTY2660947000CE"),
    ])
    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=_mock_get_ok(csv_bytes),
        )
    assert ei.value.code == "ZERODHA_MASTER_NO_NIFTY_OPTIONS"


# ── test_8: unexpected NIFTY lot size produces warning, not error ─────────────

def test_unexpected_lot_size_warning(tmp_path):
    dest = tmp_path / "instruments.csv"
    csv_bytes = _make_csv([_nifty_row(lot_size="75")])  # old lot size
    result = refresh_instruments(
        api_key="k", access_token="t",
        dest=dest,
        http_get=_mock_get_ok(csv_bytes),
    )
    assert result["status"] == "OK"
    assert result["niftyLotSize"] == 75
    assert any("NIFTY_LOT_SIZE_UNEXPECTED" in w for w in result["warnings"])
    # File still written despite warning
    assert dest.exists()


# ── test_9: validate_instruments_csv directly ────────────────────────────────

def test_validate_instruments_csv_stats():
    rows = [
        _nifty_row(),
        _nifty_row(instrument_type="PE", tradingsymbol="NIFTY2660923300PE"),
        _nifty_row(name="BANKNIFTY", tradingsymbol="BANKNIFTY2660947000CE", lot_size="30"),
        _nifty_row(instrument_type="EQ", exchange="NSE", segment="NSE"),  # not NFO option
    ]
    csv_bytes = _make_csv(rows)
    stats = validate_instruments_csv(csv_bytes)
    assert stats["totalRows"] == 4
    assert stats["nfoOptionsCount"] == 3   # CE + PE NIFTY + BANKNIFTY CE
    assert stats["niftyOptionsCount"] == 2  # NIFTY CE + PE
    assert stats["niftyLotSize"] == EXPECTED_NIFTY_LOT_SIZE
    assert stats["warnings"] == []


# ── safety: script does not import StrategyRunner ────────────────────────────

def test_no_strategy_runner_import():
    import importlib.util
    import inspect
    from pathlib import Path as _Path
    spec = importlib.util.spec_from_file_location(
        "refresh_zerodha_instruments",
        _Path(__file__).parent.parent / "scripts" / "refresh_zerodha_instruments.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src = inspect.getsource(mod)
    import_lines = [ln.strip() for ln in src.splitlines()
                    if ln.strip().startswith("import ") or ln.strip().startswith("from ")]
    for line in import_lines:
        assert "StrategyRunner" not in line, f"Unexpected StrategyRunner import: {line}"
        assert "strategy_runner" not in line, f"Unexpected strategy_runner import: {line}"


# ── LIVE-6B-PRE1B: credential source tests ───────────────────────────────────

_REGISTRY_MODULE = "app.services.broker_registry.get_zerodha_instrument_refresh_creds"


# test_cred_1: env credentials → ENV source, registry NOT called
def test_cred_env_preferred(monkeypatch, tmp_path):
    monkeypatch.setenv("ZERODHA_API_KEY", "env_key_123")
    monkeypatch.setenv("ZERODHA_ACCESS_TOKEN", "env_tok_456")
    registry_called = []

    def _fake_registry():
        registry_called.append(1)
        return ("reg_key", "reg_tok")

    with patch(_REGISTRY_MODULE, _fake_registry):
        api_key, access_token, source = load_zerodha_instrument_refresh_credentials()

    assert source == "ENV"
    assert api_key == "env_key_123"
    assert access_token == "env_tok_456"
    # Registry should NOT be consulted when env has both values
    assert len(registry_called) == 0


# test_cred_2: env missing, registry valid → BROKER_REGISTRY source
def test_cred_registry_fallback(monkeypatch):
    monkeypatch.delenv("ZERODHA_API_KEY", raising=False)
    monkeypatch.delenv("ZERODHA_ACCESS_TOKEN", raising=False)

    with patch(_REGISTRY_MODULE, return_value=("reg_key_abc", "reg_tok_xyz")):
        api_key, access_token, source = load_zerodha_instrument_refresh_credentials()

    assert source == "BROKER_REGISTRY"
    assert api_key == "reg_key_abc"
    assert access_token == "reg_tok_xyz"


# test_cred_2b: registry fallback drives a full refresh_instruments call
def test_cred_registry_fallback_end_to_end(monkeypatch, tmp_path):
    monkeypatch.delenv("ZERODHA_API_KEY", raising=False)
    monkeypatch.delenv("ZERODHA_ACCESS_TOKEN", raising=False)
    dest = tmp_path / "instruments.csv"
    csv_bytes = _make_csv([_nifty_row()])

    captured_headers: list[dict] = []
    def _http_get(url, headers):
        captured_headers.append(dict(headers))
        return 200, csv_bytes

    with patch(_REGISTRY_MODULE, return_value=("reg_key", "reg_token")):
        api_key, access_token, source = load_zerodha_instrument_refresh_credentials()

    result = refresh_instruments(api_key=api_key, access_token=access_token, dest=dest, http_get=_http_get)

    assert result["status"] == "OK"
    assert dest.exists()
    assert source == "BROKER_REGISTRY"
    # Auth header must contain the registry key (not a literal string check for token)
    assert "reg_key" in captured_headers[0].get("Authorization", "")


# test_cred_3: env missing, registry None → ZERODHA_CREDENTIALS_UNAVAILABLE
def test_cred_missing_raises(monkeypatch):
    monkeypatch.delenv("ZERODHA_API_KEY", raising=False)
    monkeypatch.delenv("ZERODHA_ACCESS_TOKEN", raising=False)

    with patch(_REGISTRY_MODULE, return_value=None):
        with pytest.raises(InstrumentRefreshError) as ei:
            load_zerodha_instrument_refresh_credentials()

    assert ei.value.code == "ZERODHA_CREDENTIALS_UNAVAILABLE"
    assert "Broker Routing" in str(ei.value)


# test_cred_3b: partial env (only api_key, no token) also falls through to registry
def test_cred_partial_env_falls_to_registry(monkeypatch):
    monkeypatch.setenv("ZERODHA_API_KEY", "key_only")
    monkeypatch.delenv("ZERODHA_ACCESS_TOKEN", raising=False)

    with patch(_REGISTRY_MODULE, return_value=("reg_key", "reg_tok")):
        _, _, source = load_zerodha_instrument_refresh_credentials()

    assert source == "BROKER_REGISTRY"


# test_cred_4: registry has EXPIRED/INVALID account → not returned by registry helper
def test_cred_registry_expired_token_skipped(tmp_path):
    from app.services import broker_registry as reg
    reg._REGISTRY_FILE = tmp_path / "registry.json"
    # Create an expired-token account
    payload = {
        "broker": "ZERODHA", "accountName": "Expired", "clientId": "X1",
        "enabled": True,
        "roles": {"marketData": False, "historicalData": False,
                  "strategyExecution": True, "qtpExecution": False, "manualExecution": False},
        "tokenStatus": "EXPIRED", "notes": "",
        "apiKey": "k_expired", "apiSecret": "s",
    }
    acct = reg.create_account(payload)
    # Manually set accessToken so creds are present but tokenStatus is EXPIRED
    with reg._lock:
        data = reg._load()
        for a in data["accounts"]:
            if a["id"] == acct["id"]:
                a["accessToken"] = "tok_expired"
        reg._save(data)

    result = reg.get_zerodha_instrument_refresh_creds()
    assert result is None, "EXPIRED account must not be returned by get_zerodha_instrument_refresh_creds"


# test_cred_5: no secret leakage in output / result dicts
def test_cred_no_secret_leakage_in_result(monkeypatch, tmp_path):
    monkeypatch.delenv("ZERODHA_API_KEY", raising=False)
    monkeypatch.delenv("ZERODHA_ACCESS_TOKEN", raising=False)
    dest = tmp_path / "instruments.csv"
    csv_bytes = _make_csv([_nifty_row()])

    with patch(_REGISTRY_MODULE, return_value=("myapikey", "mysupersecrettoken")):
        api_key, access_token, source = load_zerodha_instrument_refresh_credentials()

    result = refresh_instruments(
        api_key=api_key, access_token=access_token, dest=dest,
        http_get=lambda url, headers: (200, csv_bytes),
    )
    result_str = json.dumps(result)
    assert "mysupersecrettoken" not in result_str
    assert "myapikey" not in result_str


# test_cred_6: atomic write — existing good file NOT replaced on failed download
def test_atomic_write_preserves_existing_on_failure(tmp_path):
    dest = tmp_path / "instruments.csv"
    good_content = _make_csv([_nifty_row()])
    dest.write_bytes(good_content)

    with pytest.raises(InstrumentRefreshError) as ei:
        refresh_instruments(
            api_key="k", access_token="t",
            dest=dest,
            http_get=lambda url, headers: (503, b""),
        )
    assert ei.value.code == "ZERODHA_MASTER_DOWNLOAD_FAILED"
    # Original file must be unchanged
    assert dest.read_bytes() == good_content
    # No leftover temp files
    assert list(tmp_path.glob("*.tmp")) == []


# test_cred_7: registry preference — strategyExecution + VALID account wins
def test_cred_registry_prefers_strategy_valid(tmp_path):
    from app.services import broker_registry as reg
    reg._REGISTRY_FILE = tmp_path / "registry.json"

    def _make(name, strategy, token_status, api_key, access_token):
        payload = {
            "broker": "ZERODHA", "accountName": name, "clientId": "X",
            "enabled": True,
            "roles": {"marketData": False, "historicalData": False,
                      "strategyExecution": strategy, "qtpExecution": False, "manualExecution": False},
            "tokenStatus": token_status, "notes": "",
            "apiKey": api_key, "apiSecret": "s",
        }
        a = reg.create_account(payload)
        with reg._lock:
            data = reg._load()
            for acct in data["accounts"]:
                if acct["id"] == a["id"]:
                    acct["accessToken"] = access_token
            reg._save(data)

    _make("Fallback QTP", strategy=False, token_status="UNKNOWN", api_key="k_qtp", access_token="t_qtp")
    _make("Primary Strategy", strategy=True, token_status="VALID", api_key="k_strat", access_token="t_strat")

    result = reg.get_zerodha_instrument_refresh_creds()
    assert result is not None
    assert result[0] == "k_strat"   # strategy + VALID wins


# test_cred_8: no order API calls in credential-resolution path
def test_no_order_api_in_credential_resolution():
    import inspect
    from scripts import refresh_zerodha_instruments as rzi
    from app.services import broker_registry as br
    for mod, name in [(rzi, "refresh_script"), (br, "broker_registry")]:
        src = inspect.getsource(mod)
        for bad in ("place_order", "cancel_order", "modify_order",
                    "kite.orders", "kite.positions", "kite.trades",
                    "orderbook", "tradebook"):
            assert bad not in src, f"{name} references '{bad}'"
