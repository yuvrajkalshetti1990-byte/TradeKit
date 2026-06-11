import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import app.models.fyers_model as fyers_model
import app.models.market_session as market_session
import app.routes.auto_strike_routes as auto_strike_routes
import app.routes.market_quotes_routes as market_quotes_routes
from app.services.index_quote_freshness import evaluate_fyers_index_quote

IST = ZoneInfo("Asia/Kolkata")
NIFTY_SYMBOL = "NSE:NIFTY50-INDEX"
FROZEN_PROVIDER_EPOCH = datetime(2026, 6, 4, 5, 30, tzinfo=IST).timestamp()


def _response(lp=23327.9, symbol=NIFTY_SYMBOL, tt=FROZEN_PROVIDER_EPOCH):
    return {
        "s": "ok",
        "d": [
            {
                "n": symbol,
                "v": {"lp": lp, "ch": -77.7, "chp": -0.33, "tt": tt},
            }
        ],
    }


def _eligible_session():
    return {
        "sessionState": "NORMAL_OPEN",
        "nowIst": "2026-06-04T09:31:58+05:30",
        "isHoliday": False,
        "holidaySourceStatus": "AVAILABLE",
        "exchange": "NSE",
        "capabilities": {
            "autoStrikeReferenceAllowed": True,
            "strategyEntryAllowed": True,
            "openAnchorAllowed": True,
        },
        "warnings": [],
    }


def test_frozen_provider_time_is_metadata_not_freshness_source():
    observed_at = datetime(2026, 6, 4, 9, 31, 58, tzinfo=IST)

    decision = evaluate_fyers_index_quote(
        _response(),
        NIFTY_SYMBOL,
        observed_at,
        True,
        now=observed_at,
    )

    quote = decision["quote"]
    assert decision["ok"] is True
    assert quote["ltp"] == 23327.9
    assert quote["fresh"] is True
    assert quote["ageSec"] == 0
    assert quote["quoteTime"] == observed_at.isoformat()
    assert quote["quoteTimeSource"] == "OBSERVED_AT"
    assert quote["providerTime"] == "2026-06-04T05:30:00+05:30"
    assert quote["providerTimeUsable"] is False


@pytest.mark.parametrize(
    ("response", "expected_code"),
    [
        (None, "QUOTE_RESPONSE_INVALID"),
        ({"s": "error", "d": []}, "QUOTE_RESPONSE_INVALID"),
        ({"s": "ok", "d": []}, "QUOTE_SYMBOL_MISSING"),
        (_response(lp=None), "QUOTE_LTP_INVALID"),
        (_response(lp=0), "QUOTE_LTP_INVALID"),
        (_response(lp=-1), "QUOTE_LTP_INVALID"),
        (_response(lp=float("nan")), "QUOTE_LTP_INVALID"),
        (_response(lp=float("inf")), "QUOTE_LTP_INVALID"),
    ],
)
def test_invalid_quotes_fail_closed(response, expected_code):
    observed_at = datetime(2026, 6, 4, 9, 31, 58, tzinfo=IST)
    decision = evaluate_fyers_index_quote(
        response,
        NIFTY_SYMBOL,
        observed_at,
        True,
        now=observed_at,
    )

    assert decision["ok"] is False
    assert decision["errorCode"] == expected_code
    assert decision["quote"]["fresh"] is False


def test_ineligible_session_never_reports_fresh():
    observed_at = datetime(2026, 6, 4, 16, 0, tzinfo=IST)
    decision = evaluate_fyers_index_quote(
        _response(),
        NIFTY_SYMBOL,
        observed_at,
        False,
        now=observed_at,
    )

    assert decision["ok"] is False
    assert decision["errorCode"] == "QUOTE_SESSION_INELIGIBLE"
    assert decision["quote"]["ltp"] == 23327.9
    assert decision["quote"]["fresh"] is False
    assert decision["quote"]["quoteTime"] is None


def test_old_observation_fails_closed_without_changing_threshold():
    observed_at = datetime(2026, 6, 4, 9, 0, tzinfo=IST)
    decision = evaluate_fyers_index_quote(
        _response(),
        NIFTY_SYMBOL,
        observed_at,
        True,
        now=observed_at + timedelta(seconds=901),
    )

    assert decision["ok"] is False
    assert decision["errorCode"] == "QUOTE_OBSERVATION_STALE"
    assert decision["quote"]["fresh"] is False
    assert decision["quote"]["ageSec"] == 901


def test_market_index_quotes_preserves_controlled_cache_policy(monkeypatch):
    calls = []

    def fake_fetch_quotes(symbols, use_cache=True):
        calls.append((symbols, use_cache))
        return _response()

    monkeypatch.setattr(fyers_model, "fetch_quotes", fake_fetch_quotes)
    monkeypatch.setattr(
        market_quotes_routes.ms,
        "compute_session_state",
        lambda _index: _eligible_session(),
    )

    result = asyncio.run(market_quotes_routes.index_quotes("NIFTY"))
    quote = result["data"]["quotes"]["nifty"]

    assert calls == [([NIFTY_SYMBOL], True)]
    assert quote["fresh"] is True
    assert quote["quoteTimeSource"] == "OBSERVED_AT"
    assert quote["providerTimeUsable"] is False


