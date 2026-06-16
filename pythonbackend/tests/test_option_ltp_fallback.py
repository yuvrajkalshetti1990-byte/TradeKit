"""
LIVE-6B-P1B/P1C-B read-only LTP fallback orchestrator tests.

Covers run_ltp_preflight_orchestrated() provider chain (FYERS → ZERODHA → DHAN)
and the adapter wiring in run_ltp_preflight(). All provider calls are mocked.
No real broker call, no order API, no DB mutation, no LIVE enablement.

P1C-B additions: Zerodha real-implementation unit tests (kite.quote() mocked),
provider symbol isolation, and updated provider order assertions.
"""

from __future__ import annotations

import math
import pathlib
from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import app.services.option_ltp as olp
from app.adapters import zerodha_live_adapter as zla


@pytest.fixture(autouse=True)
def _no_designated_zerodha_account(monkeypatch):
    """Phase 2: option_ltp now PREFERS the registry strategyExecution account
    for Zerodha quote creds. Default these tests to 'no designated account' so
    they stay hermetic (no dependence on the real broker_registry.json) and
    keep exercising the best-available fallback path they were written for.
    Phase 2-specific tests re-patch this explicitly."""
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account", lambda: None
    )


# ── helpers ───────────────────────────────────────────────────────────────────

# Dynamic future expiry: the orchestrator's candidate expiry gate
# (2026-06-12) blocks past dates before any provider call. Mocked provider
# results carry their own fixed symbols, so the input date is independent.
from datetime import date as _date, timedelta as _td
_FUT = _date.today() + _td(days=7)
_KW = dict(
    underlying="NIFTY",
    expiry_yy=_FUT.year, expiry_mm=_FUT.month, expiry_dd=_FUT.day,
    strike=23300.0, option_type="CE",
)

_FYERS_SYMBOL = "NSE:NIFTY2660923300CE"


def _fyers_result(
    status: str = olp.STATUS_READY,
    fresh: bool = True,
    ltp: float | None = 120.5,
    proposed: float | None = 120.0,
    tick_aligned: bool | None = True,
    provider: str = olp.PROVIDER_FYERS,
    provider_symbol: str | None = _FYERS_SYMBOL,
) -> dict[str, Any]:
    return {
        "status": status,
        "provider": provider,
        "canonical": {
            "underlying": "NIFTY", "exchange": "NSE",
            "expiry": "2026-06-09", "strike": 23300.0, "optionType": "CE",
        },
        "providerSymbol": provider_symbol,
        "ltp": ltp,
        "timestamp": "2026-06-09T10:00:00+05:30" if fresh else None,
        "fresh": fresh,
        "freshnessReason": "MARKET_OPEN_FYERS_REST" if fresh else "MARKET_NOT_OPEN:CLOSED",
        "source": "FYERS_REST",
        "sessionState": "NORMAL_OPEN" if fresh else "CLOSED",
        "tickSize": 0.05,
        "proposedFarSafeLimit": proposed,
        "tickAligned": tick_aligned,
        "distanceBelowLtp": None,
        "fillRiskAssessment": "FILL_UNLIKELY_FAR_SAFE",
        "warnings": [],
    }


# ════════════════════════════════════════════════════════════════════════════
# Orchestrator
# ════════════════════════════════════════════════════════════════════════════

