"""PNL-B — runtime tests for row SL/TARGET evaluation and close_strategy_trade_by_id.

Tests:
- ROW_SL_HIT closes the exact trade_id
- ROW_TARGET_HIT closes the exact trade_id
- Both hit same tick → TARGET wins (TARGET checked first in _evaluate_row_risk_controls)
- Second active SIGNAL trade on different trade_id stays ACTIVE
- LIVE mode refuses close → ROW_RISK_LIVE_UNSUPPORTED, no DB write, no adapter call
- current_trade_id mismatch → ROW_RISK_STRIKE_MISMATCH, no close
- Idempotency: already-inactive trade (is_active=False) → TRADE_NOT_FOUND, not re-closed
- After successful close, controls deleted (delete called via db.models)
- MANUAL origin skipped by evaluator

Uses stub objects (SimpleNamespace) — no real runner startup, no real DB.
delete_row_risk_controls patched at db.models level (local import inside method).
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

# ---------------------------------------------------------------------------
# Path bootstrap
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

IST = ZoneInfo("Asia/Kolkata")


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------

def _trade(
    trade_id: str = None,
    origin_type: str = "SIGNAL",
    floating_pnl: float = 0.0,
    strike_label_val: str = "S3",
    is_active_flag: bool = True,
):
    """Return a stub TradeState-like object."""
    from app.strategy.types import StrikeLabel, TradeOrigin
    label = StrikeLabel(strike_label_val)
    origin = TradeOrigin(origin_type)
    t = SimpleNamespace(
        trade_id=trade_id or f"trade-{uuid.uuid4()}",
        origin_type=origin,
        floating_pnl=floating_pnl,
        strike_label=label,
        realized_pnl=0.0,
        lots=1,
        exit_time=None,
        entry_time=datetime.now(IST),
    )
    t.is_active = is_active_flag
    return t


def _strike_stub(close: float = 200.0, current_trade_id: str = None, has_short: bool = True):
    """Return a stub StrikeState-like object."""
    s = SimpleNamespace(
        close=close,
        current_trade_id=current_trade_id,
        has_short=has_short,
        lSig=-1 if has_short else 0,
        lSigLong=0 if has_short else 2,
        xt=None,
        sl_safe=True,
        banked=0.0,
    )
    return s


class _FakePaperAdapter:
    """Stub PaperExecutionAdapter — records calls, returns configurable results."""

    def __init__(self, accepted: bool = True, error_code: str | None = None):
        self.calls: list[dict] = []
        self._accepted = accepted
        self._error_code = error_code

    async def close_strategy_trade(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(accepted=self._accepted, error_code=self._error_code, message=None)


class _FakeExecutionService:
    """Stub ExecutionService — close_strategy_trade_by_id now routes the exit
    through execution_service.execute_exit() (which in production drives the paper
    adapter). Records the exit call into the adapter's call list so the existing
    `adapter.calls` assertions still verify the exit mechanism fired."""

    def __init__(self, adapter: "_FakePaperAdapter"):
        self._adapter = adapter

    async def execute_exit(self, **kwargs):
        self._adapter.calls.append(kwargs)
        return SimpleNamespace(accepted=self._adapter._accepted,
                               error_code=self._adapter._error_code, message=None)


def _runner_for_close(
    trade: SimpleNamespace,
    strike: SimpleNamespace,
    execution_mode: str = "PAPER",
    adapter_accepted: bool = True,
    adapter_error_code: str | None = None,
):
    """Build a minimal stub runner for close_strategy_trade_by_id."""
    adapter = _FakePaperAdapter(accepted=adapter_accepted, error_code=adapter_error_code)
    live_squareoff_calls: list[tuple] = []

    async def _fake_live_squareoff(trade_id, reason):
        live_squareoff_calls.append((trade_id, reason))
        return {"status": "success", "data": {"trade_id": trade_id,
                "status": "EXIT_SUBMITTED", "exit_reason": reason}}

    runner = SimpleNamespace(
        config=SimpleNamespace(execution_mode=execution_mode),
        state=SimpleNamespace(active_trades=[trade]),
        strikes={trade.strike_label: strike},
        paper_execution_adapter=adapter,
        execution_service=_FakeExecutionService(adapter),
        _index_config=SimpleNamespace(lot_size=25),
        # LIVE-13 — single source of truth: routing reads the orchestrator's effective
        # mode via this method (not config.execution_mode). PAPER fakes → False.
        _effective_is_live=lambda: execution_mode == "LIVE",
        _live_squareoff_row=_fake_live_squareoff,
    )
    runner._live_squareoff_calls = live_squareoff_calls
    return runner, adapter


# ---------------------------------------------------------------------------
# 1. close_strategy_trade_by_id — unit tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_close_by_id_sl_hit_success(monkeypatch):
    """ROW_SL_HIT: adapter called, returns success."""
    import app.strategy.strategy_runner as sr
    import db.models as dbm
    monkeypatch.setattr(dbm, "delete_row_risk_controls", lambda tid: asyncio.sleep(0))

    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-600.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid, has_short=True)
    runner, adapter = _runner_for_close(trade, strike)

    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "success"
    assert result["data"]["exit_reason"] == "ROW_SL_HIT"
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_close_by_id_target_hit_success(monkeypatch):
    """ROW_TARGET_HIT: adapter called, returns success."""
    import app.strategy.strategy_runner as sr
    import db.models as dbm
    monkeypatch.setattr(dbm, "delete_row_risk_controls", lambda tid: asyncio.sleep(0))

    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=1500.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid, has_short=True)
    runner, adapter = _runner_for_close(trade, strike)

    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_TARGET_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "success"
    assert result["data"]["exit_reason"] == "ROW_TARGET_HIT"


@pytest.mark.asyncio
async def test_close_by_id_live_mode_routes_to_broker_squareoff():
    """LIVE-13: LIVE mode now routes the per-row close to the real broker square-off
    (_live_squareoff_row), NOT the PAPER adapter. (Was previously a hard reject.)"""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid)
    strike = _strike_stub(current_trade_id=tid)
    runner, adapter = _runner_for_close(trade, strike, execution_mode="LIVE")

    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "success"
    # Routed to the broker square-off path with the row reason; PAPER adapter untouched.
    assert runner._live_squareoff_calls == [(tid, "ROW_SL_HIT")]
    assert len(adapter.calls) == 0


@pytest.mark.asyncio
async def test_close_by_id_strike_mismatch_no_close():
    """current_trade_id mismatch → ROW_RISK_STRIKE_MISMATCH, no mutation."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    different_tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid)
    # Strike owns a different trade_id
    strike = _strike_stub(current_trade_id=different_tid)
    runner, adapter = _runner_for_close(trade, strike)

    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "error"
    assert result["code"] == "ROW_RISK_STRIKE_MISMATCH"
    assert len(adapter.calls) == 0


