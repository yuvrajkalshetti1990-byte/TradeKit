"""
FillModelAdapter implementations — NOT wired into the current runtime.

Used in BACKTEST mode only.
Not used in PAPER (fills at strike.close) or LIVE (broker fills).

Fill models differ in which price within the bar is used as the fill price.
The choice significantly affects backtest P&L — always record which model was used.

All implementations must set Fill.fill_type = FillType.BACKTEST.

Phase 5: wire into BacktestExecutionAdapter.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.adapters.interfaces import FillModelAdapter
from app.adapters.models import (
    BacktestFillConfig,
    Candle,
    Fill,
    FillType,
    OrderRequest,
)


def _synthetic_order_id(order: OrderRequest, candle: Candle) -> str:
    """Produce a deterministic trace ID for a backtest fill."""
    ts = candle.timestamp.strftime("%Y%m%dT%H%M%S") if candle.timestamp else "UNKNOWN"
    return f"BT_{order.symbol}_{order.side}_{ts}"


class MarketCloseFillModel(FillModelAdapter):
    """
    Fill at bar close price.

    Conservative for long entries (bought at highest price seen in bar).
    Optimistic for short entries (premium received at bar close).
    Use when signal fires at bar close and fill assumed at that price.
    Matches current PAPER fill model (strike.close at tick_update time).
    """

    def compute_fill(self, order: OrderRequest, candle: Candle) -> Fill:
        fill_price = candle.close
        return Fill(
            order_id=_synthetic_order_id(order, candle),
            symbol=order.symbol,
            side=order.side,
            qty=order.qty,
            price=fill_price,
            timestamp=candle.timestamp or datetime.now(timezone.utc),
            fill_type=FillType.BACKTEST,
            is_partial=False,
            fees=0.0,  # populated separately via compute_charges()
        )

    def compute_charges(self, fill: Fill, config: BacktestFillConfig) -> float:
        return _calculate_charges(fill, config)

    def describe(self) -> str:
        return "MARKET_CLOSE: fills at bar close price (current PAPER equivalent)"


class NextBarOpenFillModel(FillModelAdapter):
    """
    Fill at the OPEN price of the bar following the signal bar.

    Most realistic for signal-on-close strategies: signal fires at bar N close,
    order executes at bar N+1 open.
    Requires the caller to pass the NEXT bar as `candle`, not the signal bar.
    """

    def compute_fill(self, order: OrderRequest, candle: Candle) -> Fill:
        fill_price = candle.open
        return Fill(
            order_id=_synthetic_order_id(order, candle),
            symbol=order.symbol,
            side=order.side,
            qty=order.qty,
            price=fill_price,
            timestamp=candle.timestamp or datetime.now(timezone.utc),
            fill_type=FillType.BACKTEST,
            is_partial=False,
            fees=0.0,
        )

    def compute_charges(self, fill: Fill, config: BacktestFillConfig) -> float:
        return _calculate_charges(fill, config)

    def describe(self) -> str:
        return "NEXT_BAR_OPEN: fills at open of the bar following the signal bar"


class VWAPFillModel(FillModelAdapter):
    """
    Fill at bar VWAP — approximated as (open + high + low + close) / 4.

    True VWAP requires tick data. This is an approximation using typical price.
    Splits the difference between optimistic and pessimistic fill assumptions.
    """

    def compute_fill(self, order: OrderRequest, candle: Candle) -> Fill:
        fill_price = (candle.open + candle.high + candle.low + candle.close) / 4.0
        return Fill(
            order_id=_synthetic_order_id(order, candle),
            symbol=order.symbol,
            side=order.side,
            qty=order.qty,
            price=round(fill_price, 2),
            timestamp=candle.timestamp or datetime.now(timezone.utc),
            fill_type=FillType.BACKTEST,
            is_partial=False,
            fees=0.0,
        )

    def compute_charges(self, fill: Fill, config: BacktestFillConfig) -> float:
        return _calculate_charges(fill, config)

    def describe(self) -> str:
        return "VWAP: fills at (open+high+low+close)/4 approximation"


class WorstCaseFillModel(FillModelAdapter):
    """
    Pessimistic fill — worst price seen in the bar.

    BUY  (opening short position = buy to cover PE, or buy CE leg):
        fills at bar HIGH (most expensive intra-bar price for buyer)
    SELL (opening short straddle = sell CE+PE premium):
        fills at bar LOW (least premium received)

    Use for conservative P&L estimation when slippage impact is unknown.
    """

    def compute_fill(self, order: OrderRequest, candle: Candle) -> Fill:
        fill_price = candle.high if order.side == "BUY" else candle.low
        return Fill(
            order_id=_synthetic_order_id(order, candle),
            symbol=order.symbol,
            side=order.side,
            qty=order.qty,
            price=fill_price,
            timestamp=candle.timestamp or datetime.now(timezone.utc),
            fill_type=FillType.BACKTEST,
            is_partial=False,
            fees=0.0,
        )

    def compute_charges(self, fill: Fill, config: BacktestFillConfig) -> float:
        return _calculate_charges(fill, config)

    def describe(self) -> str:
        return "WORST_CASE: fills at bar high (BUY) or bar low (SELL)"


# ---------------------------------------------------------------------------
# Shared charge calculator
# ---------------------------------------------------------------------------

def _calculate_charges(fill: Fill, config: BacktestFillConfig) -> float:
    """
    Compute total charges for a single fill.

    NSE options charge structure (indicative — verify against current exchange circulars):
      Brokerage:      config.brokerage_per_lot × lots (both sides)
      STT:            0.0125% of sell-side turnover (sell_qty × sell_price)
      Exchange fee:   config.exchange_fee_percent × turnover (both sides)
      Stamp duty:     config.stamp_duty_percent × buy-side turnover
      GST:            18% on (brokerage + exchange fee) — not modelled here

    Returns total charge in INR (positive = cost deducted from gross P&L).
    """
    turnover = fill.qty * fill.price

    # Slippage
    slippage_cost = 0.0
    if config.slippage_mode == "FIXED":
        slippage_cost = config.slippage_value * fill.qty
    elif config.slippage_mode == "PERCENTAGE":
        slippage_cost = turnover * config.slippage_value

    # Charges
    brokerage = config.brokerage_per_lot  # assumes qty = 1 lot; caller must scale if multi-lot
    stt = (turnover * config.stt_percent / 100) if fill.side == "SELL" else 0.0
    exchange_fee = turnover * config.exchange_fee_percent / 100
    stamp_duty = (turnover * config.stamp_duty_percent / 100) if fill.side == "BUY" else 0.0

    return round(slippage_cost + brokerage + stt + exchange_fee + stamp_duty, 4)


def get_fill_model(fill_model_name: str) -> FillModelAdapter:
    """
    Factory returning the correct FillModelAdapter by name.

    fill_model_name must match BacktestFillConfig.fill_model / FillModel.* constants.
    """
    from app.adapters.models import FillModel
    _map = {
        FillModel.MARKET_CLOSE: MarketCloseFillModel,
        FillModel.NEXT_BAR_OPEN: NextBarOpenFillModel,
        FillModel.VWAP: VWAPFillModel,
        FillModel.WORST_CASE: WorstCaseFillModel,
    }
    cls = _map.get(fill_model_name)
    if cls is None:
        raise ValueError(
            f"Unknown fill model: {fill_model_name!r}. "
            f"Valid: {list(_map.keys())}"
        )
    return cls()