class TestOrchestrator:

    def test_fyers_ready_selected_first(self):
        """1. FYERS READY → selected first, no other provider attempted."""
        with patch.object(olp, "fetch_option_ltp", return_value=_fyers_result()):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_READY
        assert r["selectedProvider"] == olp.PROVIDER_FYERS
        assert r["fresh"] is True
        assert r["ltpProof"]["ltp"] == 120.5
        assert r["proposedFarSafeLimit"] == 120.0
        # FYERS proved it → DHAN/ZERODHA never attempted
        assert len(r["providerAttempts"]) == 1
        assert r["providerAttempts"][0]["provider"] == olp.PROVIDER_FYERS

    def test_fyers_fail_dhan_not_implemented_blocked(self):
        """2. FYERS fail + ZERODHA fail + DHAN NOT_IMPLEMENTED → BLOCKED.
        Priority: FYERS → ZERODHA → DHAN."""
        zerodha_fail = _fyers_result(
            status=olp.STATUS_PROVIDER_ERROR, fresh=False, ltp=None,
            proposed=None, tick_aligned=None, provider=olp.PROVIDER_ZERODHA,
            provider_symbol=None,
        )
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ), patch.object(olp, "fetch_option_ltp_zerodha", return_value=zerodha_fail):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_BLOCKED
        assert r["selectedProvider"] is None
        assert r["proposedFarSafeLimit"] is None
        assert r["fresh"] is False
        # all three attempted, new order: FYERS → ZERODHA → DHAN
        provs = [a["provider"] for a in r["providerAttempts"]]
        assert provs == [olp.PROVIDER_FYERS, olp.PROVIDER_ZERODHA, olp.PROVIDER_DHAN]
        # ltpProof retains the primary (FYERS) failure for caller reason-mapping
        assert r["ltpProof"]["status"] == olp.STATUS_PROVIDER_ERROR

    def test_fyers_fail_dhan_ready_mocked_selected(self):
        """3. FYERS fail + ZERODHA fail + DHAN READY (mocked) → DHAN selected.
        Priority FYERS → ZERODHA → DHAN; DHAN only reached after ZERODHA fails."""
        dhan_ready = _fyers_result(provider=olp.PROVIDER_DHAN, provider_symbol="DHAN:SECID:45678")
        zerodha_fail = _fyers_result(
            status=olp.STATUS_MARKET_CLOSED, fresh=False, ltp=None,
            proposed=None, tick_aligned=None, provider=olp.PROVIDER_ZERODHA,
            provider_symbol=None,
        )
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_MARKET_CLOSED, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ), patch.object(olp, "fetch_option_ltp_zerodha", return_value=zerodha_fail), \
           patch.object(olp, "fetch_option_ltp_dhan", return_value=dhan_ready):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_READY
        assert r["selectedProvider"] == olp.PROVIDER_DHAN
        assert r["ltpProof"]["providerSymbol"] == "DHAN:SECID:45678"
        provs = [a["provider"] for a in r["providerAttempts"]]
        assert provs == [olp.PROVIDER_FYERS, olp.PROVIDER_ZERODHA, olp.PROVIDER_DHAN]

    def test_all_providers_fail_blocked(self):
        """4. All providers fail → BLOCKED, no proposed limit, fail closed."""
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ):
            # DHAN uses NOT_IMPLEMENTED stub; ZERODHA runs real function (fails in test env)
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_BLOCKED
        assert r["selectedProvider"] is None
        assert r["proposedFarSafeLimit"] is None
        assert r["fresh"] is False

    def test_market_closed_primary_no_go(self):
        """5. Market closed from primary → no GO (BLOCKED)."""
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_MARKET_CLOSED, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_BLOCKED
        assert r["selectedProvider"] is None

    def test_stale_quote_no_go(self):
        """6. Stale quote → no GO (fresh=False is never a GO)."""
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_READY, fresh=False),
        ):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_BLOCKED
        assert r["selectedProvider"] is None

    def test_tick_not_aligned_no_go(self):
        """6b. READY but tickAligned False → no GO."""
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(tick_aligned=False),
        ):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_BLOCKED

    def test_provider_attempts_included(self):
        """7. providerAttempts is populated with structured entries."""
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert len(r["providerAttempts"]) == 3
        for a in r["providerAttempts"]:
            assert set(a.keys()) >= {"provider", "status", "providerSymbol", "reason", "warnings"}  # latencyMs added Phase 5 (additive)

    def test_symbols_not_mixed(self):
        """8. Each provider attempt carries only its own symbol; providers never share symbols."""
        zerodha_fail = _fyers_result(
            status=olp.STATUS_PROVIDER_ERROR, fresh=False, ltp=None,
            proposed=None, tick_aligned=None, provider=olp.PROVIDER_ZERODHA,
            provider_symbol=None,
        )
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ), patch.object(olp, "fetch_option_ltp_zerodha", return_value=zerodha_fail):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        by_prov = {a["provider"]: a for a in r["providerAttempts"]}
        assert by_prov[olp.PROVIDER_FYERS]["providerSymbol"] == _FYERS_SYMBOL
        # Dhan NOT_IMPLEMENTED stub exposes no symbol
        assert by_prov[olp.PROVIDER_DHAN]["providerSymbol"] is None
        # Zerodha failed — no symbol resolved in this mock
        assert by_prov[olp.PROVIDER_ZERODHA]["providerSymbol"] is None
        # Zerodha is now a real provider, status is PROVIDER_ERROR not NOT_SUPPORTED
        assert by_prov[olp.PROVIDER_ZERODHA]["status"] != olp.STATUS_NOT_SUPPORTED

    def test_zerodha_ready_wins_before_dhan(self):
        """8b. FYERS fail + Zerodha READY → Zerodha selected; DHAN never reached.
        Confirms Zerodha is tried before DHAN in the new priority order."""
        zerodha_ready = _fyers_result(
            provider=olp.PROVIDER_ZERODHA, provider_symbol="NFO:NIFTY2660923300CE",
        )
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ), patch.object(olp, "fetch_option_ltp_zerodha", return_value=zerodha_ready):
            r = olp.run_ltp_preflight_orchestrated(**_KW)
        assert r["status"] == olp.STATUS_READY
        assert r["selectedProvider"] == olp.PROVIDER_ZERODHA
        assert r["ltpProof"]["providerSymbol"] == "NFO:NIFTY2660923300CE"
        # DHAN not in attempts because Zerodha proved a quote first
        provs = [a["provider"] for a in r["providerAttempts"]]
        assert provs == [olp.PROVIDER_FYERS, olp.PROVIDER_ZERODHA]


