"""Phase 2 (architecture modernization) — regime/mode/trade-type single source.

StrategyRunner._calc_regime_str/_calc_mode_str/_calc_trade_type became thin
delegates to regime_engine (ARCHITECTURE.md invariant I4). These tests prove the
delegates are byte-identical to the pre-Phase-2 inline implementations, which are
preserved below VERBATIM as the reference (copied from strategy_runner.py @
commit 15158f6, lines 4408-4464).

If one of these tests fails, the regime_engine and the legacy runner behavior
have diverged — that is a Pine-parity event: STOP and reconcile against
docs/pinescript_row.pine, do not patch the test.
"""
from __future__ import annotations

import itertools
from types import SimpleNamespace

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.types import IndicatorSnapshot


# ── Legacy reference implementations (verbatim pre-Phase-2 copies) ───────────

def _legacy_calc_regime_str(close, day_open, ce_gain, pe_gain):
    if close > day_open:
        return "BULLISH" if ce_gain >= pe_gain else "SHORT COV"
    elif close < day_open:
        return "BEARISH" if pe_gain > ce_gain else "DECAY"
    return "SIDEWAYS"


def _legacy_calc_mode_str(ind):
    rsi = ind.rsi or 0
    adx = ind.adx or 0
    di_p = ind.plus_di or 0
    di_m = ind.minus_di or 0
    if adx < 15:
        return "SHORT"
    if rsi > 50 and di_p > di_m:
        return "BUY CE"
    if rsi < 40 and di_m > di_p:
        return "BUY PE"
    if adx > 20 and 40 <= rsi <= 60:
        return "LONG STR"
    return "SHORT"


def _legacy_calc_trade_type(close, day_open, ce_gain, pe_gain, mode, chop,
                            chop_threshold):
    if chop > chop_threshold or mode == "WAIT...":
        return "NoTrade"
    if mode == "SHORT" and close < day_open:
        return "Sell Str"
    if mode in ("BUY CE", "LONG STR", "BUY PE"):
        if ce_gain >= pe_gain:
            return "Buy CE"
        elif pe_gain > ce_gain:
            return "Buy PE"
        return "Buy Str"
    return "NoTrade"


# ── Stub self: the delegates read only config.logic.chop_threshold ───────────

def _runner_stub(chop_threshold: float = 61.8):
    return SimpleNamespace(config=SimpleNamespace(
        logic=SimpleNamespace(chop_threshold=chop_threshold)))


# ── Input grids: every branch boundary of every rule ─────────────────────────

PRICES = [(100.0, 90.0), (90.0, 100.0), (100.0, 100.0), (0.0, 0.0)]
GAINS = [(5.0, 3.0), (3.0, 5.0), (4.0, 4.0), (0.0, 0.0), (-2.0, -1.0)]
RSIS = [None, 0.0, 39.9, 40.0, 44.9, 45.0, 50.0, 50.1, 55.0, 55.1, 60.0, 60.1, 75.0]
ADXS = [None, 0.0, 14.9, 15.0, 20.0, 20.1, 30.0]
DIS = [(10.0, 20.0), (20.0, 10.0), (15.0, 15.0), (None, None)]
CHOPS = [0.0, 50.0, 61.8, 61.81, 90.0]
THRESHOLDS = [61.8, 50.0]


def test_regime_str_equivalence():
    stub = _runner_stub()
    for (close, day_open), (ce, pe) in itertools.product(PRICES, GAINS):
        assert StrategyRunner._calc_regime_str(stub, close, day_open, ce, pe) == \
            _legacy_calc_regime_str(close, day_open, ce, pe), \
            (close, day_open, ce, pe)


def test_mode_str_equivalence():
    stub = _runner_stub()
    for rsi, adx, (di_p, di_m) in itertools.product(RSIS, ADXS, DIS):
        ind = IndicatorSnapshot(rsi=rsi, adx=adx, plus_di=di_p, minus_di=di_m)
        assert StrategyRunner._calc_mode_str(stub, ind) == \
            _legacy_calc_mode_str(ind), (rsi, adx, di_p, di_m)


def test_trade_type_equivalence_full_pipeline():
    """Flow mode through _calc_mode_str exactly as the three production call
    sites do, then compare trade type across the full grid."""
    for threshold in THRESHOLDS:
        stub = _runner_stub(threshold)
        for rsi, adx, (di_p, di_m) in itertools.product(RSIS, ADXS, DIS):
            ind = IndicatorSnapshot(rsi=rsi, adx=adx, plus_di=di_p, minus_di=di_m)
            mode = StrategyRunner._calc_mode_str(stub, ind)
            for (close, day_open), (ce, pe), chop in itertools.product(
                    PRICES, GAINS, CHOPS):
                assert StrategyRunner._calc_trade_type(
                    stub, close, day_open, ce, pe, mode, chop) == \
                    _legacy_calc_trade_type(
                        close, day_open, ce, pe, mode, chop, threshold), \
                    (rsi, adx, di_p, di_m, close, day_open, ce, pe, mode, chop, threshold)


def test_trade_type_wait_sentinel():
    """The legacy 'WAIT...' sentinel (dead in production, kept for safety) still
    yields NoTrade."""
    stub = _runner_stub()
    assert StrategyRunner._calc_trade_type(
        stub, 90.0, 100.0, 1.0, 2.0, "WAIT...", 0.0) == "NoTrade"


def test_runner_delegates_to_regime_engine():
    """Structural guard: the runner methods must contain no regime rules of
    their own — they must call the regime_engine functions (invariant I4)."""
    import inspect
    src = inspect.getsource(StrategyRunner._calc_regime_str)
    assert "classify_price_regime" in src
    src = inspect.getsource(StrategyRunner._calc_mode_str)
    assert "classify_indicator_regime" in src
    src = inspect.getsource(StrategyRunner._calc_trade_type)
    assert "classify_trade_type" in src
