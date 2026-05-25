"""
Execution adapter skeletons — NOT wired into the current runtime.

Current PAPER execution path (unchanged):
  Entry:    strategy_runner._execute_entry()  → open_trade() → DB insert
  Exit:     strategy_runner._execute_exit()   → close_trade() → DB update + strike.banked
  Book:     strategy_runner.book_trade(id)    → user-initiated PAPER close at current LTP
  MTM SO:   strategy_runner._mtm_squareoff_scope() → book_trade() per active SIGNAL trade
  Manual:   db.manual_models.close_matching_manual_trades()

PAPER fills are synchronous, deterministic, and use strike.close as fill price.
No order IDs. No broker calls. No partial fills.

Phase 4 migration: route book_trade() and MTM square-off through PaperExecutionAdapter.
Prove Book/Square-Off behavior unchanged before merging.

LIVE guard in production (unchanged):
  strategy_runner.book_trade() returns LIVE_BOOK_REQUIRES_BROKER_EXECUTION
  when execution_mode == "LIVE". LiveExecutionAdapter mirrors that guard.
"""

from __future__ import annotations

from app.adapters.interfaces import ExecutionAdapter
from app.adapters.models import CancelResult, Fill, OrderRequest, OrderResult, OrderStatus


class PaperExecutionAdapter(ExecutionAdapter):
    """
    Skeleton for PAPER execution contract.

    Maps to current runtime:
      place_order  → strategy_runner._execute_entry() (synthetic fill at strike.close)
      square_off   → strategy_runner.book_trade(trade_id)
      get_fills    → reconstruct from trades DB rows (realized_pnl, exit_price)
      cancel_order → not applicable (no pending orders in PAPER)
      get_order_status → not applicable (fills are synchronous)
    """

    async def place_order(self, order: OrderRequest) -> OrderResult:
        # Phase 4: delegate to strategy_runner._execute_entry()
        # Fill price = strike.close at the moment of tick_update.
        # Returns synthetic fill immediately — no async broker call.
        raise NotImplementedError("Phase 4")

    async def square_off(self, position_ref: str) -> OrderResult:
        # Phase 4: delegate to strategy_runner.book_trade(position_ref)
        # Must preserve: strike.banked update, DB close_trade(), pnlPoints sync.
        raise NotImplementedError("Phase 4")

    async def get_order_status(self, order_id: str) -> OrderStatus:
        # Not applicable — PAPER fills are synchronous; there is no pending state.
        raise NotImplementedError("Not applicable for PAPER")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        # Phase 4: reconstruct from trades DB: entry_price, exit_price, realized_pnl
        raise NotImplementedError("Phase 4")

    async def cancel_order(self, order_id: str) -> CancelResult:
        # Not applicable — PAPER has no pending orders to cancel.
        raise NotImplementedError("Not applicable for PAPER")


class LiveExecutionAdapter(ExecutionAdapter):
    """
    LIVE execution — NOT IMPLEMENTED.

    All methods return LIVE_REQUIRES_BROKER_EXECUTION until the following
    are in place (none of which exist yet):
      - broker authentication verified
      - place_order() calling real broker API with order_id tracking
      - fill confirmation before any DB mutation
      - get_order_status() polling loop
      - partial-fill handling
      - position reconciliation on restart

    This mirrors the existing production guard in strategy_runner.book_trade():
      if self.config.execution_mode == "LIVE":
          return {"error": "LIVE_BOOK_REQUIRES_BROKER_EXECUTION", ...}
    """

    _GUARD = "LIVE_REQUIRES_BROKER_EXECUTION"
    _MSG = "LIVE execution not implemented. No DB mutation performed."

    async def place_order(self, order: OrderRequest) -> OrderResult:
        return OrderResult(accepted=False, error_code=self._GUARD, message=self._MSG)

    async def square_off(self, position_ref: str) -> OrderResult:
        return OrderResult(accepted=False, error_code=self._GUARD, message=self._MSG)

    async def get_order_status(self, order_id: str) -> OrderStatus:
        return OrderStatus(order_id=order_id, status="UNKNOWN")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        return []

    async def cancel_order(self, order_id: str) -> CancelResult:
        return CancelResult(cancelled=False, error_code=self._GUARD)


class BacktestExecutionAdapter(ExecutionAdapter):
    """
    Backtest execution — FUTURE STUB (Phase 5).

    Will implement:
      - Configurable fill model: market / open / VWAP / next-bar-open
      - Slippage model: fixed / percentage / volatility-based
      - Charges model: brokerage + STT + exchange fees
      - Isolated state: no writes to live trades DB
      - Fill reconstruction for backtest P&L reporting

    No behavior until Phase 5 implementation is approved and scoped.
    """

    async def place_order(self, order: OrderRequest) -> OrderResult:
        raise NotImplementedError("Phase 5: BacktestExecutionAdapter not yet implemented")

    async def square_off(self, position_ref: str) -> OrderResult:
        raise NotImplementedError("Phase 5")

    async def get_order_status(self, order_id: str) -> OrderStatus:
        raise NotImplementedError("Phase 5")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        raise NotImplementedError("Phase 5")

    async def cancel_order(self, order_id: str) -> CancelResult:
        raise NotImplementedError("Phase 5")
