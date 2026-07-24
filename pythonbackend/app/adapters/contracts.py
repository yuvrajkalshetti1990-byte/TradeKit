"""
BA-2 — Broker-neutral adapter contracts (Protocols) + transport models.

This module defines the *shape* of the four adapter families needed for a
multi-broker future:

  1. MarketDataAdapter            — live quotes / ticks
  2. HistoricalDataAdapter        — candles
  3. ExecutionAdapter             — orders / positions / fills  (DEFINED, NOT implemented)
  4. PositionReconciliationAdapter — DB vs broker reconciliation (DEFINED, NOT implemented)

CONTRACT/SPEC ONLY. Critical guarantees for BA-2:
  - These are `typing.Protocol` interfaces + frozen dataclasses. No method has a
    live implementation. There is NO concrete adapter here.
  - Nothing in this module imports a broker SDK or calls place_order / any order API.
  - No production runtime imports this module.

Naming note: the legacy execution-only layer in app/adapters/models.py and
interfaces.py already defines OrderRequest/OrderResult/Fill for the PAPER path.
The BA-2 models below live in THIS module's namespace and are intentionally
separate (broker-neutral, canonical-instrument-based). They do not replace or
modify the legacy types. See docs/broker_adapter_contracts.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from app.adapters.instruments import (
    BrokerInstrumentRef,
    CanonicalInstrument,
    InstrumentRole,
)


# ── Enums ───────────────────────────────────────────────────────────────────
class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"        # stop-loss limit
    SL_M = "SL-M"    # stop-loss market


class ProductType(str, Enum):
    INTRADAY = "INTRADAY"   # MIS
    MARGIN = "MARGIN"       # NRML
    DELIVERY = "DELIVERY"   # CNC (not used for options, reserved)


class Validity(str, Enum):
    DAY = "DAY"
    IOC = "IOC"


class OrderSource(str, Enum):
    """Which subsystem originated the order — keeps strategy/QTP/manual isolated."""
    STRATEGY = "STRATEGY"
    QTP = "QTP"
    MANUAL = "MANUAL"


class OrderState(str, Enum):
    CREATED = "CREATED"      # LIVE-1 lifecycle: intent persisted, not yet submitted
    PENDING = "PENDING"
    OPEN = "OPEN"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"
    DRY_RUN_ACCEPTED = "DRY_RUN_ACCEPTED"  # LIVE-4: payload built, NOT sent to broker


class HealthStatus(str, Enum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    DISCONNECTED = "DISCONNECTED"
    UNKNOWN = "UNKNOWN"


# ── Market-data models ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class Quote:
    """A point-in-time snapshot quote for one canonical instrument."""
    instrument: CanonicalInstrument
    ltp: float
    bid: float | None = None
    ask: float | None = None
    volume: int | None = None
    oi: int | None = None
    last_traded_time: datetime | None = None
    received_at: datetime | None = None


@dataclass(frozen=True)
class Tick:
    """A streamed tick (subset of Quote, optimised for WS push)."""
    instrument: CanonicalInstrument
    ltp: float
    volume_traded_today: int | None = None
    last_traded_time: datetime | None = None
    received_at: datetime | None = None


@dataclass(frozen=True)
class MarketDataHealth:
    status: str = HealthStatus.UNKNOWN.value
    connected: bool = False
    subscribed_count: int = 0
    last_tick_at: datetime | None = None
    last_error: str | None = None


# ── Historical model ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Candle:
    instrument: CanonicalInstrument
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None = None
    oi: int | None = None


# ── Execution models ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class OrderRequest:
    """A broker-neutral order intent. Carries BOTH the canonical identity and the
    resolved broker reference so the execution layer never re-derives symbols.

    Defining this model does NOT enable order placement — no adapter consumes it
    in BA-2.
    """
    canonical: CanonicalInstrument
    broker_ref: BrokerInstrumentRef
    side: str                              # OrderSide
    quantity: int                          # in units (lots * lot_size resolved by caller)
    order_type: str = OrderType.MARKET.value
    product_type: str = ProductType.INTRADAY.value
    validity: str = Validity.DAY.value
    limit_price: float | None = None
    trigger_price: float | None = None     # for SL / SL-M
    source: str = OrderSource.MANUAL.value  # STRATEGY / QTP / MANUAL
    execution_account_id: str | None = None  # broker account registry id (BA-1)
    client_order_id: str | None = None       # idempotency / correlation id
    correlation_id: str | None = None
    tag: str | None = None
    # Project B (B1, observational): logical strategy side (SHORT|LONG) this order
    # leg belongs to, sourced from the trade's direction. Carried write-path only —
    # reconciliation does not read it yet (stays account-scoped). No behavior change.
    strategy_side: str | None = None


@dataclass(frozen=True)
class OrderResult:
    accepted: bool
    broker_order_id: str | None = None
    client_order_id: str | None = None
    state: str = OrderState.UNKNOWN.value
    message: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OrderStatus:
    broker_order_id: str
    state: str                             # OrderState
    filled_quantity: int = 0
    pending_quantity: int = 0
    average_price: float | None = None
    side: str | None = None
    instrument: CanonicalInstrument | None = None
    message: str | None = None
    updated_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BrokerFill:
    """An actual broker trade/fill record (trade book entry)."""
    broker_order_id: str
    broker_trade_id: str
    instrument: CanonicalInstrument
    side: str
    quantity: int
    price: float
    filled_at: datetime | None = None
    source: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BrokerPosition:
    """A net position as reported by the broker."""
    instrument: CanonicalInstrument
    net_quantity: int
    average_price: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    product_type: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


# ── Reconciliation models ───────────────────────────────────────────────────
@dataclass(frozen=True)
class ReconciliationMismatch:
    instrument: CanonicalInstrument | None
    kind: str                  # e.g. "QTY_MISMATCH", "MISSING_IN_DB", "MISSING_AT_BROKER"
    db_value: Any = None
    broker_value: Any = None
    detail: str | None = None


@dataclass(frozen=True)
class ReconciliationReport:
    matched: bool
    mismatches: list[ReconciliationMismatch] = field(default_factory=list)
    checked_at: datetime | None = None
    summary: str | None = None


# ── Adapter Protocols ───────────────────────────────────────────────────────
@runtime_checkable
class InstrumentResolver(Protocol):
    """Resolves canonical identity <-> per-broker symbol references."""

    def to_canonical(
        self,
        *,
        underlying: str,
        strike: int | float,
        option_type: str,
        expiry: Any,
        exchange: str | None = ...,
    ) -> CanonicalInstrument: ...

    def resolve_for_broker(
        self,
        canonical: CanonicalInstrument,
        broker: str,
        role: str | InstrumentRole,
    ) -> BrokerInstrumentRef: ...


@runtime_checkable
class MarketDataAdapter(Protocol):
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def subscribe(self, instruments: list[CanonicalInstrument]) -> None: ...
    async def unsubscribe(self, instruments: list[CanonicalInstrument]) -> None: ...
    async def get_quote(self, instrument: CanonicalInstrument) -> Quote: ...
    async def get_quotes(
        self, instruments: list[CanonicalInstrument]
    ) -> dict[str, Quote]: ...
    def health(self) -> MarketDataHealth: ...


@runtime_checkable
class HistoricalDataAdapter(Protocol):
    async def get_candles(
        self,
        instrument: CanonicalInstrument,
        start: datetime,
        end: datetime,
        timeframe: str,
    ) -> list[Candle]: ...


@runtime_checkable
class ExecutionAdapter(Protocol):
    """Order execution contract. DEFINED ONLY — no live implementation in BA-2.

    A concrete ExecutionAdapter MUST NOT be created or called until the LIVE
    execution gate is met (see docs/broker_adapter_contracts.md). PAPER fills
    continue to flow through the existing PaperExecutionAdapter, unchanged.
    """
    async def place_order(self, request: OrderRequest) -> OrderResult: ...
    async def cancel_order(self, broker_order_id: str) -> OrderResult: ...
    async def get_order_status(self, broker_order_id: str) -> OrderStatus: ...
    async def get_positions(self) -> list[BrokerPosition]: ...
    async def get_trades(self) -> list[BrokerFill]: ...


@runtime_checkable
class PositionReconciliationAdapter(Protocol):
    """Reconciles DB positions vs broker positions/orders on LIVE restart.

    DEFINED ONLY — no runtime reconciliation in BA-2.
    """
    async def reconcile(
        self,
        db_positions: list[Any],
        broker_positions: list[BrokerPosition],
        broker_orders: list[OrderStatus],
    ) -> ReconciliationReport: ...
