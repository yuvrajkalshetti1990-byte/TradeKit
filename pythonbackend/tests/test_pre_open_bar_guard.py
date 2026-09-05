"""Pre-open bar guard — a bar target before 09:15 must never be processed.

Production 2026-09-04: the 09:15:03 wake targeted 09:12 (tf=3), a bar NSE never
printed. _process_bar ran anyway on the PRIOR SESSION's stale OHLC and exited
market-open entries at 09:12 — before their own 09:15 entry.
"""

import inspect
from datetime import datetime

from app.strategy.strategy_runner import MARKET_TZ, StrategyRunner, compute_bar_target


def _ist(h: int, m: int, s: int) -> datetime:
    return datetime(2026, 9, 4, h, m, s, tzinfo=MARKET_TZ)


def test_pre_open_target_is_skipped():
    """First market-hours wake (09:15:03) targets a pre-open bar for every tf."""
    assert compute_bar_target(_ist(9, 15, 3), 3) is None    # → 09:12
    assert compute_bar_target(_ist(9, 15, 3), 5) is None    # → 09:10
    assert compute_bar_target(_ist(9, 15, 3), 15) is None   # → 09:00


def test_first_real_bar_is_not_skipped():
    """Off-by-one tripwire: the session's FIRST bar (09:15) must still process.

    A `<=` comparison instead of `<` would drop it — losing the first bar and
    day-open confirmation. Guaranteed parity break.
    """
    assert compute_bar_target(_ist(9, 18, 3), 3) == _ist(9, 15, 0)
    assert compute_bar_target(_ist(9, 20, 3), 5) == _ist(9, 15, 0)


def test_midsession_unchanged():
    assert compute_bar_target(_ist(14, 21, 3), 3) == _ist(14, 18, 0)


def test_run_loop_uses_the_guard():
    src = inspect.getsource(StrategyRunner._run_loop)
    assert "compute_bar_target" in src
    assert "target_time is None" in src
