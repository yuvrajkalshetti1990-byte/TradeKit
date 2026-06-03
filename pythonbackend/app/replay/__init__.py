"""
Replay/Backtest lab — Phase 5.1 (isolated, read-only).

Scope (approved):
  1. One-day historical candle load via FyersHistoricalDataAdapter.
  2. DataQualityReport.
  3. Pure indicator replay (incremental_engine.replay_indicator_series).
  4. Golden-scenario parity gate framework.
  5. JSON output under data/backtests/<run_id>/.

Explicitly NOT in Phase 5.1:
  - No trade simulation (headline P&L deferred until orchestration parity passes).
  - No production strategy_data.db writes (trades/manual_trades/strike_state/daily_pnl/candles/market_data).
  - No broker order calls. No live WebSocket. No StrategyRunner singleton use/mutation.
  - No strategy/signal/entry/exit/P&L formula changes.

The safety flags below are asserted by replay code paths via assert_replay_safe().
They are constants, never flipped at runtime in Phase 5.1.
"""

from __future__ import annotations

REPLAY_MODE: bool = True
ALLOW_PRODUCTION_DB_WRITE: bool = False
ALLOW_BROKER_ORDER: bool = False
ALLOW_LIVE_WS: bool = False


class ReplaySafetyError(RuntimeError):
    """Raised when a replay code path attempts a forbidden production action."""


def assert_replay_safe() -> None:
    """Fail fast if any forbidden capability has been enabled."""
    if not REPLAY_MODE:
        raise ReplaySafetyError("REPLAY_MODE must be True in the replay lab")
    if ALLOW_PRODUCTION_DB_WRITE:
        raise ReplaySafetyError("ALLOW_PRODUCTION_DB_WRITE must be False — replay never writes strategy_data.db")
    if ALLOW_BROKER_ORDER:
        raise ReplaySafetyError("ALLOW_BROKER_ORDER must be False — replay never places orders")
    if ALLOW_LIVE_WS:
        raise ReplaySafetyError("ALLOW_LIVE_WS must be False — replay never opens a live websocket")