# ════════════════════════════════════════════════════════════════════════════
# Static safety: no order API calls / no DB mutation in the quote path
# ════════════════════════════════════════════════════════════════════════════

class TestSafetyStatic:

    SRC = pathlib.Path(olp.__file__).read_text()

    def test_no_order_api_calls(self):
        """9. option_ltp.py never CALLS any order-execution API.

        AST-based: inspects called function names + attribute access, so the
        safety docstring (which names place_order/cancel_order in prose) does not
        trip the check — only real calls would.
        """
        import ast as _ast
        tree = _ast.parse(self.SRC)
        forbidden = {
            "place_order", "cancel_order", "modify_order", "square_off",
            "orderbook", "tradebook", "get_positions", "get_orderbook",
            "insert_live_order", "update_live_order_status", "get_db_connection",
        }
        called: set[str] = set()
        attrs: set[str] = set()
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Call):
                f = node.func
                if isinstance(f, _ast.Name):
                    called.add(f.id)
                elif isinstance(f, _ast.Attribute):
                    called.add(f.attr)
            elif isinstance(node, _ast.Attribute):
                attrs.add(node.attr)
        hit = (called | attrs) & forbidden
        assert not hit, f"forbidden order/DB call(s) present: {sorted(hit)}"

    def test_no_db_mutation(self):
        """10. option_ltp.py never opens a DB connection or mutates tables."""
        for token in ["get_db_connection", "INSERT INTO", "UPDATE ", "DELETE FROM",
                      "insert_live_order", "update_live_order_status"]:
            assert token not in self.SRC, f"forbidden DB token present: {token}"

    def test_no_live_enablement(self):
        """No LIVE-mode flip or execution-mode mutation in the quote path."""
        for token in ["LIVE_ENABLED", "execution_mode =", "enable_live", "set_live"]:
            assert token not in self.SRC, f"forbidden LIVE token present: {token}"


# ════════════════════════════════════════════════════════════════════════════
# Adapter wiring: run_ltp_preflight preserves contract + adds new keys
# ════════════════════════════════════════════════════════════════════════════

