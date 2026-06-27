"""LIVE lifecycle hardening — Phases 9/10/11 new safety modules + cross-cutting
safety asserts. All offline; NO real broker calls; no mutation.

Covers:
  * Phase 11 rate-limit guard (token bucket + zerodha_readonly._fetch wiring)
  * Phase 10 global kill switch (default-safe; submit/cancel/modify blocked)
  * Phase 9 pre-send duplicate / idempotency guard
  * Cross-cutting: no LTP-as-fill, no StrategyRunner LIVE wiring, no API LIVE
    submit route, manual CLI still gated, capability constant False.
"""
from __future__ import annotations

import pathlib

import pytest
import pytest_asyncio

from app.adapters import broker_rate_limit as rl
from app.adapters import live_kill_switch as ks
from app.adapters import live_duplicate_guard as dg

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


# ════════════════════════════════════════════════════════════════════════════
# Phase 11 — rate-limit guard
# ════════════════════════════════════════════════════════════════════════════

class _FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def test_token_bucket_allows_up_to_capacity_then_blocks():
    clock = _FakeClock()
    b = rl.TokenBucketRateLimiter(3, 3.0, clock=clock, name="T")
    assert b.allow() and b.allow() and b.allow()   # 3 granted
    assert b.allow() is False                       # 4th blocked (no time passed)
    assert b.allow() is False                       # still blocked — no busy loop, immediate


def test_token_bucket_refills_over_time():
    clock = _FakeClock()
    b = rl.TokenBucketRateLimiter(2, 2.0, clock=clock, name="T")
    assert b.allow() and b.allow()
    assert b.allow() is False
    clock.advance(0.5)        # 0.5s * 2/s = 1 token
    assert b.allow() is True
    assert b.allow() is False


def test_rate_limiter_invalid_config_rejected():
    with pytest.raises(ValueError):
        rl.TokenBucketRateLimiter(0, 1.0)
    with pytest.raises(ValueError):
        rl.TokenBucketRateLimiter(1, 0.0)


def test_readonly_fetch_fails_closed_when_rate_limited():
    """When the bucket is empty, _fetch returns RATE_LIMITED and never calls the
    broker getter (no busy loop, no duplicate broker call)."""
    from app.adapters import zerodha_readonly as ro
    clock = _FakeClock()
    rl.reset_all_limiters()
    rl.configure_rate_limit("ZERODHA", capacity=1, refill_rate=1.0, clock=clock)

    calls: list[str] = []

    def _get(url, headers):
        calls.append(url)
        return 200, {"status": "success", "data": []}

    r1 = ro.fetch_kite_orderbook(api_key="k", access_token="t", http_get=_get)
    assert r1["ok"] is True
    r2 = ro.fetch_kite_orderbook(api_key="k", access_token="t", http_get=_get)
    assert r2["ok"] is False and r2["error"] == "RATE_LIMITED"
    assert len(calls) == 1, "rate-limited fetch must NOT call the broker getter"
    rl.reset_all_limiters()


# ════════════════════════════════════════════════════════════════════════════
# Phase 10 — global kill switch
# ════════════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _ks_reset(monkeypatch):
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    yield
    ks.reset_for_tests()


def test_kill_switch_default_safe_blocks_mutation():
    allowed, reason = ks.is_broker_mutation_allowed()
    assert allowed is False
    assert reason == ks.BLOCK_NOT_DISENGAGED


def test_kill_switch_env_engaged_blocks(monkeypatch):
    monkeypatch.setenv(ks.KILL_SWITCH_ENV_VAR, "true")
    allowed, reason = ks.is_broker_mutation_allowed()
    assert allowed is False and reason == ks.BLOCK_ENV_ENGAGED


def test_kill_switch_disengaged_still_blocked_by_capability(monkeypatch):
    """Even disengaged, runtime capability UNAVAILABLE keeps mutations blocked
    (LIVE-12 — capability is now runtime, not a compile-time constant)."""
    monkeypatch.setattr(
        "app.adapters.zerodha_live_adapter.is_live_execution_available", lambda: False)
    ks.disengage_kill_switch(operator="yuvi", reason="test")
    allowed, reason = ks.is_broker_mutation_allowed()
    assert allowed is False and reason == ks.BLOCK_CAPABILITY_OFF


def test_kill_switch_disengage_requires_operator():
    with pytest.raises(ValueError):
        ks.disengage_kill_switch(operator="", reason="x")


@pytest.mark.parametrize("action", ["SUBMIT", "CANCEL", "MODIFY"])
def test_assert_blocks_submit_cancel_modify(action):
    with pytest.raises(ks.KillSwitchBlocked):
        ks.assert_broker_mutation_allowed(action)


def test_readonly_status_path_not_gated_by_kill_switch():
    """Read-only fetch works regardless of kill-switch state (engaged)."""
    from app.adapters import zerodha_readonly as ro
    rl.reset_all_limiters()
    ks.engage_kill_switch("test")
    calls = []
    r = ro.fetch_kite_tradebook(api_key="k", access_token="t",
                                http_get=lambda u, h: calls.append(u) or (200, {"status": "success", "data": []}))
    assert r["ok"] is True and len(calls) == 1
    rl.reset_all_limiters()


# ════════════════════════════════════════════════════════════════════════════
# Phase 9 — pre-send duplicate / idempotency guard
# ════════════════════════════════════════════════════════════════════════════