def test_market_index_quotes_closed_session_is_not_fresh(monkeypatch):
    closed_session = _eligible_session()
    closed_session["sessionState"] = "POST_CLOSE"
    closed_session["capabilities"]["autoStrikeReferenceAllowed"] = False

    monkeypatch.setattr(fyers_model, "fetch_quotes", lambda _symbols, use_cache=True: _response())
    monkeypatch.setattr(
        market_quotes_routes.ms,
        "compute_session_state",
        lambda _index: closed_session,
    )

    result = asyncio.run(market_quotes_routes.index_quotes("NIFTY"))
    quote = result["data"]["quotes"]["nifty"]

    assert quote["ltp"] == 23327.9
    assert quote["fresh"] is False
    assert quote["quoteTime"] is None
    assert quote["quoteTimeSource"] is None


def test_market_index_quotes_fetch_failure_returns_no_quote(monkeypatch):
    monkeypatch.setattr(fyers_model, "fetch_quotes", lambda _symbols, use_cache=True: None)
    monkeypatch.setattr(
        market_quotes_routes.ms,
        "compute_session_state",
        lambda _index: _eligible_session(),
    )

    result = asyncio.run(market_quotes_routes.index_quotes("NIFTY"))

    assert result["data"]["quotes"]["nifty"] is None
    assert "BROKER_UNAVAILABLE_OR_NO_TOKEN" in result["data"]["warnings"]


def test_auto_strike_live_quote_bypasses_cache_and_returns_shared_metadata(monkeypatch):
    calls = []

    def fake_fetch_quotes(symbols, use_cache=True):
        calls.append((symbols, use_cache))
        return _response()

    monkeypatch.setattr(fyers_model, "fetch_quotes", fake_fetch_quotes)

    reference, error = auto_strike_routes._resolve_reference_price(
        "NIFTY",
        "LIVE_QUOTE",
        None,
        "09:08",
        True,
    )

    assert error is None
    assert calls == [([NIFTY_SYMBOL], False)]
    assert reference["price"] == 23327.9
    assert reference["referenceFresh"] is True
    assert reference["quoteTimeSource"] == "OBSERVED_AT"
    assert reference["providerTimeUsable"] is False


def test_auto_strike_live_quote_invalid_response_fails_closed(monkeypatch):
    monkeypatch.setattr(fyers_model, "fetch_quotes", lambda _symbols, use_cache=False: None)

    reference, error = auto_strike_routes._resolve_reference_price(
        "NIFTY",
        "LIVE_QUOTE",
        None,
        "09:08",
        True,
    )

    assert reference is None
    assert error["status"] == "error"
    assert error["errorCode"] == "REFERENCE_PRICE_UNAVAILABLE"


def test_manual_reference_mode_is_unchanged():
    reference, error = auto_strike_routes._resolve_reference_price(
        "NIFTY",
        "MANUAL",
        23340,
        "09:08",
        False,
    )

    assert error is None
    assert reference == {
        "mode": "MANUAL",
        "price": 23340.0,
        "referenceTime": "09:08",
        "source": "MANUAL_TEST",
    }


def test_auto_strike_live_quote_full_preview_validates_ten_symbols(monkeypatch):
    monkeypatch.setattr(fyers_model, "fetch_quotes", lambda _symbols, use_cache=False: _response())
    monkeypatch.setattr(market_session, "compute_session_state", lambda _index, _at=None: _eligible_session())
    monkeypatch.setattr(auto_strike_routes.sm, "ensure_loaded", lambda: (True, None))
    monkeypatch.setattr(auto_strike_routes.sm, "master_info", lambda: {"rowCount": 10})
    monkeypatch.setattr(
        auto_strike_routes.sm,
        "list_expiry_dates",
        lambda _index: [date(2026, 6, 9), date(2026, 6, 30)],
    )
    monkeypatch.setattr(
        auto_strike_routes.sm,
        "lookup",
        lambda _symbol: SimpleNamespace(
            lot_size=65,
            tick_size=0.05,
            expiry="09-Jun-2026",
        ),
    )
    monkeypatch.setattr(auto_strike_routes, "_ist_today", lambda: date(2026, 6, 4))

    result = asyncio.run(
        auto_strike_routes.auto_strikes_preview(
            index="NIFTY",
            expiryMode="CURRENT_WEEKLY",
            referenceMode="LIVE_QUOTE",
            atmStep=50,
        )
    )

    assert result["status"] == "success"
    assert result["data"]["reference"]["referenceFresh"] is True
    assert result["data"]["validation"] == {
        "totalSymbols": 10,
        "foundSymbols": 10,
        "missingSymbols": [],
        "status": "PASS",
    }
