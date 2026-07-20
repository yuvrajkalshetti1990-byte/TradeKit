"""Phase 2 — preflight/runtime hardening tests.

Covers: exchange-timestamp freshness (FYERS `tt`, Zerodha `last_trade_time`),
FYERS error-code classification (-99 / -300 / auth), Zerodha creds-source
preference (designated strategyExecution account first), operator messages,
far-safe limit explanation, and the preflight↔submit same-account assertion.

All offline — every broker surface is mocked. No order API touched.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import app.services.option_ltp as olp

_IST = ZoneInfo("Asia/Kolkata")

_KW = dict(
    underlying="NIFTY",
    expiry_yy=2026, expiry_mm=6, expiry_dd=12,
    strike=24000.0, option_type="CE",
)
_KW_Z = dict(_KW)


def _session(state: str = "NORMAL_OPEN") -> dict[str, Any]:
    return {"sessionState": state, "warnings": []}


def _row(tick: float = 0.05, lot: int = 75):
    row = MagicMock()
    row.tick_size = tick
    row.lot_size = lot
    return row


def _fyers_resp(ltp: float, tt: float | None) -> dict[str, Any]:
    v: dict[str, Any] = {"lp": ltp}
    if tt is not None:
        v["tt"] = tt
    return {"s": "ok", "d": [{"n": _SYM[0], "s": "ok", "v": v}]}


# Capture the generated symbol so the mock response can echo it.
_SYM: list[str] = [""]


def _fyers_ctx(resp_builder, session="NORMAL_OPEN"):
    """Context managers for the FYERS path with a dynamic-symbol response."""
    def _fetch_quotes(symbols, use_cache=False):
        _SYM[0] = symbols[0]
        return resp_builder()

    return (
        patch("app.models.symbol_master.find_master_file",
              return_value=(True, "/fake/path.csv")),
        patch("app.models.symbol_master.lookup", return_value=_row()),
        patch("app.models.market_session.compute_session_state",
              return_value=_session(session)),
        patch("app.models.fyers_model._access_token", "fake_token"),
        patch("app.models.fyers_model.get_fyers_instance",
              return_value=MagicMock()),
        patch("app.models.fyers_model.fetch_quotes", side_effect=_fetch_quotes),
    )


def _run_fyers(resp_builder, session="NORMAL_OPEN"):
    ctxs = _fyers_ctx(resp_builder, session)
    with ctxs[0], ctxs[1], ctxs[2], ctxs[3], ctxs[4], ctxs[5]:
        return olp.fetch_option_ltp(**_KW)


# ── FYERS exchange-timestamp freshness ────────────────────────────────────────


def test_fyers_fresh_exchange_tt_ready():
    now_epoch = time.time()
    r = _run_fyers(lambda: _fyers_resp(100.0, tt=now_epoch - 5))
    assert r["status"] == olp.STATUS_READY
    assert r["fresh"] is True
    assert r["exchangeLastTradeTime"] is not None
    assert r["exchangeAgeSeconds"] is not None and r["exchangeAgeSeconds"] < 60
    assert "EXCHANGE_LTT" in r["freshnessReason"]


def test_fyers_stale_exchange_tt_blocks():
    old_epoch = time.time() - 600  # 10 min old during NORMAL_OPEN
    r = _run_fyers(lambda: _fyers_resp(100.0, tt=old_epoch))
    assert r["status"] == olp.STATUS_STALE
    assert r["fresh"] is False
    assert r["freshnessReason"].startswith("EXCHANGE_TIMESTAMP_STALE")
    assert r["exchangeAgeSeconds"] > olp._EXCHANGE_STALENESS_MAX_S
    assert r["operatorMessage"]  # trader-readable


def test_fyers_missing_exchange_tt_stays_ready_with_warning():
    r = _run_fyers(lambda: _fyers_resp(100.0, tt=None))
    assert r["status"] == olp.STATUS_READY
    assert r["fresh"] is True
    assert "EXCHANGE_TIMESTAMP_UNAVAILABLE_FYERS" in r["warnings"]
    assert r["exchangeLastTradeTime"] is None


# ── FYERS error-code classification ──────────────────────────────────────────


@pytest.mark.parametrize("code,expected_status,reason_prefix", [
    (-99, olp.STATUS_PROVIDER_ERROR, "FYERS_INVALID_INPUT:-99"),
    (-300, olp.STATUS_SYMBOL_NOT_FOUND, "FYERS_INVALID_SYMBOL:-300"),
    (-16, olp.STATUS_TOKEN_MISSING, "FYERS_AUTH_ERROR:-16"),
    (-15, olp.STATUS_TOKEN_MISSING, "FYERS_AUTH_ERROR:-15"),
    (-12345, olp.STATUS_PROVIDER_ERROR, "FYERS_ERROR_CODE:-12345"),
])
def test_fyers_error_code_classification(code, expected_status, reason_prefix):
    r = _run_fyers(lambda: {"s": "error", "code": code, "message": "x"})
    assert r["status"] == expected_status
    assert r["freshnessReason"].startswith(reason_prefix)
    assert r["fresh"] is False
    assert r["operatorMessage"]


def test_fail_closed_results_have_operator_message():
    r = _run_fyers(lambda: _fyers_resp(100.0, tt=None), session="PRE_OPEN")
    assert r["status"] == olp.STATUS_MARKET_CLOSED
    assert "Market is not open" in r["operatorMessage"]


def test_ready_has_far_safe_explanation():
    r = _run_fyers(lambda: _fyers_resp(100.0, tt=None))
    assert "NOT a trading decision" in r["farSafeLimitExplanation"]


# ── Zerodha creds-source preference + exchange freshness ─────────────────────


def _mock_zerodha_ref():
    ref = MagicMock()
    ref.tradingsymbol = "NIFTY2661224000CE"
    ref.exchange_segment = "NFO"
    ref.tick_size = 0.05
    ref.lot_size = 75
    return ref


def _kite_with(entry: dict[str, Any]):
    kite = MagicMock()
    kite.quote.return_value = {"NFO:NIFTY2661224000CE": entry}
    return kite


def _run_zerodha(entry, designated, refresh_creds=("rk", "rt")):
    with (
        patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
              return_value=_mock_zerodha_ref()),
        patch("app.services.broker_registry.get_strategy_execution_zerodha_account",
              return_value=designated),
        patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
              return_value=refresh_creds),
        patch("app.models.zerodha_model.build_readonly_kite_instance",
              return_value=_kite_with(entry)),
        patch("app.models.market_session.compute_session_state",
              return_value=_session("NORMAL_OPEN")),
    ):
        return olp.fetch_option_ltp_zerodha(**_KW_Z)


_DESIGNATED = {"accountId": "a1", "clientId": "U1", "apiKey": "designkey",
               "accessToken": "designtoken", "tokenStatus": "VALID"}


def test_zerodha_prefers_designated_account():
    entry = {"last_price": 120.5,
             "last_trade_time": datetime.now(_IST) - timedelta(seconds=3)}
    r = _run_zerodha(entry, designated=_DESIGNATED)
    assert r["status"] == olp.STATUS_READY
    assert r["zerodhaCredsSource"] == "STRATEGY_EXECUTION_ACCOUNT"
    assert r["zerodhaApiKeyLast4"] == "nkey"  # last 4 of 'designkey'
    # never the full key
    assert "designkey" not in str({k: v for k, v in r.items() if k != "canonical"})


def test_zerodha_falls_back_to_best_available_with_warning():
    entry = {"last_price": 120.5,
             "last_trade_time": datetime.now(_IST) - timedelta(seconds=3)}
    r = _run_zerodha(entry, designated=None, refresh_creds=("fallbackk", "t"))
    assert r["status"] == olp.STATUS_READY
    assert r["zerodhaCredsSource"] == "BEST_AVAILABLE"
    assert "ZERODHA_CREDS_BEST_AVAILABLE_FALLBACK" in r["warnings"]


def test_zerodha_designated_with_bad_token_falls_back():
    bad = dict(_DESIGNATED, tokenStatus="EXPIRED")
    entry = {"last_price": 120.5,
             "last_trade_time": datetime.now(_IST) - timedelta(seconds=3)}
    r = _run_zerodha(entry, designated=bad, refresh_creds=("otherkey", "t"))
    assert r["status"] == olp.STATUS_READY
    assert r["zerodhaCredsSource"] == "BEST_AVAILABLE"


def test_zerodha_stale_last_trade_time_blocks():
    entry = {"last_price": 120.5,
             "last_trade_time": datetime.now(_IST) - timedelta(seconds=600)}
    r = _run_zerodha(entry, designated=_DESIGNATED)
    assert r["status"] == olp.STATUS_STALE
    assert r["fresh"] is False
    assert r["freshnessReason"].startswith("EXCHANGE_TIMESTAMP_STALE")


def test_zerodha_missing_last_trade_time_stays_ready_with_warning():
    entry = {"last_price": 120.5}
    r = _run_zerodha(entry, designated=_DESIGNATED)
    assert r["status"] == olp.STATUS_READY
    assert "EXCHANGE_TIMESTAMP_UNAVAILABLE_ZERODHA" in r["warnings"]


# ── Preflight↔submit same-account assertion (adapter gate) ───────────────────


@pytest.mark.asyncio
async def test_preflight_account_mismatch_blocks_submit(tmp_path, monkeypatch):
    from app.adapters import zerodha_live_adapter as zla
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "p2.db")
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    await dbase.init_db()

    from app.adapters import zerodha_auth as za
    from app.adapters.zerodha_auth import ZerodhaProfileValidationResult, VALID
    monkeypatch.setattr(
        za, "validate_zerodha_profile",
        lambda account, **kw: ZerodhaProfileValidationResult(
            status=VALID, user_id="U1", broker="ZERODHA"),
    )
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "a1", "clientId": "U1", "apiKey": "testkey",
                 "accessToken": "t", "tokenStatus": "VALID"},
    )
    import app.adapters.zerodha_resolver as zr
    from pathlib import Path as _P
    fixture = _P(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", fixture)

    # LTP proven by a DIFFERENT Zerodha account (apiKey last4 mismatch).
    go = {
        "go": True, "reason": "LTP_PROVEN", "selectedProvider": "ZERODHA",
        "ltpProof": {
            "status": "READY", "fresh": True, "ltp": 100.0,
            "proposedFarSafeLimit": 99.5, "tickAligned": True, "tickSize": 0.05,
            "sessionState": "NORMAL_OPEN", "provider": "ZERODHA",
            "fillRiskAssessment": "FAR_SAFE_RESTING",
            "zerodhaApiKeyLast4": "XXXX",
            "zerodhaCredsSource": "BEST_AVAILABLE",
        },
    }
    calls: list[int] = []

    def _post(url, headers, form):
        calls.append(1)
        return (200, {"status": "success", "data": {"order_id": "K1"}})

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
               return_value=go):
        r = await zla.submit_manual_test_limit_order(
            underlying="NIFTY", expiry=date(2026, 6, 9), strike=23300.0,
            option_type="CE", limit_price=1.00, lots=1,
            api_key="testkey", access_token="t",
            confirmation=zla.REQUIRED_CONFIRMATION_TEXT,
            master_path=fixture, http_post=_post,
            use_fresh_far_safe_limit=True,  # M1.1: pass the limit-safety gate, reach account assertion
        )

    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_PREFLIGHT_ACCOUNT_MISMATCH
    assert calls == [], "mismatch must block BEFORE any broker call"


@pytest.mark.asyncio
async def test_preflight_same_account_passes(tmp_path, monkeypatch):
    from app.adapters import zerodha_live_adapter as zla
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "p2b.db")
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    await dbase.init_db()

    from app.adapters import zerodha_auth as za
    from app.adapters.zerodha_auth import ZerodhaProfileValidationResult, VALID
    monkeypatch.setattr(
        za, "validate_zerodha_profile",
        lambda account, **kw: ZerodhaProfileValidationResult(
            status=VALID, user_id="U1", broker="ZERODHA"),
    )
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "a1", "clientId": "U1", "apiKey": "testkey",
                 "accessToken": "t", "tokenStatus": "VALID"},
    )
    import app.adapters.zerodha_resolver as zr
    from pathlib import Path as _P
    fixture = _P(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", fixture)

    go = {
        "go": True, "reason": "LTP_PROVEN", "selectedProvider": "ZERODHA",
        "ltpProof": {
            "status": "READY", "fresh": True, "ltp": 100.0,
            "proposedFarSafeLimit": 99.5, "tickAligned": True, "tickSize": 0.05,
            "sessionState": "NORMAL_OPEN", "provider": "ZERODHA",
            "fillRiskAssessment": "FAR_SAFE_RESTING",
            "zerodhaApiKeyLast4": "tkey",  # last 4 of 'testkey' — match
            "zerodhaCredsSource": "STRATEGY_EXECUTION_ACCOUNT",
        },
    }

    def _post(url, headers, form):
        return (200, {"status": "success", "data": {"order_id": "K1"}})

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
               return_value=go):
        r = await zla.submit_manual_test_limit_order(
            underlying="NIFTY", expiry=date(2026, 6, 9), strike=23300.0,
            option_type="CE", limit_price=1.00, lots=1,
            api_key="testkey", access_token="t",
            confirmation=zla.REQUIRED_CONFIRMATION_TEXT,
            master_path=fixture, http_post=_post,
            use_fresh_far_safe_limit=True,  # M1.1: submit uses the safe computed far-safe limit
        )

    assert r["accepted"] is True, r


# ── Phase 5: per-provider latency in providerAttempts ────────────────────────


def test_provider_attempts_carry_latency():
    # Future-relative expiry: the orchestrator's candidate-expiry gate rejects any
    # expiry < today (IST) BEFORE attempting providers, which would leave
    # providerAttempts empty. Use a forward-dated expiry so providers are actually
    # invoked. (A hardcoded past date here was a timebomb that fired once the date
    # rolled past it.)
    _future = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=14)
    with (
        patch("app.services.option_ltp.fetch_option_ltp",
              return_value={"status": olp.STATUS_PROVIDER_ERROR,
                            "freshnessReason": "X", "warnings": []}),
        patch("app.services.option_ltp.fetch_option_ltp_zerodha",
              return_value={"status": olp.STATUS_PROVIDER_ERROR,
                            "freshnessReason": "Y", "warnings": []}),
    ):
        r = olp.run_ltp_preflight_orchestrated(
            underlying="NIFTY", expiry_yy=_future.year, expiry_mm=_future.month,
            expiry_dd=_future.day, strike=24000.0, option_type="CE")
    attempted = [a for a in r["providerAttempts"]
                 if a["status"] != olp.STATUS_NOT_IMPLEMENTED]
    assert attempted, "expected real provider attempts"
    for a in attempted:
        assert isinstance(a["latencyMs"], float) and a["latencyMs"] >= 0.0


# ── Candidate expiry gate (2026-06-12 defect: expired contract returned GO) ──


def _orch(expiry_yy, expiry_mm, expiry_dd, fyers_result=None):
    """Run the orchestrator with providers that RAISE if called (unless a
    FYERS result is supplied) — proves the gate fires BEFORE provider calls."""
    def _boom(**kw):
        raise AssertionError("provider called despite expired candidate")

    fy = (lambda **kw: fyers_result) if fyers_result is not None else _boom
    with (
        patch("app.services.option_ltp.fetch_option_ltp", side_effect=fy),
        patch("app.services.option_ltp.fetch_option_ltp_zerodha", side_effect=_boom),
    ):
        return olp.run_ltp_preflight_orchestrated(
            underlying="NIFTY", expiry_yy=expiry_yy, expiry_mm=expiry_mm,
            expiry_dd=expiry_dd, strike=23500.0, option_type="CE")


def test_expired_candidate_blocks_before_any_provider_call():
    r = _orch(2026, 6, 9)  # in the past relative to any run date >= 2026-06-10
    assert r["status"] == olp.STATUS_BLOCKED
    assert r["selectedProvider"] is None
    assert r["providerAttempts"] == []
    assert r["proposedFarSafeLimit"] is None
    proof = r["ltpProof"]
    assert proof["status"] == olp.STATUS_EXPIRED
    assert proof["freshnessReason"].startswith("CANDIDATE_EXPIRED")
    assert proof["ltp"] is None and proof["fresh"] is False
    assert "EXPIRED" in proof["operatorMessage"]


def test_expired_candidate_adapter_reason_is_symbol_expired():
    import asyncio
    from app.adapters import zerodha_live_adapter as zla
    from datetime import date as _d
    r = asyncio.run(zla.run_ltp_preflight(
        underlying="NIFTY", expiry=_d(2026, 6, 9), strike=23500.0,
        option_type="CE"))
    assert r["go"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_LTP_SYMBOL_EXPIRED
    assert r["selectedProvider"] is None
    assert r["providerAttempts"] == []


def test_valid_future_candidate_still_reaches_providers():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    # IST date — the same clock the gate uses (option_ltp today_ist), so the
    # test is stable in any host timezone (issue #88: date.today() is the
    # host-local date, which lags IST between 18:30 and 24:00 UTC).
    f = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=7)
    ready = {
        "status": olp.STATUS_READY, "provider": olp.PROVIDER_FYERS,
        "providerSymbol": "NSE:X", "ltp": 100.0, "fresh": True,
        "freshnessReason": "MARKET_OPEN_FYERS_REST",
        "proposedFarSafeLimit": 99.5, "tickAligned": True, "warnings": [],
    }
    r = _orch(f.year, f.month, f.day, fyers_result=ready)
    assert r["status"] == olp.STATUS_READY
    assert r["selectedProvider"] == olp.PROVIDER_FYERS
    assert len(r["providerAttempts"]) == 1  # provider WAS attempted


def test_expiry_day_itself_is_not_expired():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    # "Today" MUST be the gate's today (IST — option_ltp.py today_ist). With
    # host-local date.today() this test failed on the UTC server between
    # 18:30 and 24:00 UTC, when the IST date is already tomorrow and the gate
    # correctly ruled the candidate EXPIRED (issue #88).
    t = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    ready = {
        "status": olp.STATUS_READY, "provider": olp.PROVIDER_FYERS,
        "providerSymbol": "NSE:X", "ltp": 100.0, "fresh": True,
        "freshnessReason": "MARKET_OPEN_FYERS_REST",
        "proposedFarSafeLimit": 99.5, "tickAligned": True, "warnings": [],
    }
    r = _orch(t.year, t.month, t.day, fyers_result=ready)
    # expiry day is tradable — the gate must NOT block it
    assert r["status"] == olp.STATUS_READY
