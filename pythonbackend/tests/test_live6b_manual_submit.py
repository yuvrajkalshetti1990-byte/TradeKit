"""
LIVE-6B tests — Manual controlled Zerodha real-submit test path.

All broker calls are mocked. No real order is placed. No network call is made.
Tests cover: env gate, confirmation gate, rejected order shapes, reconciliation
block, active-order block, mocked submit lifecycle, ambiguous submit,
DB-write failure after broker success, cancel lifecycle, ambiguous cancel,
and StrategyRunner isolation.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from unittest.mock import patch

from app.adapters import zerodha_live_adapter as zla

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"

# ── Shared helpers ────────────────────────────────────────────────────────────

VALID_CONFIRM = zla.REQUIRED_CONFIRMATION_TEXT
BAD_CONFIRM = "wrong_text"

# Mocked Kite success response
_MOCK_BROKER_ORDER_ID = "KITE123456"
_MOCK_PLACE_SUCCESS: tuple[int, dict[str, Any]] = (
    200,
    {"status": "success", "data": {"order_id": _MOCK_BROKER_ORDER_ID}},
)
_MOCK_PLACE_AMBIGUOUS: tuple[int, dict[str, Any]] = (
    500,
    {"status": "error", "message": "internal error"},
)
_MOCK_CANCEL_SUCCESS: tuple[int, dict[str, Any]] = (
    200,
    {"status": "success", "data": {"order_id": _MOCK_BROKER_ORDER_ID}},
)
_MOCK_CANCEL_AMBIGUOUS: tuple[int, dict[str, Any]] = (
    503,
    {"status": "error", "message": "gateway timeout"},
)


def _mock_post(response: tuple[int, dict[str, Any]]):
    """Return a callable that returns the given (status_code, body) tuple."""
    def _caller(url, headers, form_data):
        return response
    return _caller


def _mock_delete(response: tuple[int, dict[str, Any]]):
    def _caller(url, headers):
        return response
    return _caller


def _submit_kwargs(**overrides) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        underlying="NIFTY",
        expiry=date(2026, 6, 9),
        strike=23300.0,
        option_type="CE",
        limit_price=1.00,
        lots=1,
        product="MIS",
        validity="DAY",
        api_key="testkey",
        access_token="testtoken",
        confirmation=VALID_CONFIRM,
        source=zla.MANUAL_SUBMIT_SOURCE,
        master_path=FIXTURE,
        http_post=_mock_post(_MOCK_PLACE_SUCCESS),
        use_fresh_far_safe_limit=True,  # M1.1: happy path uses safe computed limit
    )
    base.update(overrides)
    return base


_LTP_GO = {
    "go": True,
    "reason": "LTP_PROVEN",
    "selectedProvider": "FYERS",
    "ltpProof": {
        "status": "READY",
        "fresh": True,
        "ltp": 100.0,
        "proposedFarSafeLimit": 99.5,
        "tickAligned": True,
        "tickSize": 0.05,
        "sessionState": "NORMAL_OPEN",
        "fillRiskAssessment": "FAR_SAFE_RESTING",
    },
}


@pytest_asyncio.fixture()
async def db(tmp_path, monkeypatch):
    """Throwaway DB + env gate enabled + mocked Kite profile."""
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live6b.db")
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    await dbase.init_db()

    # Patch validate_zerodha_profile to return VALID (avoids real network call).
    from app.adapters import zerodha_auth as za
    from app.adapters.zerodha_auth import ZerodhaProfileValidationResult, VALID
    monkeypatch.setattr(
        za, "validate_zerodha_profile",
        lambda account, **kw: ZerodhaProfileValidationResult(
            status=VALID, user_id="U1", broker="ZERODHA",
        ),
    )
    # Patch resolver_readiness to return READY.
    import app.adapters.zerodha_resolver as zr
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)

    # Phase 1E: registry-designated strategyExecution account matches the
    # test creds (api_key="testkey", profile user_id="U1") so the token-source
    # gate passes in all pre-existing scenarios.
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "acct1", "clientId": "U1", "apiKey": "testkey",
                 "accessToken": "testtoken", "tokenStatus": "VALID"},
    )

    return dbase


# ── Helper: insert a live_order and advance to a blocking state ───────────────

async def _make_blocking_order(status: str = "SUBMITTED") -> str:
    import db.live_models as lm
    oid = await lm.insert_live_order({
        "execution_broker": "ZERODHA",
        "broker_symbol": "NIFTY2660923300CE",
        "order_side": "BUY", "transaction_type": "BUY",
        "order_type": "LIMIT", "product_type": "MIS", "validity": "DAY",
        "requested_qty": 65, "pending_qty": 65, "status": "CREATED",
    })
    import db.live_models as lm2
    if status == "SUBMITTED":
        await lm2.update_live_order_status(oid, "SUBMITTING")
        await lm2.update_live_order_status(
            oid, "SUBMITTED", extra={"broker_order_id": "EXISTING123"},
        )
    elif status == "UNKNOWN":
        await lm2.update_live_order_status(
            oid, "UNKNOWN",
            extra={"reconciliation_status": "RECONCILIATION_REQUIRED",
                   "reconciliation_reason": "TEST"},
        )
    return oid


# ════════════════════════════════════════════════════════════════════════════
# 1. Env gate disabled
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_gate_env_disabled(monkeypatch):
    """When env gate is false, no broker call and no DB write."""
    monkeypatch.delenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, raising=False)
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "false")
    called = []
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(http_post=lambda u, h, d: called.append(1) or (200, {}))
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_TEST_DISABLED
    assert r["sendOrder"] is False
    assert called == [], "broker must not be called when gate is disabled"


# ════════════════════════════════════════════════════════════════════════════
# 2. Bad confirmation text
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_bad_confirmation_rejected(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    called = []
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(
            confirmation=BAD_CONFIRM,
            http_post=lambda u, h, d: called.append(1) or (200, {}),
        )
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BAD_CONFIRMATION
    assert called == []


# ════════════════════════════════════════════════════════════════════════════
# 3. Rejected order shapes
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_wrong_source_rejected(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(source="STRATEGY")
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BAD_SOURCE


@pytest.mark.asyncio
async def test_lots_not_1_rejected(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    r = await zla.submit_manual_test_limit_order(**_submit_kwargs(lots=2))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BAD_LOTS


@pytest.mark.asyncio
async def test_unsupported_underlying_rejected(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    r = await zla.submit_manual_test_limit_order(**_submit_kwargs(underlying="BANKNIFTY"))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BAD_UNDERLYING


@pytest.mark.asyncio
async def test_non_tick_aligned_price_rejected(monkeypatch, tmp_path):
    """Price not aligned to 0.05 tick must be rejected."""
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    from app.adapters import zerodha_auth as za
    from app.adapters.zerodha_auth import ZerodhaProfileValidationResult, VALID
    monkeypatch.setattr(
        za, "validate_zerodha_profile",
        lambda account, **kw: ZerodhaProfileValidationResult(status=VALID, broker="ZERODHA"),
    )
    import app.adapters.zerodha_resolver as zr
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(limit_price=1.03)  # 1.03 / 0.05 = 20.6 → not aligned
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BAD_TICK


# ════════════════════════════════════════════════════════════════════════════
# 4. Reconciliation blocking state
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reconciliation_blocked(db, monkeypatch):
    import db.live_models as lm
    await lm.save_reconciliation_state({
        "broker": "ZERODHA",
        "status": "BLOCKING",
        "reason": "open_unknown_orders",
    })
    called = []
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(http_post=lambda u, h, d: called.append(1) or (200, {}))
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_RECONCILIATION_BLOCKED
    assert called == []


# ════════════════════════════════════════════════════════════════════════════
# 5. Active live_order in blocking state
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_active_order_blocks_submit(db):
    await _make_blocking_order("SUBMITTED")
    called = []
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(http_post=lambda u, h, d: called.append(1) or (200, {}))
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS
    assert called == []


@pytest.mark.asyncio
async def test_unknown_order_blocks_submit(db):
    await _make_blocking_order("UNKNOWN")
    called = []
    r = await zla.submit_manual_test_limit_order(
        **_submit_kwargs(http_post=lambda u, h, d: called.append(1) or (200, {}))
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS
    assert called == []


# ════════════════════════════════════════════════════════════════════════════
# 6. Successful mocked submit
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_mocked_submit_happy_path(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append({"url": url, "form": form_data})
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    # One broker call only.
    assert len(calls) == 1, "exactly one broker call"
    assert calls[0]["url"] == zla._KITE_PLACE_ORDER_URL
    form = calls[0]["form"]
    assert form["transaction_type"] == "BUY"
    assert form["order_type"] == "LIMIT"
    assert form["product"] == "MIS"
    assert form["quantity"] == "65"
    assert form["price"] == "70.0"  # M1.1: fresh far-safe (LTP 100 x 70%), not operator 1.0
    assert form["exchange"] == "NFO"
    assert form["tradingsymbol"] == "NIFTY2660923300CE"

    # Result shape.
    assert r["accepted"] is True
    assert r["status"] in ("ACKNOWLEDGED", "SUBMITTED")
    assert r["brokerOrderId"] == _MOCK_BROKER_ORDER_ID
    live_id = r["live_order_id"]
    assert live_id

    # DB state.
    import db.live_models as lm
    order = await lm.get_live_orders_for_trade(None)  # no trade_id in this path
    # Fetch by live_order_id directly.
    import db.database as dbase
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT * FROM live_orders WHERE id = ?", (live_id,)) as c:
            row = dict(await c.fetchone())
    assert row["broker_order_id"] == _MOCK_BROKER_ORDER_ID
    assert row["status"] in ("ACKNOWLEDGED", "SUBMITTED")
    assert row["filled_qty"] == 0  # no fills
    assert row["pending_qty"] == 65

    # Events.
    events = [e["event_type"] for e in await lm.get_live_order_events(trade_id=None)]
    # Should contain the transition events (filter by live_order_id).
    all_evs = await lm.get_live_order_events()
    ev_types = [e["event_type"] for e in all_evs if e.get("live_order_id") == live_id]
    assert "ORDER_SUBMITTING" in ev_types
    assert "ORDER_SUBMITTED" in ev_types

    # No broker fills written.
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT COUNT(*) FROM broker_fills") as c:
            fills = (await c.fetchone())[0]
    assert fills == 0

    # No secrets in stored raw_request_json.
    assert "testkey" not in row.get("raw_request_json", "")
    assert "testtoken" not in row.get("raw_request_json", "")


# ════════════════════════════════════════════════════════════════════════════
# 7. Ambiguous broker response → UNKNOWN + reconciliation required
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_ambiguous_submit_sets_unknown(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append(True)
        return _MOCK_PLACE_AMBIGUOUS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert len(calls) == 1, "exactly one broker call even on failure"
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_BROKER_AMBIGUOUS
    assert r.get("reconciliationRequired") is True
    assert r.get("sendOrder") is False

    # DB: order must be UNKNOWN with reconciliation_status set.
    live_id = r["live_order_id"]
    import db.database as dbase
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT * FROM live_orders WHERE id = ?", (live_id,)) as c:
            row = dict(await c.fetchone())
    assert row["status"] == "UNKNOWN"
    assert row.get("reconciliation_status") == "RECONCILIATION_REQUIRED"


# ════════════════════════════════════════════════════════════════════════════
# 8. DB write failure after mocked broker success
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_db_write_failure_after_broker_success(db, monkeypatch, tmp_path):
    """When broker accepts but SUBMITTED DB transition fails, CRITICAL path fires."""
    import db.live_models as lm

    _original_update = lm.update_live_order_status
    call_count = {"n": 0}

    async def _patched_update(live_order_id, new_status, **kw):
        call_count["n"] += 1
        if new_status == "SUBMITTED":
            raise RuntimeError("DB_WRITE_FAILURE_SIMULATED")
        return await _original_update(live_order_id, new_status, **kw)

    monkeypatch.setattr(lm, "update_live_order_status", _patched_update)

    # Also redirect emergency file to tmp_path so we don't litter.
    monkeypatch.setattr(zla, "_write_emergency_file_6b",
                        lambda *a, **kw: None)  # suppress file write in test

    broker_calls = []
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(
            **_submit_kwargs(
                http_post=lambda u, h, d: broker_calls.append(True) or _MOCK_PLACE_SUCCESS
            )
        )

    # One broker call only — no second call on DB failure.
    assert len(broker_calls) == 1
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_DB_CRITICAL
    # broker_order_id still returned in result for operator action.
    assert r.get("brokerOrderId") == _MOCK_BROKER_ORDER_ID


# ════════════════════════════════════════════════════════════════════════════
# 9. Mocked cancel — success
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_mocked_cancel_happy_path(db):
    # First submit to create an ACKNOWLEDGED order.
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        sub_result = await zla.submit_manual_test_limit_order(
            **_submit_kwargs(http_post=_mock_post(_MOCK_PLACE_SUCCESS))
        )
    assert sub_result["accepted"] is True
    live_id = sub_result["live_order_id"]

    # Cancel it.
    cancel_calls = []

    def _del(url, headers):
        cancel_calls.append(url)
        return _MOCK_CANCEL_SUCCESS

    r = await zla.cancel_manual_test_order(
        live_order_id=live_id,
        api_key="testkey",
        access_token="testtoken",
        confirmation=VALID_CONFIRM,
        http_delete=_del,
    )

    assert len(cancel_calls) == 1, "exactly one cancel call"
    assert r["accepted"] is True
    assert r["status"] == "CANCELLED"
    assert r["brokerOrderId"] == _MOCK_BROKER_ORDER_ID
    assert r["sendOrder"] is False

    # DB.
    import db.database as dbase
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT * FROM live_orders WHERE id = ?", (live_id,)) as c:
            row = dict(await c.fetchone())
    assert row["status"] == "CANCELLED"
    assert row["cancelled_at"] is not None

    # No fills.
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT COUNT(*) FROM broker_fills") as c:
            assert (await c.fetchone())[0] == 0


# ════════════════════════════════════════════════════════════════════════════
# 10. Ambiguous cancel → UNKNOWN + reconciliation required
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_ambiguous_cancel(db):
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        sub = await zla.submit_manual_test_limit_order(
            **_submit_kwargs(http_post=_mock_post(_MOCK_PLACE_SUCCESS))
        )
    assert sub["accepted"] is True
    live_id = sub["live_order_id"]

    cancel_calls = []
    r = await zla.cancel_manual_test_order(
        live_order_id=live_id,
        api_key="testkey",
        access_token="testtoken",
        confirmation=VALID_CONFIRM,
        http_delete=lambda u, h: cancel_calls.append(True) or _MOCK_CANCEL_AMBIGUOUS,
    )

    assert len(cancel_calls) == 1
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_CANCEL_AMBIGUOUS
    assert r.get("reconciliationRequired") is True

    import db.database as dbase
    async with dbase.get_db_connection() as conn:
        async with conn.execute("SELECT * FROM live_orders WHERE id = ?", (live_id,)) as c:
            row = dict(await c.fetchone())
    assert row["status"] == "UNKNOWN"
    assert row.get("reconciliation_status") == "RECONCILIATION_REQUIRED"


# ════════════════════════════════════════════════════════════════════════════
# 11. Cancel gate: disabled env
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_cancel_gate_env_disabled(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "false")
    r = await zla.cancel_manual_test_order(
        live_order_id="someid",
        api_key="k", access_token="t",
        confirmation=VALID_CONFIRM,
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_CANCEL_DISABLED


# ════════════════════════════════════════════════════════════════════════════
# 12. Cancel gate: bad confirmation
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_cancel_gate_bad_confirmation(monkeypatch):
    monkeypatch.setenv(zla.MANUAL_SUBMIT_TEST_ENABLED_VAR, "true")
    r = await zla.cancel_manual_test_order(
        live_order_id="someid",
        api_key="k", access_token="t",
        confirmation=BAD_CONFIRM,
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_CANCEL_BAD_CONFIRMATION


# ════════════════════════════════════════════════════════════════════════════
# 13. Cancel: wrong source — not a MANUAL_TEST_ONLY order
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_cancel_wrong_source_rejected(db):
    """An order NOT created by MANUAL_TEST_ONLY must be refused for cancel."""
    import db.live_models as lm
    # Insert a SUBMITTED order with source=STRATEGY (different source).
    import json as _json
    oid = await lm.insert_live_order({
        "execution_broker": "ZERODHA",
        "broker_symbol": "NIFTY2660923300CE",
        "order_side": "BUY", "transaction_type": "BUY",
        "order_type": "LIMIT", "product_type": "MIS", "validity": "DAY",
        "requested_qty": 65, "pending_qty": 65, "status": "CREATED",
        "raw_request_json": _json.dumps({"source": "STRATEGY"}),
    })
    await lm.update_live_order_status(oid, "SUBMITTING")
    await lm.update_live_order_status(
        oid, "SUBMITTED", extra={"broker_order_id": "STRATEGY_ORDER_1"}
    )

    r = await zla.cancel_manual_test_order(
        live_order_id=oid,
        api_key="k", access_token="t",
        confirmation=VALID_CONFIRM,
    )
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_CANCEL_WRONG_SOURCE


# ════════════════════════════════════════════════════════════════════════════
# 14. StrategyRunner is not imported or wired
# ════════════════════════════════════════════════════════════════════════════

def test_strategy_runner_not_imported():
    """zerodha_live_adapter must not (transitively) import strategy_runner.

    Phase 1D (P0-5): the transitive check runs in a SUBPROCESS with a clean
    interpreter, so it is immune to sys.modules contamination from other
    tests in the same pytest session (which legitimately import the runner).
    """
    import os
    import subprocess
    import sys

    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (
        "import sys; import app.adapters.zerodha_live_adapter; "
        "mods=[m for m in sys.modules if 'strategy_runner' in m]; "
        "assert mods == [], f'strategy_runner transitively imported: {mods}'; "
        "print('RUNNER_IMPORT_CLEAN')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"subprocess failed:\n{proc.stderr}"
    assert "RUNNER_IMPORT_CLEAN" in proc.stdout

    # Source-level check (fast, precise): no import statement for it.
    import inspect
    src = inspect.getsource(zla)
    import_lines = [ln for ln in src.splitlines()
                    if ln.strip().startswith(("import ", "from "))
                    and "strategy_runner" in ln.lower()]
    assert import_lines == [], f"adapter imports strategy_runner: {import_lines}"


def test_cli_script_no_strategy_runner():
    """The CLI script must not import strategy_runner."""
    import os
    script = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "scripts", "live6b_manual_submit.py",
    )
    with open(script) as f:
        lines = f.readlines()
    import_lines = [ln.rstrip() for ln in lines
                    if ln.strip().startswith(("import ", "from "))
                    and "strategy_runner" in ln.lower()]
    assert import_lines == [], f"CLI imports strategy_runner: {import_lines}"


def test_live6b_no_ui_route_imports():
    """LIVE-6B adapter functions must not reference API routes or FastAPI."""
    import inspect
    src = inspect.getsource(zla)
    for bad in ("fastapi", "APIRouter", "manual_trade_routes",
                "strategy_routes", "mtm_routes"):
        assert bad not in src.lower(), f"adapter references UI route: {bad}"


# ════════════════════════════════════════════════════════════════════════════
# Safety grep: exactly one place_order (http POST) call, one cancel (DELETE)
# ════════════════════════════════════════════════════════════════════════════

def test_live6b_single_post_call_in_submit():
    import inspect
    src = inspect.getsource(zla.submit_manual_test_limit_order)
    # The single real call is: poster(_KITE_PLACE_ORDER_URL, ...)
    assert src.count("poster(") == 1, "submit must call poster() exactly once"


def test_live6b_single_delete_call_in_cancel():
    import inspect
    src = inspect.getsource(zla.cancel_manual_test_order)
    assert src.count("deleter(") == 1, "cancel must call deleter() exactly once"


# ════════════════════════════════════════════════════════════════════════════
# 15. Phase 1E — Kite tag + token-source consistency (P1-1 / P1-2)
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_submit_payload_includes_kite_tag(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append({"form": dict(form_data)})
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert r["accepted"] is True
    form = calls[0]["form"]
    tag = form.get("tag")
    assert tag, "real submit payload must carry a Kite tag"
    # Deterministic: LIVE6B + first 8 hex of live_order_id; result echoes it.
    assert tag == f"LIVE6B{r['live_order_id'][:8]}"
    assert tag == r["tag"]
    # Kite constraints: alphanumeric, max 20 chars; no secrets.
    assert tag.isalnum() and len(tag) <= 20
    assert "testkey" not in tag and "testtoken" not in tag


@pytest.mark.asyncio
async def test_submit_payload_carries_no_secrets(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append({"form": dict(form_data)})
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert r["accepted"] is True
    for k, v in calls[0]["form"].items():
        assert "testtoken" not in str(v), f"secret leaked in form field {k}"
        assert "testkey" not in str(v), f"api_key leaked in form field {k}"


@pytest.mark.asyncio
async def test_tag_and_token_source_persisted_in_raw_request(db):
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(
            **_submit_kwargs(token_source="BROKER_REGISTRY")
        )

    assert r["accepted"] is True
    assert r["tokenSource"] == "BROKER_REGISTRY"
    async with db.get_db_connection() as conn:
        conn.row_factory = None
        cur = await conn.execute(
            "SELECT raw_request_json FROM live_orders WHERE id = ?",
            (r["live_order_id"],),
        )
        row = await cur.fetchone()
    raw = json.loads(row[0])
    assert raw["tag"] == r["tag"]
    assert raw["tokenSource"] == "BROKER_REGISTRY"
    # No secrets in the persisted raw request either.
    blob = json.dumps(raw)
    assert "testtoken" not in blob and "testkey" not in blob


@pytest.mark.asyncio
async def test_token_source_mismatch_api_key_blocks_before_broker_call(db, monkeypatch):
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "acct1", "clientId": "U1", "apiKey": "DIFFERENT_KEY",
                 "accessToken": "x", "tokenStatus": "VALID"},
    )
    calls = []

    def _post(url, headers, form_data):
        calls.append(1)
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH
    assert calls == [], "mismatch must block BEFORE any broker call"


@pytest.mark.asyncio
async def test_token_source_mismatch_user_id_blocks_before_broker_call(db, monkeypatch):
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "acct1", "clientId": "OTHER_USER", "apiKey": "testkey",
                 "accessToken": "x", "tokenStatus": "VALID"},
    )
    calls = []

    def _post(url, headers, form_data):
        calls.append(1)
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH
    assert calls == []


@pytest.mark.asyncio
async def test_no_registry_execution_account_blocks(db, monkeypatch):
    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account", lambda: None
    )
    calls = []

    def _post(url, headers, form_data):
        calls.append(1)
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))

    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_NO_REGISTRY_EXECUTION_ACCOUNT
    assert calls == []


def test_cli_load_creds_registry_default(monkeypatch):
    import importlib.util
    import os as _os
    spec = importlib.util.spec_from_file_location(
        "live6b_cli",
        _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                      "scripts", "live6b_manual_submit.py"),
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    import app.services.broker_registry as breg
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account",
        lambda: {"accountId": "a", "clientId": "U1", "apiKey": "rk",
                 "accessToken": "rt", "tokenStatus": "VALID"},
    )
    api_key, token, src = cli._load_creds(use_env_creds=False)
    assert (api_key, token, src) == ("rk", "rt", "BROKER_REGISTRY")

    # Explicit env override path
    monkeypatch.setenv("ZERODHA_API_KEY", "ek")
    monkeypatch.setenv("ZERODHA_ACCESS_TOKEN", "et")
    api_key, token, src = cli._load_creds(use_env_creds=True)
    assert (api_key, token, src) == ("ek", "et", "ENV_OVERRIDE")

    # Registry missing -> fail closed (SystemExit via _die)
    monkeypatch.setattr(
        breg, "get_strategy_execution_zerodha_account", lambda: None
    )
    with pytest.raises(SystemExit):
        cli._load_creds(use_env_creds=False)


# ════════════════════════════════════════════════════════════════════════════
# 16. Phase 5 — correlation ID + broker latency observability
# ════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_submit_carries_correlation_id_and_latency(db):
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs())

    assert r["accepted"] is True
    corr = r["correlationId"]
    # Same id family as the order — deterministic, no secrets.
    assert corr == f"L6B-{r['live_order_id'][:12]}"
    assert isinstance(r["brokerLatencyMs"], float) and r["brokerLatencyMs"] >= 0.0

    # Persisted on the live_orders row…
    async with db.get_db_connection() as conn:
        cur = await conn.execute(
            "SELECT correlation_id, raw_request_json FROM live_orders WHERE id = ?",
            (r["live_order_id"],))
        row = await cur.fetchone()
    assert row[0] == corr
    assert json.loads(row[1])["correlationId"] == corr

    # …and on the SUBMITTED audit event.
    async with db.get_db_connection() as conn:
        cur = await conn.execute(
            "SELECT message FROM live_order_events WHERE live_order_id = ? "
            "AND event_type = 'ORDER_SUBMITTED'", (r["live_order_id"],))
        ev = await cur.fetchone()
    assert ev is not None and corr in ev[0] and "brokerLatencyMs=" in ev[0]
    # no secrets in the event message
    assert "testtoken" not in ev[0] and "testkey" not in ev[0]


# ════════════════════════════════════════════════════════════════════════════
# M1.1 limit-safety gate (anti-stale / anti-marketable). All mocked — no broker.
# ════════════════════════════════════════════════════════════════════════════
import copy as _copy


@pytest.mark.asyncio
async def test_m11_manual_limit_without_override_rejected(db):
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(
            **_submit_kwargs(use_fresh_far_safe_limit=False, limit_price=50.0))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_MANUAL_OVERRIDE_REQUIRED


@pytest.mark.asyncio
async def test_m11_stale_manual_limit_above_far_safe_rejected(db):
    # 99.9 > fresh far-safe 99.5 → blocked even with override (anti-stale)
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(
            use_fresh_far_safe_limit=False, allow_manual_limit_override=True, limit_price=99.9))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE


@pytest.mark.asyncio
async def test_m11_manual_limit_safe_with_override_accepted(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append({"form": form_data})
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(
            use_fresh_far_safe_limit=False, allow_manual_limit_override=True,
            limit_price=50.0, http_post=_post))
    assert r["accepted"] is True
    assert calls[0]["form"]["price"] == "50.0"


@pytest.mark.asyncio
async def test_m11_use_fresh_default_percent_is_30(db):
    calls = []

    def _post(url, headers, form_data):
        calls.append({"form": form_data})
        return _MOCK_PLACE_SUCCESS

    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(http_post=_post))
    assert r["accepted"] is True
    assert calls[0]["form"]["price"] == "70.0"   # 100 * (1 - 30/100)


@pytest.mark.asyncio
async def test_m11_use_fresh_too_shallow_rejected(db):
    # 0.1% below LTP → computed 99.9 > baseline far-safe 99.5 → rejected
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=_LTP_GO):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(far_safe_percent=0.1))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE


@pytest.mark.asyncio
async def test_m11_manual_not_far_safe_risk_rejected(db):
    bad = _copy.deepcopy(_LTP_GO)
    bad["ltpProof"]["fillRiskAssessment"] = "FILL_LIKELY_NEAR_MARKET"
    with patch("app.adapters.zerodha_live_adapter.run_ltp_preflight", return_value=bad):
        r = await zla.submit_manual_test_limit_order(**_submit_kwargs(
            use_fresh_far_safe_limit=False, allow_manual_limit_override=True, limit_price=50.0))
    assert r["accepted"] is False
    assert r["reason"] == zla.MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE


def test_m11_capability_constant_remains_false():
    assert zla.LIVE_SEND_CAPABILITY_IMPLEMENTED is False
