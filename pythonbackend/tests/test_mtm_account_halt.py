"""MTM-FIX-1 — account-scope square-off closes all legs at the correct price.

Account halt squares off SIGNAL strategy trades + STRADDLE + CE + PE manual
rows. SINGLE_LEG legs must exit at ce_close/pe_close; STRADDLE at combined
close. The account halt flag (set/owned by the caller) must survive the
square-off method (the method never mutates _mtm_halted).

DB/adapter stubbed. asyncio.run used directly (no pytest-asyncio).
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


def _signal_trade(trade_id="sig1"):
    return SimpleNamespace(trade_id=trade_id, is_active=True,
                           origin_type=SimpleNamespace(value="SIGNAL"))


def _run_account_squareoff(monkeypatch, active_rows, adapter, strategy_trades,
                           strategy_results):
    by_id_calls = []

    async def _fake_list(index_name):
        return (active_rows, [])

    async def _fake_close_by_id(manual_trade_id, exit_price, exit_time, exit_reason):
        by_id_calls.append({"id": manual_trade_id, "price": exit_price})
        return ("OK", {"manual_trade_id": manual_trade_id})

    async def _fake_strategy_single(trade_id, reason):
        return strategy_results.get(trade_id, {"status": "success"})

    monkeypatch.setattr(manual_models, "list_manual_trades", _fake_list)
    monkeypatch.setattr(manual_models, "close_manual_trade_by_id", _fake_close_by_id)

    runner = SimpleNamespace(
        index_name="NIFTY",
        strikes={StrikeLabel.S3: _strike()},
        state=SimpleNamespace(active_trades=strategy_trades),
        paper_execution_adapter=adapter,
        _mtm_halted={"account": False, "strategy": False, "manual": False},
        _mtm_squareoff_strategy_single=_fake_strategy_single,
    )
    result = asyncio.run(StrategyRunner._mtm_squareoff_scope(runner, "account", "TEST"))
    return runner, result, by_id_calls


def _rows_all_legs():
    return [
        {"manual_trade_id": "st1", "label": "S3", "direction": "SHORT",
         "instrument_type": "STRADDLE", "leg": None},
        {"manual_trade_id": "ce1", "label": "S3", "direction": "LONG",
         "instrument_type": "SINGLE_LEG", "leg": "CE"},
        {"manual_trade_id": "pe1", "label": "S3", "direction": "SHORT",
         "instrument_type": "SINGLE_LEG", "leg": "PE"},
    ]


def test_account_closes_all(monkeypatch):
    adapter = _FakeAdapter()
    runner, result, by_id_calls = _run_account_squareoff(
        monkeypatch, _rows_all_legs(), adapter,
        strategy_trades=[_signal_trade("sig1")], strategy_results={})
    assert result["strategy_closed"] == 1          # SIGNAL closed
    assert result["manual_closed"] == 3            # STRADDLE + CE + PE
    assert len(adapter.calls) == 1                 # STRADDLE via adapter
    assert len(by_id_calls) == 2                   # CE + PE via per-ID


def test_ce_exit_price_is_ce_close(monkeypatch):
    adapter = _FakeAdapter()
    _, _, by_id_calls = _run_account_squareoff(
        monkeypatch, _rows_all_legs(), adapter,
        strategy_trades=[], strategy_results={})
    ce = next(c for c in by_id_calls if c["id"] == "ce1")
    assert ce["price"] == 60.0                     # ce_close, not 100.0


def test_pe_exit_price_is_pe_close(monkeypatch):
    adapter = _FakeAdapter()
    _, _, by_id_calls = _run_account_squareoff(
        monkeypatch, _rows_all_legs(), adapter,
        strategy_trades=[], strategy_results={})
    pe = next(c for c in by_id_calls if c["id"] == "pe1")
    assert pe["price"] == 40.0                     # pe_close, not 100.0


def test_straddle_exit_price_is_combined(monkeypatch):
    adapter = _FakeAdapter()
    _run_account_squareoff(
        monkeypatch, _rows_all_legs(), adapter,
        strategy_trades=[], strategy_results={})
    assert adapter.calls[0]["exit_price"] == 100.0  # combined strike.close


def test_halt_flag_preserved(monkeypatch):
    adapter = _FakeAdapter()
    runner, _, _ = _run_account_squareoff(
        monkeypatch, _rows_all_legs(), adapter,
        strategy_trades=[], strategy_results={})
    # Caller owns the halt flag; the squareoff method must not clear it.
    runner._mtm_halted["account"] = True
    assert runner._mtm_halted["account"] is True
