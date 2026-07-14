"""
Phase 0.5 WS-pipeline observability counters (PLAN-ws-tick-delivery-p0).

Locks three read-only telemetry guarantees on the runner's WS message callback:
  1. `_ws_frames_received` counts EVERY raw frame BEFORE any filtering — so
     framesReceived=0 while connected can only mean the socket delivered nothing.
  2. `_ws_frames_filtered` counts frames dropped by the symbol/ltp guard.
  3. A `call_soon_threadsafe` failure is never silent: `_ws_enqueue_error_count`
     increments and ONE rate-limited WS_ENQUEUE_DROPPED warning is logged
     (the 2026-07-10 zero-tick incident left no evidence because this path
     was a bare `except Exception: pass`).

No execution logic, gates, or tick-processing behavior is exercised or changed.
"""

import asyncio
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
        self.ws_handle = object()

    def set_callbacks(self, on_message, on_error):
        self.on_message = on_message
        self.on_error = on_error

    def subscribe(self, symbols):
        return SubscriptionResult(accepted=list(symbols))

    def unsubscribe(self, symbols):
        return SubscriptionResult()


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
    return runner, fake


def test_counters_init_to_zero():
    runner = StrategyRunner(StrategyConfig(index=IndexType.NIFTY))
    assert runner._ws_frames_received == 0
    assert runner._ws_frames_filtered == 0
    assert runner._ws_enqueue_error_count == 0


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


@pytest.mark.asyncio
async def test_health_route_exposes_counters_without_runner(monkeypatch):
    # No runner registered → route must still return the counter keys as 0.
    monkeypatch.setattr("app.strategy.strategy_runner.get_runner",
                        lambda idx: None)
    from app.routes.market_data_health_routes import market_data_health

    resp = await market_data_health("NIFTY")
    ws = resp["data"]["ws"]
    assert ws["framesReceived"] == 0
    assert ws["framesFiltered"] == 0
    assert ws["enqueueErrorCount"] == 0
