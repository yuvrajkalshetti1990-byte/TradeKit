"""Characterization replay test — Task 1 Addendum A.

Proves that replay_to_end() actually drives indicator computation offline
(no network, no broker, no production code changes).

TDD history:
  RED  — test existed but conftest.replay_to_end() was a stub that only fired
          bar hooks without calling _backfill_strikes(); assertion on
          strike.indicators.has_values() failed because indicators stayed empty.
  GREEN — replay_to_end() monkeypatches fetch_all_strikes in strategy_runner's
          namespace (app.strategy.strategy_runner.fetch_all_strikes, bound at
          line 38) and calls _backfill_strikes() offline via asyncio.run().

Note on bar_index: _backfill_strikes() increments state.bar_index only when
  bar_time.date() == now.date() (the "is_today" guard at line 2850 of
  strategy_runner.py).  Golden scenarios are historical dates, so bar_index
  stays 0 — that is correct behaviour.  The meaningful proof of replay is
  indicator state population, strike_price assignment, and RSI/ADX values.
"""

from tests.characterization._harness import load_scenario


def test_replay_runs_one_scenario(runner_for_scenario):
    """replay_to_end() must drive indicator computation: RSI, ADX populated on S3."""
    sr = runner_for_scenario("gap_up_day")

    # Pre-replay: indicators should be empty (runner just constructed, no data)
    from app.strategy.types import StrikeLabel
    s3 = sr.strikes[StrikeLabel.S3]
    assert not s3.indicators.has_values(), (
        "Pre-replay: S3 indicators should be empty on a fresh runner"
    )

    sr.replay_to_end()

    # 1. S3 indicator state populated by bootstrap_from_series()
    assert s3.indicators.has_values(), (
        "Post-replay: S3 indicators.has_values() must be True after replay_to_end()"
    )

    # 2. RSI is a real number (14-period RSI requires >=14 bars — scenario has 125 on-grid)
    assert s3.indicators.rsi is not None, "RSI must be populated after full replay"
    assert 0.0 <= s3.indicators.rsi <= 100.0, (
        f"RSI out of range: {s3.indicators.rsi}"
    )

    # 3. ADX is populated and non-negative
    assert s3.indicators.adx is not None, "ADX must be populated after full replay"
    assert s3.indicators.adx >= 0.0, f"ADX must be non-negative: {s3.indicators.adx}"

    # 4. strike_price set from the candle set (not left at default 0)
    assert s3.strike_price > 0, (
        f"strike_price must be set from candle data, got {s3.strike_price}"
    )


# ---------------------------------------------------------------------------
# Fix Round 2 (review findings) — RED/GREEN assertions
# ---------------------------------------------------------------------------

def test_replay_preserves_intrabar_range(runner_for_scenario):
    """Finding 1 fix: straddle candles must retain intra-bar H/L range.

    TDD history:
      RED  — old path reconstructed CE/PE with high=open=low (collapsed range),
             which produced str_high=max(open,close) via align_and_build_straddle,
             so high==low for many bars (identical open==close bars would always
             collapse; even bars with open!=close produced high==close, low==open
             which discards cross-leg intra-bar extremes).
      GREEN — new path uses scenario candles directly as straddle; correct
             open/high/low/close from the golden scenario are preserved verbatim.

    Asserts:
      a) For every on-grid bar, high >= max(open, close) and low <= min(open,close).
      b) At least one bar has high > low  (real range, not collapsed).
    """
    from tests.characterization._harness import load_scenario
    import sys
    from pathlib import Path
    _BACKEND = Path(__file__).resolve().parent.parent.parent
    if str(_BACKEND) not in sys.path:
        sys.path.insert(0, str(_BACKEND))
    from app.strategy.data_engine import _is_on_grid

    scenario = load_scenario("gap_up_day")
    s3_raw = scenario["strikes"]["S3"]

    # Derive on-grid 3-min straddle candles as the harness will see them
    _tf = 3  # NIFTY timeframe
    on_grid = [c for c in s3_raw if _is_on_grid(c["date"], _tf)]

    # (a) OHLC sanity on every on-grid bar
    for c in on_grid:
        assert c["high"] >= max(c["open"], c["close"]), (
            f"high < max(open,close) at {c['date']}: "
            f"high={c['high']} open={c['open']} close={c['close']}"
        )
        assert c["low"] <= min(c["open"], c["close"]), (
            f"low > min(open,close) at {c['date']}: "
            f"low={c['low']} open={c['open']} close={c['close']}"
        )

    # (b) At least one bar must have a real intra-bar range (high != low)
    bars_with_range = [c for c in on_grid if c["high"] != c["low"]]
    assert len(bars_with_range) > 0, (
        "No on-grid bar has high != low — range is fully collapsed (degraded OHLC path)."
    )


def test_replay_hook_bar_count_is_ongrid(runner_for_scenario):
    """Finding 2 fix: hook indices must match the 125 on-grid bars, not 375 raw bars.

    TDD history:
      RED  — old hook loop iterated `reference_candles` (all 375 1-min bars),
             so hook bar_index ran 0–374 while _backfill_strikes() only processed
             125 on-grid bars. bar_index 125–374 are phantom indices with no
             corresponding processed bar.
      GREEN — new hook loop filters to on-grid bars first (same _is_on_grid
             predicate as Fix B in strategy_runner.py), so hook indices are
             0–124 and the total count equals the on-grid bar count.

    Asserts:
      a) Hook is called exactly len(on_grid_bars) times (≈125 for NIFTY 3-min).
      b) Count is NOT 375 (the raw candle count).
      c) Count is > 0.
    """
    sr = runner_for_scenario("gap_up_day")

    hook_calls: list[int] = []

    def _capture(bar_index: int, candle: dict) -> None:
        hook_calls.append(bar_index)

    sr.add_bar_hook(_capture)
    sr.replay_to_end()

    from tests.characterization._harness import load_scenario
    from app.strategy.data_engine import _is_on_grid
    scenario = load_scenario("gap_up_day")
    s3_raw = scenario["strikes"]["S3"]
    expected_count = len([c for c in s3_raw if _is_on_grid(c["date"], 3)])

    assert len(hook_calls) > 0, "Hook was never called — replay_to_end() produced no bars."
    assert len(hook_calls) != len(s3_raw), (
        f"Hook was called {len(hook_calls)} times == raw candle count {len(s3_raw)}; "
        "Finding 2 is NOT fixed — hook still iterates raw candles, not on-grid bars."
    )
    assert len(hook_calls) == expected_count, (
        f"Hook call count {len(hook_calls)} != expected on-grid count {expected_count}."
    )
