"""
LIVE-6B LTP preflight integration tests.

Tests for run_ltp_preflight() standalone + wiring inside submit_manual_test_limit_order.
No real broker calls; fyers model and symbol master are monkeypatched.
No order is placed in any test.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio

from app.adapters import zerodha_live_adapter as zla

# ── Fixtures / helpers ────────────────────────────────────────────────────────

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"

VALID_CONFIRM = zla.REQUIRED_CONFIRMATION_TEXT

_EXPIRY = date(2026, 6, 9)    # weekly — present in zerodha_instruments_sample.csv
# Dynamic future expiry for standalone preflight tests: the candidate expiry
# gate (2026-06-12) blocks past dates BEFORE providers, so these must not
# pin a calendar date. Submit-gate tests keep _EXPIRY (their preflight is
# mocked; the resolver needs the fixture-CSV date).
from datetime import timedelta as _td
_EXPIRY_FUTURE = date.today() + _td(days=7)
_STRIKE = 23300.0
_UNDERLYING = "NIFTY"
_OT = "CE"

_FYERS_SYMBOL = "NSE:NIFTY2660923300CE"


def _ltp_result(
    status: str = "READY",
    fresh: bool = True,
    ltp: float | None = 120.5,
    proposed: float | None = 120.0,
    tick_aligned: bool | None = True,
    session_state: str = "NORMAL_OPEN",
) -> dict[str, Any]:
    return {
        "status": status,
        "provider": "FYERS",
        "canonical": {
            "underlying": "NIFTY", "exchange": "NSE",
            "expiry": "2026-06-09", "strike": 23300.0, "optionType": "CE",
        },
        "providerSymbol": _FYERS_SYMBOL,
        "ltp": ltp,
        "timestamp": "2026-06-09T10:00:00+05:30" if fresh else None,
        "fresh": fresh,
        "freshnessReason": "MARKET_OPEN_FYERS_REST" if fresh else f"MARKET_NOT_OPEN:{session_state}",
        "source": "FYERS_REST",
        "sessionState": session_state,
        "tickSize": 0.05,
        "proposedFarSafeLimit": proposed,
        "tickAligned": tick_aligned,
        "distanceBelowLtp": round((ltp or 0) - (proposed or 0), 6) if ltp and proposed else None,
        "fillRiskAssessment": "FILL_UNLIKELY_FAR_SAFE" if fresh else "NOT_PROVEN_MARKET_CLOSED",
        "warnings": [],
    }


@pytest_asyncio.fixture()
async def db(tmp_path, monkeypatch):
    """Throwaway DB + env gate enabled + mocked Kite profile + mocked resolver."""
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live6b_ltp.db")
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    await dbase.init_db()

    from app.adapters import zerodha_auth as za
    from app.adapters.zerodha_auth import ZerodhaProfileValidationResult, VALID
    monkeypatch.setattr(
        za, "validate_zerodha_profile",
        lambda account, **kw: ZerodhaProfileValidationResult(
            status=VALID, user_id="U1", broker="ZERODHA",
        ),
    )
    import app.adapters.zerodha_resolver as zr
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)

    # Phase 1E: registry strategyExecution account matches the test creds
    # (api_key="testkey", profile user_id="U1") so the token-source gate
    # passes and these tests keep exercising the LTP gate specifically.
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "acct1", "clientId": "U1", "apiKey": "testkey",
                 "accessToken": "testtoken", "tokenStatus": "VALID"},
    )
    return dbase


def _submit_kwargs(**overrides) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        underlying=_UNDERLYING,
        expiry=_EXPIRY,
        strike=_STRIKE,
        option_type=_OT,
        limit_price=1.00,
        lots=1,
        product="MIS",
        validity="DAY",
        api_key="testkey",
        access_token="testtoken",
        confirmation=VALID_CONFIRM,
        source=zla.MANUAL_SUBMIT_SOURCE,
        master_path=FIXTURE,
        http_post=lambda u, h, d: (200, {"status": "success", "data": {"order_id": "K123"}}),
        use_fresh_far_safe_limit=True,  # M1.1: submit uses the safe computed far-safe limit
    )
    base.update(overrides)
    return base


# ════════════════════════════════════════════════════════════════════════════
# run_ltp_preflight standalone
# ════════════════════════════════════════════════════════════════════════════

class TestRunLtpPreflightStandalone:

    @pytest.mark.asyncio
    async def test_ready_ltp_returns_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp", return_value=_ltp_result()):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is True
        assert result["reason"] == "LTP_PROVEN"
        assert result["ltpProof"]["status"] == "READY"
        assert result["ltpProof"]["ltp"] == 120.5

    @pytest.mark.asyncio
    async def test_market_closed_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(status="MARKET_CLOSED", fresh=False, ltp=None,
                                            proposed=None, tick_aligned=None, session_state="CLOSED")):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED
        assert result["ltpProof"]["ltp"] is None

    @pytest.mark.asyncio
    async def test_provider_error_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(status="PROVIDER_ERROR", fresh=False, ltp=None,
                                            proposed=None, tick_aligned=None)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_PROVIDER_ERROR

    @pytest.mark.asyncio
    async def test_stale_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(status="STALE", fresh=False)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_STALE

    @pytest.mark.asyncio
    async def test_symbol_not_found_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(status="SYMBOL_NOT_FOUND", fresh=False, ltp=None,
                                            proposed=None, tick_aligned=None)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_SYMBOL_NOT_FOUND

    @pytest.mark.asyncio
    async def test_no_proposed_limit_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(proposed=None)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        # LTP proven fresh but no usable far-safe limit -> specific honest reason.
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_FAR_SAFE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_tick_not_aligned_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(tick_aligned=False)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_TICK_NOT_ALIGNED

    @pytest.mark.asyncio
    async def test_not_fresh_returns_no_go(self):
        with patch("app.services.option_ltp.fetch_option_ltp",
                   return_value=_ltp_result(status="READY", fresh=False)):
            result = await zla.run_ltp_preflight(
                underlying=_UNDERLYING, expiry=_EXPIRY_FUTURE, strike=_STRIKE, option_type=_OT,
            )
        assert result["go"] is False
        assert result["reason"] == zla.MANUAL_SUBMIT_LTP_NOT_FRESH


# ════════════════════════════════════════════════════════════════════════════
# LTP gate inside submit_manual_test_limit_order
# ════════════════════════════════════════════════════════════════════════════

class TestLtpGateInSubmit:

    @pytest.mark.asyncio
    async def test_ltp_ready_gate_passes_submit_proceeds(self, db):
        """When LTP is READY, the submit proceeds past the LTP gate to the broker call."""
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value={"go": True, "reason": "LTP_PROVEN",
                                 "selectedProvider": "FYERS",
                                 "ltpProof": _ltp_result()}):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        # The test mock broker returns success
        assert r["accepted"] is True
        assert r["sendOrder"] is True
        assert "ltpProof" in r
        assert r["ltpProof"]["status"] == "READY"

    @pytest.mark.asyncio
    async def test_ltp_market_closed_blocks_submit(self, db):
        """MARKET_CLOSED LTP proof must block submit before DB write."""
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED,
                  "ltpProof": _ltp_result(status="MARKET_CLOSED", fresh=False, ltp=None,
                                          proposed=None, tick_aligned=None, session_state="CLOSED")}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED
        assert r["sendOrder"] is False
        assert "ltpProof" in r
        assert r["ltpProof"]["status"] == "MARKET_CLOSED"

    @pytest.mark.asyncio
    async def test_ltp_provider_error_blocks_submit(self, db):
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_PROVIDER_ERROR,
                  "ltpProof": _ltp_result(status="PROVIDER_ERROR", fresh=False, ltp=None,
                                          proposed=None, tick_aligned=None)}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_PROVIDER_ERROR

    @pytest.mark.asyncio
    async def test_ltp_stale_blocks_submit(self, db):
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_STALE,
                  "ltpProof": _ltp_result(status="STALE", fresh=False)}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_STALE

    @pytest.mark.asyncio
    async def test_ltp_symbol_not_found_blocks_submit(self, db):
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_SYMBOL_NOT_FOUND,
                  "ltpProof": _ltp_result(status="SYMBOL_NOT_FOUND", fresh=False, ltp=None,
                                          proposed=None, tick_aligned=None)}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_SYMBOL_NOT_FOUND

    @pytest.mark.asyncio
    async def test_no_proposed_limit_blocks_submit(self, db):
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_NOT_PROVEN,
                  "ltpProof": _ltp_result(proposed=None)}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_LTP_NOT_PROVEN

    @pytest.mark.asyncio
    async def test_ltp_gate_after_env_gate(self, db, monkeypatch):
        """Env gate fires before LTP gate — LTP must not be called when env is disabled."""
        monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "false")
        called = []
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   side_effect=lambda **kw: called.append(1) or {"go": True, "reason": "LTP_PROVEN",
                                                                  "ltpProof": _ltp_result()}):
            r = await zla.submit_manual_test_limit_order(**_submit_kwargs())
        assert r["accepted"] is False
        assert r["reason"] == zla.MANUAL_SUBMIT_TEST_DISABLED
        assert called == [], "LTP preflight must not fire when env gate is disabled"


# ════════════════════════════════════════════════════════════════════════════
# Safety checks
# ════════════════════════════════════════════════════════════════════════════

class TestSafety:

    def test_run_ltp_preflight_has_no_order_api_calls(self):
        """run_ltp_preflight must contain no broker order API references."""
        src_file = pathlib.Path(__file__).resolve().parents[1] / "app" / "adapters" / "zerodha_live_adapter.py"
        tree = ast.parse(src_file.read_text())

        preflight_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "run_ltp_preflight":
                preflight_node = node
                break

        assert preflight_node is not None, "run_ltp_preflight not found"

        banned = {"place_order", "cancel_order", "modify_order", "square_off",
                  "orderbook", "tradebook"}
        found: set[str] = set()
        for node in ast.walk(preflight_node):
            if isinstance(node, ast.Attribute) and node.attr in banned:
                found.add(node.attr)
        assert not found, f"Banned order API calls in run_ltp_preflight: {found}"

    def test_no_strategy_runner_import_in_ltp_preflight(self):
        src_file = pathlib.Path(__file__).resolve().parents[1] / "app" / "services" / "option_ltp.py"
        tree = ast.parse(src_file.read_text())
        imported_modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.append(node.module)
        bad = [m for m in imported_modules if "strategy_runner" in m.lower()]
        assert not bad, f"option_ltp must not import strategy_runner; found: {bad}"

    @pytest.mark.asyncio
    async def test_ltp_no_go_does_not_write_db(self, db):
        """When LTP gate fails, no live_order row should be created in DB."""
        from db import live_models as lm
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED,
                  "ltpProof": _ltp_result(status="MARKET_CLOSED", fresh=False, ltp=None,
                                          proposed=None, tick_aligned=None, session_state="CLOSED")}
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            await zla.submit_manual_test_limit_order(**_submit_kwargs())

        orders = await lm.get_open_live_orders()
        assert orders == [], "No live_order must be created when LTP gate blocks"

    @pytest.mark.asyncio
    async def test_ltp_no_go_does_not_call_broker(self, db):
        """When LTP gate fails, the broker HTTP call must not be made."""
        _no_go = {"go": False, "reason": zla.MANUAL_SUBMIT_LTP_MARKET_CLOSED,
                  "ltpProof": _ltp_result(status="MARKET_CLOSED", fresh=False, ltp=None,
                                          proposed=None, tick_aligned=None, session_state="CLOSED")}
        broker_called = []
        with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight",
                   return_value=_no_go):
            await zla.submit_manual_test_limit_order(
                **_submit_kwargs(
                    http_post=lambda u, h, d: broker_called.append(1) or (200, {}),
                )
            )
        assert broker_called == [], "Broker must not be called when LTP gate blocks"
