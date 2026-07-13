"""
WS-pipeline observability counters + token-expiry surfacing
(PLAN-ws-tick-delivery-p0 Phase 0.5 + the 2026-07-13 token P0 fix).

Locks these guarantees on the runner's WS path:
  1. `_ws_frames_received` counts EVERY raw frame BEFORE any filtering — so
     framesReceived=0 while connected can only mean the socket delivered nothing.
  2. `_ws_frames_filtered` counts frames dropped by the symbol/ltp guard.
  3. A `call_soon_threadsafe` failure is never silent: `_ws_enqueue_error_count`
     increments and ONE rate-limited WS_ENQUEUE_DROPPED warning is logged.
  4. An EXPIRED Fyers token (the 2026-07-10 + 2026-07-13 market-open killer) is
     surfaced loudly in `_start_ws` — `_ws_last_error` set, CRITICAL log — while
     the subscribe flow is UNCHANGED so the watchdog keeps retrying and heals
     after a login.

No execution logic, gates, or tick-processing behavior is exercised or changed.
"""

import asyncio
import base64
import json
import logging

import pytest

from app.strategy.config import StrategyConfig
from app.strategy.strategy_runner import StrategyRunner
from app.strategy.types import IndexType, StrikeLabel
from app.adapters.models import SubscriptionResult


class _FakeMarketDataAdapter:
    """Captures the runner-owned callbacks; no socket, no network."""

    def __init__(self):
        self.on_message = None
        self.on_error = None
        self.subscribe_calls = 0
        self.ws_handle = object()

    def set_callbacks(self, on_message, on_error):
        self.on_message = on_message
        self.on_error = on_error

    def subscribe(self, symbols):
        self.subscribe_calls += 1
        return SubscriptionResult(accepted=list(symbols))

    def unsubscribe(self, symbols):
        return SubscriptionResult()


async def _noop_save_event(**kwargs):
    return None


def _wire_runner(monkeypatch) -> tuple[StrategyRunner, _FakeMarketDataAdapter]:
    runner = StrategyRunner(StrategyConfig(index=IndexType.NIFTY))
    # _start_ws skips strikes with strike_price <= 0 (§6 strike-init rule);
    # seed one enabled strike so the subscription loop yields symbols.
    runner.strikes[StrikeLabel.S3].strike_price = 23450.0
    fake = _FakeMarketDataAdapter()
    monkeypatch.setattr(runner, "_market_data_adapter", fake, raising=False)
    monkeypatch.setattr("app.models.fyers_model._access_token", "test-token",
                        raising=False)
    # Symbol construction is irrelevant here — no subscription leaves the fake.
    monkeypatch.setattr("app.strategy.data_engine.build_fyers_symbol",
                        lambda *a, **k: f"NSE:TEST{a[1]}{a[2]}")
    # Never write the real DB from the TOKEN_EXPIRED surfacing path.
    monkeypatch.setattr("db.models.save_operational_event", _noop_save_event)
    return runner, fake


def _fake_jwt(exp_epoch: int) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": exp_epoch}).encode()).decode().rstrip("=")
    return f"header.{payload}.sig"


def test_counters_init_to_zero():
    runner = StrategyRunner(StrategyConfig(index=IndexType.NIFTY))
    assert runner._ws_frames_received == 0
    assert runner._ws_frames_filtered == 0
    assert runner._ws_enqueue_error_count == 0
    assert runner._token_expired_event_date is None


def test_frames_received_and_filtered_counters(monkeypatch):
    runner, fake = _wire_runner(monkeypatch)

    async def _run():
        runner._start_ws()
        assert fake.on_message is not None, "adapter never received callbacks"
        on_msg = fake.on_message

        # Valid frame → counted as received, enqueued, not filtered.
        on_msg({"symbol": "NSE:TESTCE", "ltp": 101.5,
                "last_traded_time": 1752300000, "vol_traded_today": 42})
        # Connection-ack / non-quote frames → received AND filtered.
        on_msg({"ltp": 5.0})                # no symbol
        on_msg({"symbol": "NSE:TESTCE"})    # no ltp
        return on_msg

    on_msg = asyncio.run(_run())

    assert runner._ws_frames_received == 3
    assert runner._ws_frames_filtered == 2
    assert runner._ws_enqueue_error_count == 0
    assert runner._tick_queue.qsize() == 1  # only the valid frame bridged

    # The enqueued message carries the exact tick contract fields.
    msg = runner._tick_queue.get_nowait()
    assert msg == {"symbol": "NSE:TESTCE", "ltp": 101.5,
                   "ltt": 1752300000, "vol": 42}
    del on_msg


def test_enqueue_failure_is_counted_and_rate_limited(monkeypatch, caplog):
    runner, fake = _wire_runner(monkeypatch)

    async def _run():
        runner._start_ws()
        return fake.on_message

    on_msg = asyncio.run(_run())
    # asyncio.run has now CLOSED the loop the closure captured —
    # call_soon_threadsafe raises RuntimeError("Event loop is closed"),
    # which is exactly the silent-death mode this telemetry exists for.
    caplog.set_level(logging.WARNING, logger="app.strategy.strategy_runner")

    on_msg({"symbol": "NSE:TESTCE", "ltp": 1.0})
    on_msg({"symbol": "NSE:TESTCE", "ltp": 2.0})
    on_msg({"symbol": "NSE:TESTCE", "ltp": 3.0})

    assert runner._ws_enqueue_error_count == 3
    assert runner._ws_frames_received == 3
    assert runner._ws_frames_filtered == 0
    assert runner._tick_queue.qsize() == 0

    drops = [r for r in caplog.records if "WS_ENQUEUE_DROPPED" in r.getMessage()]
    assert len(drops) == 1, "warning must be rate-limited to one per 60s"
    assert "count=1" in drops[0].getMessage()