@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "dup.db")
    await dbase.init_db()
    return dbase


async def _seed_order(*, oid, status, broker="ZERODHA", symbol="NIFTY2660923300CE",
                      side="BUY", corr=None, acct="acct1"):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": oid, "status": "CREATED", "execution_broker": broker,
        "execution_account_id": acct, "broker_symbol": symbol,
        "order_side": side, "transaction_type": side, "correlation_id": corr,
        "requested_qty": 65,
    })
    if status != "CREATED":
        # walk to the target via a permissive update (storage-only)
        await lm.update_live_order_status(oid, status, enforce_transition=False)


@pytest.mark.asyncio
async def test_duplicate_guard_allows_when_empty(db_ready):
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="NIFTY2660923300CE", side="BUY",
        correlation_id="c1", execution_account_id="acct1")
    assert r["allowed"] is True and r["reason"] == dg.ALLOWED


@pytest.mark.asyncio
async def test_duplicate_correlation_id_blocks(db_ready):
    await _seed_order(oid="O1", status="ACKNOWLEDGED", corr="corr-xyz")
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="OTHER", side="SELL",
        correlation_id="corr-xyz", execution_account_id="acct1")
    assert r["allowed"] is False and r["reason"] == dg.DUPLICATE_CORRELATION_ID
    assert r["conflictingOrderId"] == "O1"


@pytest.mark.asyncio
async def test_duplicate_active_instrument_blocks(db_ready):
    await _seed_order(oid="O2", status="ACKNOWLEDGED", symbol="NIFTY2660923300CE", side="BUY")
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="NIFTY2660923300CE", side="BUY",
        correlation_id="newcorr", execution_account_id="acct1")
    assert r["allowed"] is False and r["reason"] == dg.DUPLICATE_ACTIVE_INSTRUMENT


@pytest.mark.asyncio
async def test_terminal_instrument_order_does_not_block(db_ready):
    await _seed_order(oid="O3", status="FILLED", symbol="NIFTY2660923300CE", side="BUY")
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="NIFTY2660923300CE", side="BUY",
        correlation_id="c-new", execution_account_id="acct1")
    assert r["allowed"] is True


@pytest.mark.asyncio
async def test_unknown_order_blocks_new_submit(db_ready):
    await _seed_order(oid="O4", status="UNKNOWN", symbol="X", side="BUY", acct="acct1")
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="Y", side="SELL",
        correlation_id="c-z", execution_account_id="acct1")
    assert r["allowed"] is False and r["reason"] == dg.BLOCKED_UNKNOWN


@pytest.mark.asyncio
async def test_reconciliation_required_blocks_new_submit(db_ready):
    await _seed_order(oid="O5", status="RECONCILIATION_REQUIRED", symbol="X", side="BUY")
    r = await dg.check_no_duplicate_live_order(
        execution_broker="ZERODHA", broker_symbol="Y", side="SELL",
        correlation_id="c-q", execution_account_id="acct1")
    assert r["allowed"] is False and r["reason"] == dg.BLOCKED_RECONCILIATION


@pytest.mark.asyncio
async def test_assert_no_duplicate_raises(db_ready):
    await _seed_order(oid="O6", status="ACKNOWLEDGED", corr="dup")
    with pytest.raises(dg.DuplicateLiveOrder):
        await dg.assert_no_duplicate_live_order(
            execution_broker="ZERODHA", broker_symbol="OTHER", side="SELL",
            correlation_id="dup", execution_account_id="acct1")


# ════════════════════════════════════════════════════════════════════════════
# Cross-cutting safety asserts (Phase 12 #16-20)
# ════════════════════════════════════════════════════════════════════════════

def test_no_ltp_as_fill_in_sync_or_readonly():
    """Fill/read modules must not derive fills from a quote/LTP."""
    for rel in ("app/services/live_order_sync.py", "app/adapters/zerodha_readonly.py"):
        src = (_BACKEND / rel).read_text()
        # fetch_quotes / fetch_option_ltp are the LTP sources — must not appear.
        assert "fetch_quotes" not in src, f"{rel} must not use fetch_quotes for fills"
        assert "fetch_option_ltp" not in src, f"{rel} must not use LTP for fills"


def test_new_modules_not_imported_by_strategy_runner():
    src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    for mod in ("live_kill_switch", "live_duplicate_guard", "broker_rate_limit",
                "live_order_sync", "zerodha_readonly"):
        assert mod not in src, f"strategy_runner must not import {mod} (no LIVE wiring)"


def test_no_api_route_can_submit_live_order():
    routes_dir = _BACKEND / "app" / "routes"
    for p in routes_dir.glob("*.py"):
        src = p.read_text()
        assert "submit_manual_test_limit_order" not in src, f"{p.name} must not call live submit"
        assert "_KITE_PLACE_ORDER_URL" not in src, f"{p.name} must not reference place-order URL"


def test_capability_constant_remains_false():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.live_send_allowed() is False


def test_manual_cli_still_requires_env_and_confirmation():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.REQUIRED_CONFIRMATION_TEXT == "I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER"
    assert zla.MANUAL_SUBMIT_TEST_ENABLED_VAR == "ZERODHA_MANUAL_SUBMIT_TEST_ENABLED"
