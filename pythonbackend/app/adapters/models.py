"""
Adapter domain models — broker-neutral typed containers.

Rules:
- No Fyers-specific field names or shapes.
- No broker SDK imports.
- No strategy-runner imports.
- Pure dataclasses and string-constant classes only.

Phase 1: contract definitions only. Zero runtime wiring.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


# ---------------------------------------------------------------------------
# Categorical constants (string-constant classes, not enums, to avoid import
# coupling with strategy/types.py enum hierarchy)
# ---------------------------------------------------------------------------

class ExpiryType:
    """Weekly vs monthly expiry distinction — critical for Fyers symbol format."""
    WEEKLY = "WEEKLY"    # compact format: NSE:NIFTY2660523450CE
    MONTHLY = "MONTHLY"  # month-name format: NSE:NIFTY26MAY23450CE


class FillType:
    """How a fill was produced."""
    PAPER = "PAPER"        # synthetic fill at backend LTP (current mode)
    BROKER = "BROKER"      # confirmed by broker API (LIVE only)
    BACKTEST = "BACKTEST"  # deterministic from fill model (future)


class MismatchSeverity:
    """Severity of a position reconciliation mismatch."""
    CRITICAL = "CRITICAL"  # LIVE startup must block on this
    WARNING = "WARNING"    # log and alert; do not block
    INFO = "INFO"          # informational drift; acceptable


# ---------------------------------------------------------------------------
# Market data models
# ---------------------------------------------------------------------------

@dataclass
class Quote:
    """Normalised live quote from any market data source."""
    symbol: str
    ltp: float
    bid: float | None = None
    ask: float | None = None
    volume: int = 0
    timestamp: datetime | None = None
    source: str = "UNKNOWN"
    reliable: bool = True
    # reliable=False when LTP is stale, WS disconnected, or snapshot-only (vol=0 guard)


@dataclass
class Candle:
    """Single OHLCV bar from any historical data source."""
    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    source: str = "UNKNOWN"
    finalized: bool = True
    # finalized=False for a forming (sub-timeframe) candle — must not be used in indicator calc


@dataclass
class SubscriptionResult:
    accepted: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Symbol resolution models
# ---------------------------------------------------------------------------

@dataclass
class ResolvedSymbol:
    """A broker-specific option symbol with its resolution metadata."""
    broker_symbol: str       # e.g. "NSE:NIFTY2660523450CE"
    index: str               # "NIFTY" | "BANKNIFTY" | "SENSEX"
    strike_price: float
    option_type: str         # "CE" | "PE"
    expiry_date: date
    expiry_type: str         # ExpiryType.WEEKLY | ExpiryType.MONTHLY
    source: str = "UNKNOWN"  # which resolver produced this
    validated: bool = False  # True if symbol confirmed against broker/API


# ---------------------------------------------------------------------------
# Order and execution models
# ---------------------------------------------------------------------------

@dataclass
class OrderRequest:
    """Broker-neutral order intent."""
    symbol: str
    side: str           # "BUY" | "SELL"
    qty: int
    order_type: str     # "MARKET" | "LIMIT" | "SL-M"
    product: str        # "MIS" | "NRML"
    price: float = 0.0
    trigger_price: float = 0.0
    tag: str = ""
    execution_mode: str = "PAPER"  # "PAPER" | "LIVE" | "BACKTEST"


@dataclass
class OrderResult:
    """Outcome of an order placement or square-off request."""
    accepted: bool
    order_id: str | None = None
    status: str = ""
    message: str = ""
    error_code: str | None = None
    broker: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class OrderStatus:
    """Current state of a placed order."""
    order_id: str
    status: str              # "PENDING" | "FILLED" | "CANCELLED" | "REJECTED"
    filled_qty: int = 0
    pending_qty: int = 0
    avg_fill_price: float = 0.0
    message: str = ""


@dataclass
class Fill:
    """Confirmed fill from broker, or synthetic PAPER/backtest fill."""
    order_id: str
    symbol: str
    side: str
    qty: int
    price: float
    timestamp: datetime
    fill_type: str = FillType.PAPER   # FillType.*
    is_partial: bool = False           # True if qty < requested qty
    fees: float = 0.0
    broker_trade_id: str = ""


@dataclass
class CancelResult:
    cancelled: bool = False
    order_id: str | None = None
    message: str = ""
    error_code: str | None = None


# ---------------------------------------------------------------------------
# Position and reconciliation models
# ---------------------------------------------------------------------------

@dataclass
class BrokerPosition:
    """Single position as reported by the broker."""
    symbol: str
    qty: int
    avg_price: float
    ltp: float = 0.0
    pnl: float = 0.0
    product: str = ""
    broker: str = ""


@dataclass
class MarginSnapshot:
    available: float = 0.0
    used: float = 0.0
    total: float = 0.0
    broker: str = ""


@dataclass
class ReconciliationMismatch:
    """Single position mismatch between local state and broker report."""
    symbol: str
    local_qty: int
    broker_qty: int
    severity: str  # MismatchSeverity.*
    message: str


@dataclass
class ReconciliationReport:
    matches: list[str] = field(default_factory=list)
    mismatches: list[ReconciliationMismatch] = field(default_factory=list)
    orphaned_broker: list[str] = field(default_factory=list)  # broker has, local doesn't
    orphaned_local: list[str] = field(default_factory=list)   # local has, broker doesn't
    warnings: list[str] = field(default_factory=list)
    has_critical: bool = False  # True if any mismatch is MismatchSeverity.CRITICAL
    # LIVE startup must check has_critical before allowing new entries


# ---------------------------------------------------------------------------
# Adapter health model
# ---------------------------------------------------------------------------

@dataclass
class AdapterHealth:
    connected: bool = False
    authenticated: bool = False
    last_event_at: datetime | None = None
    errors: list[str] = field(default_factory=list)
    mode: str = "PAPER"  # "PAPER" | "LIVE" | "BACKTEST"


# ---------------------------------------------------------------------------
# Data quality models
# ---------------------------------------------------------------------------

@dataclass
class DataQualityReport:
    complete: bool = True
    missing_symbols: list[str] = field(default_factory=list)
    missing_windows: list[str] = field(default_factory=list)  # ISO date-range strings
    warnings: list[str] = field(default_factory=list)
    # complete=False means backtest should not proceed for affected symbols


# ---------------------------------------------------------------------------
# Backtest fill / cost models
# ---------------------------------------------------------------------------

class FillModel:
    """Fill model identifiers for BacktestFillConfig."""
    MARKET_CLOSE = "MARKET_CLOSE"       # fill at bar close (conservative for long entries)
    NEXT_BAR_OPEN = "NEXT_BAR_OPEN"     # fill at next bar open (realistic for signal-on-close)
    VWAP = "VWAP"                       # fill at bar VWAP (average price approximation)
    WORST_CASE = "WORST_CASE"           # fill at bar high for BUY, low for SELL (pessimistic)


@dataclass
class BacktestFillConfig:
    """
    Configuration for backtest fill simulation and cost modelling.
    Recorded in BacktestRunResult so every run is reproducible.
    """
    fill_model: str = FillModel.MARKET_CLOSE
    slippage_mode: str = "FIXED"   # "FIXED" | "PERCENTAGE" | "NONE"
    slippage_value: float = 0.0    # points (FIXED) or decimal fraction (PERCENTAGE)
    brokerage_per_lot: float = 0.0       # INR per lot per leg (both entry and exit)
    stt_percent: float = 0.0125          # 0.0125% of sell-side premium for options
    exchange_fee_percent: float = 0.053  # NSE transaction charge (% of turnover)
    stamp_duty_percent: float = 0.003    # buy-side stamp duty (% of premium)


@dataclass
class BacktestRunResult:
    """Summary result of a completed backtest run."""
    run_id: str
    index: str
    from_date: date
    to_date: date
    fill_config: BacktestFillConfig
    total_trades: int = 0
    short_trades: int = 0
    long_trades: int = 0
    realized_pnl: float = 0.0      # gross, before charges
    total_charges: float = 0.0
    net_pnl: float = 0.0           # realized_pnl - total_charges
    win_rate: float = 0.0          # winning_trades / total_trades
    max_drawdown: float = 0.0
    warnings: list[str] = field(default_factory=list)
