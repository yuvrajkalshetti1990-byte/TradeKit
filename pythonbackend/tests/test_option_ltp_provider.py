"""
Tests for app.services.option_ltp — read-only FYERS option LTP provider.

All tests are offline (no real broker calls). Fyers model, symbol master, and
market session are monkeypatched. No order APIs are referenced.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

# ── Helpers ───────────────────────────────────────────────────────────────────
_IST = ZoneInfo("Asia/Kolkata")

# Jun 2026 weekly expiry (not last Thursday of June → weekly format)
_EXPIRY_YY = 2026
_EXPIRY_MM = 6
_EXPIRY_DD = 12   # Thu 12-Jun-2026 is a weekly expiry (not last Thursday)

# Jun 2026 monthly expiry (last Thursday = 25-Jun-2026)
_EXPIRY_MM_MONTHLY = 6
_EXPIRY_DD_MONTHLY = 25

_STRIKE = 24000.0
_UL = "NIFTY"
_OT_CE = "CE"
_OT_PE = "PE"


def _fyers_ok_resp(symbol: str, ltp: float) -> dict[str, Any]:
    return {
        "s": "ok",
        "d": [{"n": symbol, "s": "ok", "v": {"lp": ltp, "ltt": 1234567890}}],
    }


def _fyers_err_resp(code: int = -99, message: str = "Bad request") -> dict[str, Any]:
    return {"s": "error", "code": code, "message": message}


def _make_symbol_row(tick_size: float = 0.05, lot_size: int = 75):
    """Return a mock _SymbolRow-like namedtuple."""
    row = MagicMock()
    row.tick_size = tick_size
    row.lot_size = lot_size
    return row


def _session(state: str = "NORMAL_OPEN") -> dict[str, Any]:
    return {"sessionState": state, "warnings": []}


# ── Test 1: canonical → FYERS symbol generation ───────────────────────────────

class TestSymbolGeneration:
    def test_weekly_symbol_format(self):
        from app.strategy.data_engine import build_fyers_symbol
        sym = build_fyers_symbol("NIFTY", 24000, "CE", 2026, 6, 12)
        # 12-Jun-2026 is not last Thursday → weekly compact format
        # yy=26, m=6→"6", dd="12"
        assert sym == "NSE:NIFTY2661224000CE"

    def test_monthly_symbol_format(self):
        from app.strategy.data_engine import build_fyers_symbol
        sym = build_fyers_symbol("NIFTY", 24000, "CE", 2026, 6, 25)
        # 25-Jun-2026 is last Thursday → monthly format
        assert sym == "NSE:NIFTY26JUN24000CE"

    def test_banknifty_nse_prefix(self):
        from app.strategy.data_engine import build_fyers_symbol
        sym = build_fyers_symbol("BANKNIFTY", 50000, "PE", 2026, 6, 12)
        assert sym.startswith("NSE:BANKNIFTY")

    def test_sensex_bse_prefix(self):
        from app.strategy.data_engine import build_fyers_symbol
        sym = build_fyers_symbol("SENSEX", 80000, "CE", 2026, 6, 12)
        assert sym.startswith("BSE:SENSEX")

    def test_strike_is_int_in_symbol(self):
        from app.strategy.data_engine import build_fyers_symbol
        sym = build_fyers_symbol("NIFTY", 23450.0, "CE", 2026, 6, 12)
        assert "23450" in sym
        assert "23450.0" not in sym


# ── Test 2: symbol master found ───────────────────────────────────────────────

class TestSymbolMasterFound:
    def test_symbol_master_found_returns_tick_size(self):
        from app.services.option_ltp import fetch_option_ltp
        row = _make_symbol_row(tick_size=0.05)
        expected_symbol = "NSE:NIFTY2661224000CE"

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(True, "/fake/path.csv")),
            patch("app.models.symbol_master.lookup", return_value=row),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_ok_resp(expected_symbol, 123.45)),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
            )

        assert result["status"] == "READY"
        assert result["tickSize"] == 0.05
        assert result["ltp"] == 123.45
        assert result["fresh"] is True


# ── Test 3: symbol missing → fail-closed ─────────────────────────────────────

class TestSymbolMasterMissing:
    def test_symbol_not_in_master_returns_symbol_not_found(self):
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(True, "/fake/path.csv")),
            patch("app.models.symbol_master.lookup", return_value=None),  # not found
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
            )

        assert result["status"] == "SYMBOL_NOT_FOUND"
        assert result["ltp"] is None
        assert result["fresh"] is False
        assert any("SYMBOL_NOT_IN_MASTER" in w for w in result["warnings"])

    def test_symbol_master_missing_file_continues_with_warning(self):
        """If the master file is absent, provider adds a warning but does NOT abort."""
        from app.services.option_ltp import fetch_option_ltp
        expected_symbol = "NSE:NIFTY2661224000CE"

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_ok_resp(expected_symbol, 50.00)),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=True,
            )

        assert result["status"] == "READY"
        assert any("FYERS_SYMBOL_MASTER_MISSING" in w for w in result["warnings"])


# ── Test 4: FYERS provider error → fail-closed ────────────────────────────────

class TestFyersProviderErrorFailClosed:
    def test_fyers_error_returns_provider_error(self):
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes", return_value=_fyers_err_resp(-99, "Bad request")),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "PROVIDER_ERROR"
        assert result["ltp"] is None
        assert result["fresh"] is False
        assert any("-99" in w for w in result["warnings"])

    def test_fyers_null_response_fails_closed(self):
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes", return_value=None),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "PROVIDER_ERROR"
        assert result["ltp"] is None

    def test_fyers_exception_fails_closed(self):
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes", side_effect=RuntimeError("network fail")),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "PROVIDER_ERROR"
        assert result["ltp"] is None


# ── Test 5: market closed → MARKET_CLOSED, not READY ─────────────────────────

class TestMarketClosed:
    @pytest.mark.parametrize("session_state", [
        "CLOSED", "POST_CLOSE", "PRE_OPEN_COLLECTION", "PRE_OPEN_REFERENCE", "UNKNOWN"
    ])
    def test_non_open_session_returns_market_closed(self, session_state: str):
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": session_state, "warnings": []}),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_err_resp(-99, "Bad request")),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "MARKET_CLOSED"
        assert result["ltp"] is None
        assert result["fresh"] is False
        assert result["fillRiskAssessment"] == "NOT_PROVEN_MARKET_CLOSED"

    def test_market_closed_code_minus99_captured_in_warnings(self):
        """The diagnostic quote attempt on market-closed captures FYERS -99 in warnings."""
        from app.services.option_ltp import fetch_option_ltp

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state",
                  return_value={"sessionState": "CLOSED", "warnings": []}),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_err_resp(-99, "Bad request")),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "MARKET_CLOSED"
        # The diagnostic path should have captured the -99 warning
        assert any("-99" in w or "FYERS_ERROR_MARKET_CLOSED" in w for w in result["warnings"])


# ── Test 6: finite positive LTP → READY only when fresh ──────────────────────

class TestReadyOnlyWhenFresh:
    def test_positive_ltp_in_open_session_returns_ready(self):
        from app.services.option_ltp import fetch_option_ltp
        expected_symbol = "NSE:NIFTY2661224000CE"

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_ok_resp(expected_symbol, 200.0)),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "READY"
        assert result["ltp"] == 200.0
        assert result["fresh"] is True
        assert result["timestamp"] is not None

    def test_zero_ltp_fails_closed(self):
        from app.services.option_ltp import fetch_option_ltp
        expected_symbol = "NSE:NIFTY2661224000CE"
        resp = {"s": "ok", "d": [{"n": expected_symbol, "s": "ok", "v": {"lp": 0.0}}]}

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes", return_value=resp),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "PROVIDER_ERROR"
        assert result["ltp"] is None
        assert result["fresh"] is False

    def test_negative_ltp_fails_closed(self):
        from app.services.option_ltp import fetch_option_ltp
        expected_symbol = "NSE:NIFTY2661224000CE"
        resp = {"s": "ok", "d": [{"n": expected_symbol, "s": "ok", "v": {"lp": -5.0}}]}

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(False, None)),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes", return_value=resp),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
                validate_master=False,
            )

        assert result["status"] == "PROVIDER_ERROR"
        assert result["ltp"] is None


# ── Test 7: proposed limit tick alignment ─────────────────────────────────────

class TestProposedLimitTickAlignment:
    def test_proposed_limit_is_tick_aligned(self):
        from app.services.option_ltp import fetch_option_ltp, _DEFAULT_TICK, _FAR_SAFE_TICKS_BELOW
        ltp = 123.70
        expected_symbol = "NSE:NIFTY2661224000CE"
        row = _make_symbol_row(tick_size=0.05)

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(True, "/fake/path.csv")),
            patch("app.models.symbol_master.lookup", return_value=row),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_ok_resp(expected_symbol, ltp)),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
            )

        assert result["status"] == "READY"
        limit = result["proposedFarSafeLimit"]
        tick = result["tickSize"]
        assert limit is not None and tick is not None
        # Must be tick-aligned
        ratio = limit / tick
        assert abs(ratio - round(ratio)) < 1e-6
        assert result["tickAligned"] is True
        # Must be below LTP
        assert limit < ltp
        # Must be positive
        assert limit > 0

    def test_proposed_limit_is_below_ltp(self):
        from app.services.option_ltp import fetch_option_ltp
        ltp = 50.25
        expected_symbol = "NSE:NIFTY2661224000CE"
        row = _make_symbol_row(tick_size=0.05)

        with (
            patch("app.models.symbol_master.find_master_file", return_value=(True, "/fake/path.csv")),
            patch("app.models.symbol_master.lookup", return_value=row),
            patch("app.models.market_session.compute_session_state", return_value=_session("NORMAL_OPEN")),
            patch("app.models.fyers_model._access_token", "fake_token"),
            patch("app.models.fyers_model.get_fyers_instance", return_value=MagicMock()),
            patch("app.models.fyers_model.fetch_quotes",
                  return_value=_fyers_ok_resp(expected_symbol, ltp)),
        ):
            result = fetch_option_ltp(
                underlying=_UL,
                expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
                strike=_STRIKE, option_type=_OT_CE,
            )

        assert result["proposedFarSafeLimit"] < ltp
        assert result["distanceBelowLtp"] > 0


# ── Test 8: no order API references ──────────────────────────────────────────

class TestNoOrderApiReferences:
    def test_option_ltp_module_has_no_order_calls(self):
        import ast
        import pathlib

        src = pathlib.Path(__file__).resolve().parents[1] / "app" / "services" / "option_ltp.py"
        tree = ast.parse(src.read_text())
        banned = {
            "place_order", "cancel_order", "modify_order", "square_off",
            "orderbook", "tradebook", "positions", "kite", "kite.place_order",
        }
        names_found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if node.attr in banned:
                    names_found.add(node.attr)
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in banned:
                    names_found.add(node.func.id)
        assert not names_found, f"Banned order API references found: {names_found}"


# ── Test 9: Dhan fallback scaffold returns NOT_IMPLEMENTED ───────────────────

class TestDhanFallbackScaffold:
    def test_dhan_provider_returns_not_implemented(self):
        from app.services.option_ltp import fetch_option_ltp_dhan

        result = fetch_option_ltp_dhan(
            underlying=_UL,
            expiry_yy=_EXPIRY_YY, expiry_mm=_EXPIRY_MM, expiry_dd=_EXPIRY_DD,
            strike=_STRIKE, option_type=_OT_CE,
        )

        assert result["status"] == "NOT_IMPLEMENTED"
        assert result["provider"] == "DHAN"
        assert result["ltp"] is None
        assert result["fresh"] is False
        assert "DHAN_PROVIDER_NOT_IMPLEMENTED" in result["warnings"]
        assert result["fillRiskAssessment"] == "NOT_PROVEN_PROVIDER_NOT_IMPLEMENTED"

    def test_dhan_provider_makes_no_network_call(self):
        """Dhan scaffold must not import or call any network function."""
        import ast
        import pathlib

        src = pathlib.Path(__file__).resolve().parents[1] / "app" / "services" / "option_ltp.py"
        # Find the fetch_option_ltp_dhan function body
        tree = ast.parse(src.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "fetch_option_ltp_dhan":
                func_src = ast.unparse(node)
                assert "fetch_quotes" not in func_src
                assert "fyers_model" not in func_src
                assert "requests" not in func_src
                break