@pytest.mark.asyncio
async def test_close_by_id_trade_not_found():
    """Trade not in active_trades → TRADE_NOT_FOUND."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    runner = SimpleNamespace(
        config=SimpleNamespace(execution_mode="PAPER"),
        state=SimpleNamespace(active_trades=[]),
        strikes={},
        paper_execution_adapter=_FakePaperAdapter(),
        _index_config=SimpleNamespace(lot_size=25),
        _effective_is_live=lambda: False,
    )
    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "error"
    assert result["code"] == "TRADE_NOT_FOUND"


@pytest.mark.asyncio
async def test_close_by_id_not_signal_trade():
    """Non-SIGNAL origin → NOT_SIGNAL_TRADE, adapter not called."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, origin_type="MANUAL")
    strike = _strike_stub(current_trade_id=tid)
    runner, adapter = _runner_for_close(trade, strike)
    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "error"
    assert result["code"] == "NOT_SIGNAL_TRADE"
    assert len(adapter.calls) == 0


@pytest.mark.asyncio
async def test_close_by_id_zero_exit_price():
    """exit_price=0 → MARKET_PRICE_UNAVAILABLE, no adapter call."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid)
    strike = _strike_stub(current_trade_id=tid)
    runner, adapter = _runner_for_close(trade, strike)
    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 0.0, datetime.now(IST)
    )
    assert result["status"] == "error"
    assert result["code"] == "MARKET_PRICE_UNAVAILABLE"
    assert len(adapter.calls) == 0


@pytest.mark.asyncio
async def test_close_by_id_controls_deleted_on_success(monkeypatch):
    """After successful close, delete_row_risk_controls is called for that trade_id."""
    import app.strategy.strategy_runner as sr
    import db.models as dbm

    deleted: list[str] = []

    async def _capture_delete(tid: str) -> None:
        deleted.append(tid)

    # Patch at db.models level — that's what the local import inside close_strategy_trade_by_id resolves to
    monkeypatch.setattr(dbm, "delete_row_risk_controls", _capture_delete)

    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid)
    strike = _strike_stub(current_trade_id=tid)
    runner, adapter = _runner_for_close(trade, strike)

    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_TARGET_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "success"
    assert tid in deleted


@pytest.mark.asyncio
async def test_close_by_id_idempotency_already_inactive():
    """Trade with is_active=False → TRADE_NOT_FOUND (not re-closed)."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    # Simulate already-closed: is_active=False
    trade = _trade(trade_id=tid, is_active_flag=False)
    strike = _strike_stub(current_trade_id=tid)
    runner = SimpleNamespace(
        config=SimpleNamespace(execution_mode="PAPER"),
        state=SimpleNamespace(active_trades=[trade]),
        strikes={trade.strike_label: strike},
        paper_execution_adapter=_FakePaperAdapter(),
        _index_config=SimpleNamespace(lot_size=25),
        _effective_is_live=lambda: False,
    )
    result = await sr.StrategyRunner.close_strategy_trade_by_id(
        runner, tid, "ROW_SL_HIT", 200.0, datetime.now(IST)
    )
    assert result["status"] == "error"
    assert result["code"] == "TRADE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 2. _evaluate_row_risk_controls — evaluator unit tests