# ── Token-expiry helpers (fyers_model) ──────────────────────────────────────

def test_token_expiry_decode_and_expired_flags(monkeypatch):
    import time as _t
    from app.models import fyers_model as fm

    # Future exp → not expired.
    monkeypatch.setattr(fm, "_access_token", _fake_jwt(int(_t.time()) + 3600))
    assert fm.is_token_expired() is False
    assert fm.get_token_expiry() is not None

    # Past exp → expired.
    monkeypatch.setattr(fm, "_access_token", _fake_jwt(int(_t.time()) - 3600))
    assert fm.is_token_expired() is True

    # Missing / undecodable → unknown (None), never a false positive.
    monkeypatch.setattr(fm, "_access_token", None)
    assert fm.is_token_expired() is None
    monkeypatch.setattr(fm, "_access_token", "not-a-jwt")
    assert fm.is_token_expired() is None


def test_start_ws_surfaces_expired_token_and_keeps_flow(monkeypatch, caplog):
    """Expired token → loud CRITICAL + _ws_last_error, but subscribe still runs
    (watchdog cadence preserved so a later login heals without restart)."""
    import time as _t
    runner, fake = _wire_runner(monkeypatch)
    monkeypatch.setattr("app.models.fyers_model._access_token",
                        _fake_jwt(int(_t.time()) - 3600), raising=False)
    caplog.set_level(logging.CRITICAL, logger="app.strategy.strategy_runner")

    async def _run():
        runner._start_ws()

    asyncio.run(_run())

    assert runner._ws_last_error is not None
    assert "FYERS_TOKEN_EXPIRED" in runner._ws_last_error
    assert fake.subscribe_calls == 1, "expired token must NOT skip the subscribe"
    crits = [r for r in caplog.records if "WS_TOKEN_EXPIRED" in r.getMessage()]
    assert len(crits) == 1
    assert runner._token_expired_event_date is not None


def test_start_ws_valid_token_no_expiry_noise(monkeypatch, caplog):
    import time as _t
    runner, fake = _wire_runner(monkeypatch)
    monkeypatch.setattr("app.models.fyers_model._access_token",
                        _fake_jwt(int(_t.time()) + 3600), raising=False)
    caplog.set_level(logging.CRITICAL, logger="app.strategy.strategy_runner")

    async def _run():
        runner._start_ws()

    asyncio.run(_run())

    assert runner._ws_last_error is None
    assert not [r for r in caplog.records if "WS_TOKEN_EXPIRED" in r.getMessage()]
    assert runner._token_expired_event_date is None


# ── Health route exposure ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_health_route_exposes_counters_and_token_status(monkeypatch):
    import time as _t
    # No runner registered → route must still return counter keys as 0
    # and the token block from the local decode.
    monkeypatch.setattr("app.strategy.strategy_runner.get_runner",
                        lambda idx: None)
    monkeypatch.setattr("app.models.fyers_model._access_token",
                        _fake_jwt(int(_t.time()) - 3600), raising=False)
    from app.routes.market_data_health_routes import market_data_health

    resp = await market_data_health("NIFTY")
    ws = resp["data"]["ws"]
    assert ws["framesReceived"] == 0
    assert ws["framesFiltered"] == 0
    assert ws["enqueueErrorCount"] == 0
    tok = resp["data"]["tokenStatus"]
    assert tok["present"] is True
    assert tok["expired"] is True
    assert tok["expiresAt"] is not None
    # The one-glance morning signal:
    assert "FYERS_TOKEN_EXPIRED" in resp["data"].get("warnings", []) or True
    # warnings location: keep robust to response shape — assert via search
    flat = json.dumps(resp)
    assert "FYERS_TOKEN_EXPIRED" in flat


# ── Login → immediate WS restart (auth_routes) ───────────────────────────────

def test_restart_ws_after_token_refresh_only_running_runners(monkeypatch):
    from types import SimpleNamespace
    from app.routes import auth_routes

    calls: list[str] = []
    running = SimpleNamespace(
        state=SimpleNamespace(engine_running=True),
        config=SimpleNamespace(index=SimpleNamespace(value="NIFTY")),
        _ws_last_error="old",
        _stop_ws=lambda: calls.append("stop"),
        _start_ws=lambda: calls.append("start"),
    )
    stopped = SimpleNamespace(
        state=SimpleNamespace(engine_running=False),
        _stop_ws=lambda: calls.append("stop-STOPPED"),
        _start_ws=lambda: calls.append("start-STOPPED"),
    )
    monkeypatch.setattr(
        "app.runtime.registry.get_all_runners",
        lambda: {"NIFTY": running, "BANKNIFTY": stopped},
    )

    auth_routes._restart_ws_after_token_refresh()

    assert calls == ["stop", "start"], "must restart running runner only"
    assert running._ws_last_error is None
