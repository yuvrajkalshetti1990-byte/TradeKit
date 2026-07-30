"""Opening Trade Mode — replay parity (Phase 4).

simulate_strike_trades: the IGNORE_LOGIC opening trade prices at the candle's
leg embeds (ce_close/pe_close) when openingTradeMode is CE_ONLY/PE_ONLY; the
decision anchor stays on the combined series; BOTH mode is bit-identical to
pre-feature behavior; a missing leg embed skips the entry fail-closed.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.replay.trade_simulator import simulate_strike_trades  # noqa: E402
from app.strategy.config import StrategyConfig  # noqa: E402
from app.strategy.types import IndexType  # noqa: E402

DAY = "2026-07-22"


def _candle(hhmm: str, ce: float, pe: float):
    o = c = ce + pe
    return {
        "date": f"{DAY}T{hhmm}:00",
        "open": o, "high": o + 2.0, "low": o - 2.0, "close": c,
        "ce_open": ce, "ce_close": ce,
        "pe_open": pe, "pe_close": pe,
        "volume": 1000,
    }


def _row():
    # Duck-type of IndicatorRow — must carry every attribute _bar_data reads
    # (trade_simulator.py L75-88): ema/vwap/vwma/rsi/plus_di/minus_di/roc/chop.
    return SimpleNamespace(
        ema=380.0, rsi=50.0, adx=25.0, plus_di=20.0, minus_di=20.0,
        roc=0.0, chop=50.0, vwap=380.0, vwma=380.0,
    )


def _fixture():
    """Five 3-min candles; leg prices drift so CE/PE/combined all differ."""
    candles = [
        _candle("09:15", 200.0, 180.0),
        _candle("09:18", 198.0, 183.0),
        _candle("09:21", 196.0, 186.0),
        _candle("09:24", 194.0, 189.0),   # time-exit fires here (cutoff 09:24)
        _candle("09:27", 192.0, 192.0),
    ]
    rows = [_row() for _ in candles]
    return candles, rows


def _cfg(mode: str = "BOTH") -> StrategyConfig:
    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.long.enabled = False
    cfg.short.enabled = True
    cfg.short.ignore_logic = True
    cfg.short.opening_trade_mode = mode
    cfg.short.start_time = "09:15"
    cfg.short.time_exit_enabled = True
    cfg.short.time_exit_hour = 9
    cfg.short.time_exit_minute = 24
    cfg.short.restrict_scope = True
    cfg.short.scope.s3 = True
    return cfg


def _run(cfg, candles, rows):
    return simulate_strike_trades(
        config=cfg, label="S3", strike_price=24450.0,
        straddle_candles=candles, indicator_rows=rows,
        target_date=DAY, lot_size=75,
    )


def test_replay_both_golden():
    """I1: BOTH mode — IGNORE_LOGIC trade at combined prices, option_type STR."""
    candles, rows = _fixture()
    trades = _run(_cfg("BOTH"), candles, rows)
    opening = [t for t in trades if t.entry_signal == "IGNORE_LOGIC"]
    assert len(opening) == 1
    t = opening[0]
    assert t.option_type == "STR"
    assert t.entry_price == 380.0          # combined close of the 09:15 candle
    assert t.status == "CLOSED"
    assert t.exit_price == 383.0           # combined close of the 09:24 candle
    assert t.points == pytest.approx(380.0 - 383.0)


@pytest.mark.parametrize(
    "mode,entry_px,exit_px",
    [("CE_ONLY", 200.0, 194.0), ("PE_ONLY", 180.0, 189.0)],
)
def test_replay_single_leg_pricing(mode, entry_px, exit_px):
    """CE/PE opening trade prices entry AND exit from the leg embeds."""
    candles, rows = _fixture()
    trades = _run(_cfg(mode), candles, rows)
    opening = [t for t in trades if t.entry_signal == "IGNORE_LOGIC"]
    assert len(opening) == 1
    t = opening[0]
    assert t.option_type == mode.split("_")[0]      # CE / PE
    assert t.entry_price == entry_px
    assert t.exit_price == exit_px
    # SHORT points = leg entry - leg exit.
    assert t.points == pytest.approx(entry_px - exit_px)


def test_replay_missing_embed_skips():
    """Leg embed absent on the opening candle → entry skipped fail-closed,
    latch consumed (no later IGNORE_LOGIC retry), sim continues."""
    candles, rows = _fixture()
    for c in candles:
        c["ce_close"] = 0.0                # kill the CE embeds
    trades = _run(_cfg("CE_ONLY"), candles, rows)
    assert [t for t in trades if t.entry_signal == "IGNORE_LOGIC"] == []


def test_replay_signal_trades_stay_str():
    """Non-opening simulated trades are untouched (STR at combined close) even
    with a single-leg openingTradeMode configured."""
    candles, rows = _fixture()
    trades = _run(_cfg("CE_ONLY"), candles, rows)
    for t in trades:
        if t.entry_signal != "IGNORE_LOGIC":
            assert t.option_type == "STR"