# ---------------------------------------------------------------------------

def _runner_for_eval(
    active_trades: list,
    strikes: dict,
    cache: dict,
    execution_mode: str = "PAPER",
    close_results: dict | None = None,
):
    """Minimal stub runner for _evaluate_row_risk_controls.

    close_strategy_trade_by_id is bound as a real coroutine function attribute.
    """
    close_results = close_results or {}
    close_calls: list[tuple] = []

    async def _fake_close(trade_id, reason, exit_price, ts):
        close_calls.append((trade_id, reason, exit_price))
        return close_results.get(trade_id, {"status": "success"})

    runner = SimpleNamespace(
        config=SimpleNamespace(execution_mode=execution_mode),
        state=SimpleNamespace(active_trades=list(active_trades)),
        strikes=dict(strikes),
        _row_risk_cache=dict(cache),
        _row_risk_eval_tick=2,  # skip cache refresh (2 % 30 != 0 and != 1)
        close_strategy_trade_by_id=_fake_close,
    )
    runner._close_calls = close_calls
    return runner


@pytest.mark.asyncio
async def test_evaluator_sl_hit_triggers_close():
    """pnl <= sl → close called with ROW_SL_HIT."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-600.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    strikes = {trade.strike_label: strike}
    cache = {tid: {"sl": -500.0, "target": None}}

    runner = _runner_for_eval([trade], strikes, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    assert len(calls) == 1
    assert calls[0][0] == tid
    assert calls[0][1] == "ROW_SL_HIT"


@pytest.mark.asyncio
async def test_evaluator_target_hit_triggers_close():
    """pnl >= target → close called with ROW_TARGET_HIT."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=1500.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    strikes = {trade.strike_label: strike}
    cache = {tid: {"sl": -500.0, "target": 1000.0}}

    runner = _runner_for_eval([trade], strikes, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    assert len(calls) == 1
    assert calls[0][1] == "ROW_TARGET_HIT"


@pytest.mark.asyncio
async def test_evaluator_target_wins_over_sl_same_tick():
    """Both conditions true → TARGET checked first → ROW_TARGET_HIT wins.

    pnl=0: target=0.0 → 0>=0 TRUE; sl=500.0 → 0<=500 TRUE.
    Target branch is evaluated first (LOCKED DECISION 2).
    """
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=0.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    # Cache values are not API-validated: target=0.0 is valid in cache
    cache = {tid: {"sl": 500.0, "target": 0.0}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    assert len(calls) == 1
    assert calls[0][1] == "ROW_TARGET_HIT", f"Expected TARGET_HIT but got {calls[0][1]}"


@pytest.mark.asyncio
async def test_evaluator_second_trade_not_closed():
    """Second SIGNAL trade without matching controls stays active."""
    import app.strategy.strategy_runner as sr
    from app.strategy.types import StrikeLabel
    tid1 = f"trade-{uuid.uuid4()}"
    tid2 = f"trade-{uuid.uuid4()}"
    trade1 = _trade(trade_id=tid1, floating_pnl=-600.0, strike_label_val="S3")
    trade2 = _trade(trade_id=tid2, floating_pnl=100.0, strike_label_val="S4")
    strike3 = _strike_stub(close=200.0, current_trade_id=tid1)
    strike4 = _strike_stub(close=300.0, current_trade_id=tid2)
    # Only tid1 has controls
    cache = {tid1: {"sl": -500.0, "target": None}}
    strikes = {trade1.strike_label: strike3, trade2.strike_label: strike4}

    runner = _runner_for_eval([trade1, trade2], strikes, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    # Only trade1 closed, trade2 untouched
    assert len(calls) == 1
    assert calls[0][0] == tid1


@pytest.mark.asyncio
async def test_evaluator_live_mode_fires():
    """LIVE-13: per-row SL/TGT now FIRES in LIVE too (the close routes to the broker
    square-off). The old 'skip entirely in LIVE' behavior was removed."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-9999.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    cache = {tid: {"sl": -100.0, "target": None}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache, execution_mode="LIVE")
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    assert len(runner._close_calls) == 1
    assert runner._close_calls[0][1] == "ROW_SL_HIT"


@pytest.mark.asyncio
async def test_evaluator_no_controls_for_trade_no_close():
    """Trade in active_trades but no cache entry → not closed."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-9999.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache={})
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    assert len(runner._close_calls) == 0


@pytest.mark.asyncio
async def test_evaluator_cache_popped_after_successful_close():
    """After TARGET hit closes, trade_id removed from cache (no re-fire)."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=2000.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    cache = {tid: {"sl": None, "target": 1000.0}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache,
                               close_results={tid: {"status": "success"}})
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    # cache entry removed after success
    assert tid not in runner._row_risk_cache


@pytest.mark.asyncio
async def test_evaluator_manual_trade_skipped():
    """MANUAL origin_type in active_trades → not evaluated by row risk."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-9999.0, origin_type="MANUAL")
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    cache = {tid: {"sl": -100.0, "target": None}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    assert len(runner._close_calls) == 0


@pytest.mark.asyncio
async def test_evaluator_empty_cache_early_exit():
    """Empty cache → evaluator returns early (no iterations)."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-9999.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache={})
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))
    assert len(runner._close_calls) == 0


@pytest.mark.asyncio
async def test_evaluator_pnl_exactly_at_sl_boundary():
    """pnl == sl → SL fires (boundary <=)."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=-500.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    cache = {tid: {"sl": -500.0, "target": None}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    assert len(calls) == 1
    assert calls[0][1] == "ROW_SL_HIT"


@pytest.mark.asyncio
async def test_evaluator_pnl_exactly_at_target_boundary():
    """pnl == target → TARGET fires (boundary >=)."""
    import app.strategy.strategy_runner as sr
    tid = f"trade-{uuid.uuid4()}"
    trade = _trade(trade_id=tid, floating_pnl=1000.0)
    strike = _strike_stub(close=200.0, current_trade_id=tid)
    cache = {tid: {"sl": None, "target": 1000.0}}

    runner = _runner_for_eval([trade], {trade.strike_label: strike}, cache)
    await sr.StrategyRunner._evaluate_row_risk_controls(runner, datetime.now(IST))

    calls = runner._close_calls
    assert len(calls) == 1
    assert calls[0][1] == "ROW_TARGET_HIT"