class TestAdapterWiring:

    @pytest.mark.asyncio
    async def test_adapter_go_passes_selected_provider(self):
        with patch.object(olp, "fetch_option_ltp", return_value=_fyers_result()):
            r = await zla.run_ltp_preflight(
                underlying="NIFTY", expiry=_FUT, strike=23300.0, option_type="CE",
            )
        assert r["go"] is True
        assert r["reason"] == "LTP_PROVEN"
        assert r["ltpProof"]["status"] == "READY"
        assert r["selectedProvider"] == olp.PROVIDER_FYERS
        assert isinstance(r["providerAttempts"], list) and len(r["providerAttempts"]) == 1

    @pytest.mark.asyncio
    async def test_adapter_blocked_fails_closed(self):
        with patch.object(
            olp, "fetch_option_ltp",
            return_value=_fyers_result(status=olp.STATUS_MARKET_CLOSED, fresh=False,
                                       ltp=None, proposed=None, tick_aligned=None),
        ):
            r = await zla.run_ltp_preflight(
                underlying="NIFTY", expiry=_FUT, strike=23300.0, option_type="CE",
            )
        assert r["go"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED
        assert r["ltpProof"]["status"] == "MARKET_CLOSED"
        assert r["selectedProvider"] is None
        assert len(r["providerAttempts"]) == 3


# ════════════════════════════════════════════════════════════════════════════
# P1C-B: Zerodha real-implementation unit tests
# kite.quote() is mocked; no network call, no order API, no DB mutation
# ════════════════════════════════════════════════════════════════════════════

_KW_Z = dict(
    underlying="NIFTY",
    expiry_yy=_FUT.year, expiry_mm=_FUT.month, expiry_dd=_FUT.day,
    strike=23300.0, option_type="CE",
)
_ZERODHA_PROVIDER_SYMBOL = "NFO:NIFTY2660923300CE"
_ZERODHA_TRADINGSYMBOL = "NIFTY2660923300CE"


def _mock_zerodha_ref(
    tradingsymbol: str = _ZERODHA_TRADINGSYMBOL,
    exchange_segment: str = "NFO",
    tick_size: float = 0.05,
) -> MagicMock:
    ref = MagicMock()
    ref.tradingsymbol = tradingsymbol
    ref.exchange_segment = exchange_segment
    ref.tick_size = tick_size
    ref.lot_size = 65
    return ref


def _mock_kite_quote(provider_symbol: str, ltp: float) -> MagicMock:
    kite = MagicMock()
    kite.quote.return_value = {
        provider_symbol: {
            "last_price": ltp,
            "ohlc": {"open": ltp - 2, "high": ltp + 5, "low": ltp - 5, "close": ltp},
        }
    }
    return kite


class TestZerodhaFallback:
    """Unit tests for fetch_option_ltp_zerodha() with mocked kite.quote()."""

    def test_zerodha_ltp_returns_ready_on_valid_quote(self):
        """kite.quote() returns valid LTP → status=READY, source=ZERODHA_REST.

        Token comes from the validated Broker Registry account (LIVE-6B-P1D), not
        the module-level zerodha-token.json (_access_token)."""
        mock_ref = _mock_zerodha_ref()
        mock_kite = _mock_kite_quote(_ZERODHA_PROVIDER_SYMBOL, ltp=120.5)

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=mock_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_READY
        assert result["provider"] == olp.PROVIDER_ZERODHA
        assert result["source"] == olp.SOURCE_ZERODHA_REST
        assert result["fresh"] is True
        assert result["ltp"] == pytest.approx(120.5)
        assert result["providerSymbol"] == _ZERODHA_PROVIDER_SYMBOL
        assert result["proposedFarSafeLimit"] is not None
        assert result["tickAligned"] is True

    def test_zerodha_provider_symbol_uses_nfo_prefix(self):
        """providerSymbol is 'NFO:TRADINGSYMBOL' — never FYERS 'NSE:NIFTY...' format."""
        mock_ref = _mock_zerodha_ref()
        mock_kite = _mock_kite_quote(_ZERODHA_PROVIDER_SYMBOL, ltp=100.0)

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=mock_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        ps = result["providerSymbol"]
        assert ps is not None
        assert ps.startswith("NFO:"), f"Zerodha symbol must start with 'NFO:', got: {ps!r}"
        assert not ps.startswith("NSE:NIFTY2"), (
            f"Zerodha symbol must NOT be FYERS-format 'NSE:NIFTY...', got: {ps!r}"
        )

    def test_zerodha_far_safe_limit_percentage_aware(self):
        """proposedFarSafeLimit = ltp − max(5%·ltp, ₹5, 20 ticks), tick-aligned down."""
        ltp = 120.5
        tick = 0.05
        distance_target = max(0.05 * ltp, 5.0, 20 * tick)  # 6.025 (5% dominates)
        expected_limit = math.floor((ltp - distance_target) / tick) * tick  # 114.45
        mock_ref = _mock_zerodha_ref()
        mock_kite = _mock_kite_quote(_ZERODHA_PROVIDER_SYMBOL, ltp=ltp)

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=mock_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["proposedFarSafeLimit"] == pytest.approx(expected_limit)
        assert result["tickAligned"] is True
        # Meaningfully below market, honestly classified.
        assert result["fillRiskAssessment"] == "FAR_SAFE_RESTING"
        assert result["distanceBelowPercent"] >= 3.0

    def test_zerodha_market_closed_returns_market_closed(self):
        """Market not NORMAL_OPEN → STATUS_MARKET_CLOSED, fresh=False."""
        mock_ref = _mock_zerodha_ref()

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "PRE_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_MARKET_CLOSED
        assert result["fresh"] is False
        assert result["source"] == olp.SOURCE_ZERODHA_REST

    def test_zerodha_token_missing_returns_token_missing(self):
        """No usable registry token → STATUS_TOKEN_MISSING."""
        mock_ref = _mock_zerodha_ref()

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=None),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_TOKEN_MISSING
        assert result["source"] == olp.SOURCE_ZERODHA_REST

    def test_zerodha_resolver_fail_returns_symbol_not_found(self):
        """ZerodhaResolutionError → STATUS_SYMBOL_NOT_FOUND, source=ZERODHA_REST."""
        from app.adapters.zerodha_resolver import ZerodhaResolutionError

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  side_effect=ZerodhaResolutionError(
                      "ZERODHA_INSTRUMENT_NOT_FOUND",
                      "not in master",
                  )),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_SYMBOL_NOT_FOUND
        assert result["provider"] == olp.PROVIDER_ZERODHA
        assert result["source"] == olp.SOURCE_ZERODHA_REST

    def test_zerodha_zero_ltp_returns_provider_error(self):
        """kite.quote() returns ltp=0 → STATUS_PROVIDER_ERROR, not READY."""
        mock_ref = _mock_zerodha_ref()
        mock_kite = _mock_kite_quote(_ZERODHA_PROVIDER_SYMBOL, ltp=0.0)

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=mock_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_PROVIDER_ERROR
        assert result["fresh"] is False

    def test_zerodha_kite_none_returns_token_missing(self):
        """build_readonly_kite_instance() returns None → STATUS_TOKEN_MISSING."""
        mock_ref = _mock_zerodha_ref()

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=None),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_TOKEN_MISSING
        assert result["source"] == olp.SOURCE_ZERODHA_REST

    def test_zerodha_quote_exception_returns_provider_error(self):
        """kite.quote() raises exception → STATUS_PROVIDER_ERROR."""
        mock_ref = _mock_zerodha_ref()
        bad_kite = MagicMock()
        bad_kite.quote.side_effect = Exception("connection refused")

        with (
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=bad_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            result = olp.fetch_option_ltp_zerodha(**_KW_Z)

        assert result["status"] == olp.STATUS_PROVIDER_ERROR
        assert result["source"] == olp.SOURCE_ZERODHA_REST

    def test_fyers_symbol_never_used_for_zerodha_call(self):
        """Orchestrator: when Zerodha wins, its kite.quote() receives NFO symbol not NSE:NIFTY."""
        mock_ref = _mock_zerodha_ref()
        mock_kite = _mock_kite_quote(_ZERODHA_PROVIDER_SYMBOL, ltp=110.0)
        fyers_fail = _fyers_result(status=olp.STATUS_PROVIDER_ERROR, fresh=False,
                                   ltp=None, proposed=None, tick_aligned=None)

        with (
            patch.object(olp, "fetch_option_ltp", return_value=fyers_fail),
            patch("app.adapters.zerodha_resolver.resolve_zerodha_instrument",
                  return_value=mock_ref),
            patch("app.services.broker_registry.get_zerodha_instrument_refresh_creds",
                  return_value=("test_api_key", "test_token")),
            patch("app.models.zerodha_model.build_readonly_kite_instance",
                  return_value=mock_kite),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "NORMAL_OPEN", "warnings": []}),
        ):
            r = olp.run_ltp_preflight_orchestrated(**_KW_Z)

        assert r["status"] == olp.STATUS_READY
        assert r["selectedProvider"] == olp.PROVIDER_ZERODHA
        called_symbol = mock_kite.quote.call_args[0][0][0]
        assert called_symbol == _ZERODHA_PROVIDER_SYMBOL, (
            f"kite.quote() must receive Zerodha NFO symbol, got: {called_symbol!r}"
        )
        assert called_symbol.startswith("NFO:"), "kite.quote() symbol must start with NFO:"
