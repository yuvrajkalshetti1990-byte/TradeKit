"""Phase 5 (architecture modernization) — DayOpenService single ownership.

Also structurally re-verifies the LIVE-21 immutability invariant (CLAUDE.md
§13.5): day-open acquisition writes only day_open* metadata and OHLC — never
active-trade fields.
"""
from __future__ import annotations

import inspect

from app.strategy.day_open_service import DayOpenService
from app.strategy.strategy_runner import StrategyRunner

MOVED = ["_find_0915_open", "_acquire_candle_0915_open",
         "_acquire_broker_option_open", "_finalized_0915_candle",
         "_acquire_session_open_anchor"]


def test_runner_day_open_methods_are_delegates():
    for name in MOVED:
        src = inspect.getsource(getattr(StrategyRunner, name))
        assert "DayOpenService" in src, name
        assert len([l for l in src.splitlines() if l.strip()
                    and not l.strip().startswith(('"""', "#", "@"))]) <= 3, name


def test_day_open_service_never_writes_trade_fields():
    """LIVE-21 immutability: no active-trade field assignment in the service."""
    src = inspect.getsource(DayOpenService)
    forbidden = [".ep =", ".ll =", ".entry_price =", ".trigger =",
                 ".current_trade_id =", ".fixed_sl =", ".target ="]
    for pat in forbidden:
        assert pat not in src, f"day-open path must never write {pat!r}"
