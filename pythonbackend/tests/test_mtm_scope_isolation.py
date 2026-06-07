"""MTM-FIX-1 — scope isolation for SINGLE_LEG vs STRADDLE square-off.

Verifies StrategyRunner._mtm_squareoff_scope():
  - SINGLE_LEG rows close per-ID via close_manual_trade_by_id (leg LTP)
  - STRADDLE/legacy rows still close via the label+direction adapter path
  - strategy and manual square-offs do not bleed into each other

DB and adapter are stubbed. asyncio.run is used directly (no pytest-asyncio).
"""

import asyncio
from types import SimpleNamespace

import db.manual_models as manual_models
from app.strategy.types import StrikeLabel
from app.strategy.strategy_runner import StrategyRunner


def _strike(close=100.0, ce_close=60.0, pe_close=40.0):
    return SimpleNamespace(close=close, ce_close=ce_close, pe_close=pe_close)


class _FakeAdapter:
    def __init__(self):
        self.calls = []

    async def close_matching_manual_trades(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(raw={"closed_trades": [{"manual_trade_id": "x"}]})


def _runner_stub(active_rows, adapter, strike_close=100.0, ce_close=60.0, pe_close=40.0):
    """Minimal self for _mtm_squareoff_scope's manual branch."""
    return SimpleNamespace(
        index_name="NIFTY",
        strikes={StrikeLabel.S3: _strike(strike_close, ce_close, pe_close)},
        state=SimpleNamespace(active_trades=[]),
        paper_execution_adapter=adapter,
    )


def _run_manual_squareoff(monkeypatch, active_rows, adapter, **strike_kw):
    """Patch DB helpers and run the manual-scope squareoff. Returns the result dict
    plus a record of close_manual_trade_by_id calls."""
    by_id_calls = []

    async def _fake_list(index_name):
        return (active_rows, [])

    async def _fake_close_by_id(manual_trade_id, exit_price, exit_time, exit_reason):
        by_id_calls.append({"id": manual_trade_id, "price": exit_price, "reason": exit_reason})
        return ("OK", {"manual_trade_id": manual_trade_id})

    monkeypatch.setattr(manual_models, "list_manual_trades", _fake_list)
    monkeypatch.setattr(manual_models, "close_manual_trade_by_id", _fake_close_by_id)

    runner = _runner_stub(active_rows, adapter, **strike_kw)
    result = asyncio.run(StrategyRunner._mtm_squareoff_scope(runner, "manual", "TEST"))
    return result, by_id_calls


def test_single_leg_closed_by_id(monkeypatch):
    rows = [{"manual_trade_id": "ce1", "label": "S3", "direction": "LONG",
             "instrument_type": "SINGLE_LEG", "leg": "CE"}]
    adapter = _FakeAdapter()
    result, by_id_calls = _run_manual_squareoff(monkeypatch, rows, adapter)
    assert result["manual_closed"] == 1
    assert len(by_id_calls) == 1
    assert by_id_calls[0]["id"] == "ce1"
    assert by_id_calls[0]["price"] == 60.0  # ce_close, not strike.close
    assert adapter.calls == []  # STRADDLE path NOT used for SINGLE_LEG


def test_straddle_still_uses_label_path(monkeypatch):
    rows = [{"manual_trade_id": "st1", "label": "S3", "direction": "SHORT",
             "instrument_type": "STRADDLE", "leg": None}]
    adapter = _FakeAdapter()
    result, by_id_calls = _run_manual_squareoff(monkeypatch, rows, adapter)
    assert result["manual_closed"] == 1
    assert len(adapter.calls) == 1
    assert adapter.calls[0]["label"] == "S3"
    assert adapter.calls[0]["exit_price"] == 100.0  # combined close
    assert by_id_calls == []  # per-ID path NOT used for STRADDLE


def test_strategy_unaffected(monkeypatch):
    # manual-scope squareoff must not touch strategy active_trades.
    rows = [{"manual_trade_id": "ce1", "label": "S3", "direction": "LONG",
             "instrument_type": "SINGLE_LEG", "leg": "CE"}]
    adapter = _FakeAdapter()
    result, _ = _run_manual_squareoff(monkeypatch, rows, adapter)
    assert result["strategy_closed"] == 0
    assert result["strategy_failed"] == 0


def test_manual_unaffected_by_strategy_mtm(monkeypatch):
    # strategy-scope squareoff must not list/close manual rows.
    list_called = {"n": 0}

    async def _fake_list(index_name):
        list_called["n"] += 1
        return ([], [])

    monkeypatch.setattr(manual_models, "list_manual_trades", _fake_list)
    runner = SimpleNamespace(
        index_name="NIFTY",
        strikes={},
        state=SimpleNamespace(active_trades=[]),
        paper_execution_adapter=_FakeAdapter(),
    )
    result = asyncio.run(StrategyRunner._mtm_squareoff_scope(runner, "strategy", "TEST"))
    assert result["manual_closed"] == 0
    assert list_called["n"] == 0  # strategy scope never lists manual trades


def test_skipped_on_no_ltp(monkeypatch):
    # SINGLE_LEG CE with ce_close=0 → manual_skipped, not manual_closed.
    rows = [{"manual_trade_id": "ce1", "label": "S3", "direction": "LONG",
             "instrument_type": "SINGLE_LEG", "leg": "CE"}]
    adapter = _FakeAdapter()
    result, by_id_calls = _run_manual_squareoff(monkeypatch, rows, adapter, ce_close=0.0)
    assert result["manual_skipped"] == 1
    assert result["manual_closed"] == 0
    assert by_id_calls == []
    assert result["is_partial"] is True
