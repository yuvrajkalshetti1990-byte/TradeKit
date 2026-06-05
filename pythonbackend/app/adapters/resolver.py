"""
BA-2 — Read-only instrument resolvers.

Resolves a broker-neutral CanonicalInstrument into a per-broker symbol reference
(BrokerInstrumentRef) for a given role (MARKET_DATA / HISTORICAL_DATA / EXECUTION).

Implemented:
  - FyersInstrumentResolver — reuses the existing pure symbol builder
    (data_engine.build_fyers_symbol), which makes NO network call. FYERS uses the
    same symbol for data and execution, so data_symbol == execution_symbol.

Stubbed (clearly NOT_IMPLEMENTED — they raise, never silently return a bad symbol):
  - ZerodhaInstrumentResolver
  - DhanInstrumentResolver

Hard rules:
  - This module does NOT call any broker order/quote API.
  - It is NOT imported by any production runtime.
  - A FYERS symbol is never emitted under a Zerodha/DHAN ref — those raise.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.adapters.instruments import (
    Broker,
    BrokerInstrumentRef,
    CanonicalInstrument,
    InstrumentRole,
    Segment,
)

# Sentinel code surfaced for unimplemented broker symbol resolution.
BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED = "BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED"

# Index → exchange (canonical, broker-neutral).
_INDEX_EXCHANGE = {
    "NIFTY": "NSE",
    "BANKNIFTY": "NSE",
    "SENSEX": "BSE",
}


class BrokerSymbolResolutionNotImplemented(NotImplementedError):
    """Raised when a broker's symbol resolution is not implemented yet.

    Carries a machine-readable `.code` so callers/tests can assert on it without
    string parsing.
    """

    code = BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED

    def __init__(self, broker: str, role: str):
        self.broker = broker
        self.role = role
        super().__init__(f"{BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED}: {broker}/{role}")


def _role_value(role: str | InstrumentRole) -> str:
    return role.value if isinstance(role, InstrumentRole) else str(role)


def _normalize_expiry(expiry: Any) -> date:
    if isinstance(expiry, date):
        return expiry
    return date.fromisoformat(str(expiry))


# ── FYERS ───────────────────────────────────────────────────────────────────
class FyersInstrumentResolver:
    """FYERS resolver. Implements to_canonical + resolve_for_broker.

    Reuses data_engine.build_fyers_symbol (pure string builder, no I/O). The
    import is lazy/local so importing this module pulls in no heavy runtime.
    """

    broker = Broker.FYERS.value

    def to_canonical(
        self,
        *,
        underlying: str,
        strike: int | float,
        option_type: str,
        expiry: Any,
        exchange: str | None = None,
    ) -> CanonicalInstrument:
        underlying = underlying.upper()
        exch = exchange or _INDEX_EXCHANGE.get(underlying, "NSE")
        return CanonicalInstrument(
            exchange=exch,
            underlying=underlying,
            segment=Segment.OPTIDX.value,
            expiry=_normalize_expiry(expiry),
            strike=strike,
            option_type=option_type.upper(),
            lot_size=None,
            tick_size=None,
        )

    def resolve_for_broker(
        self,
        canonical: CanonicalInstrument,
        broker: str,
        role: str | InstrumentRole,
    ) -> BrokerInstrumentRef:
        if broker != self.broker:
            raise ValueError(
                f"FyersInstrumentResolver cannot resolve for broker '{broker}'."
            )
        # Lazy import — keeps this module free of runtime coupling at import time.
        from app.strategy.data_engine import build_fyers_symbol

        symbol = build_fyers_symbol(
            index_name=canonical.underlying,
            strike_price=canonical.strike,
            opt_type=canonical.option_type,
            expiry_yy=canonical.expiry.year,
            expiry_mm=canonical.expiry.month,
            expiry_dd=canonical.expiry.day,
        )
        # FYERS uses the same symbol for market data, history, and (future) execution.
        return BrokerInstrumentRef(
            broker=self.broker,
            canonical=canonical,
            data_symbol=symbol,
            execution_symbol=symbol,
            instrument_token=None,
            security_id=None,
            exchange_segment=canonical.exchange,
            tradingsymbol=None,
        )


# ── Zerodha (stub) ──────────────────────────────────────────────────────────
class ZerodhaInstrumentResolver:
    """Zerodha resolver (LIVE-2) — read-only, master-backed.

    Resolves a canonical contract to Zerodha's executable identity
    (tradingsymbol + instrument_token + lot/tick) using the LOCAL Kite
    instruments dump via app.adapters.zerodha_resolver. Makes NO network call and
    NEVER places/cancels/queries a live order. Raises ZerodhaResolutionError with
    a clear `.code` when the master is missing/corrupt or the contract is
    not-found/ambiguous — it never returns a guessed symbol.
    """

    broker = Broker.ZERODHA.value

    def to_canonical(self, **kwargs: Any) -> CanonicalInstrument:
        # Canonical identity is broker-neutral; reuse the FYERS construction path.
        return FyersInstrumentResolver().to_canonical(**kwargs)

    def resolve_for_broker(
        self,
        canonical: CanonicalInstrument,
        broker: str,
        role: str | InstrumentRole,
    ) -> BrokerInstrumentRef:
        if broker != self.broker:
            raise ValueError(
                f"ZerodhaInstrumentResolver cannot resolve for broker '{broker}'."
            )
        # Lazy import keeps this module import-light and runtime-decoupled.
        from app.adapters.zerodha_resolver import resolve_zerodha_instrument

        return resolve_zerodha_instrument(canonical)


# ── DHAN (stub) ─────────────────────────────────────────────────────────────
class DhanInstrumentResolver:
    """DHAN resolver — NOT IMPLEMENTED.

    DHAN identifies instruments by security_id + exchange_segment from its scrip
    master (future phase). Raises until implemented.
    """

    broker = Broker.DHAN.value

    def to_canonical(self, **kwargs: Any) -> CanonicalInstrument:
        return FyersInstrumentResolver().to_canonical(**kwargs)

    def resolve_for_broker(
        self,
        canonical: CanonicalInstrument,
        broker: str,
        role: str | InstrumentRole,
    ) -> BrokerInstrumentRef:
        raise BrokerSymbolResolutionNotImplemented(self.broker, _role_value(role))


# ── Factory ─────────────────────────────────────────────────────────────────
_RESOLVERS = {
    Broker.FYERS.value: FyersInstrumentResolver,
    Broker.ZERODHA.value: ZerodhaInstrumentResolver,
    Broker.DHAN.value: DhanInstrumentResolver,
}


def get_resolver(broker: str):
    """Return a resolver instance for a broker. Raises ValueError for unknown brokers.

    Note: returning a resolver does NOT resolve or place anything — Zerodha/DHAN
    resolvers raise BrokerSymbolResolutionNotImplemented on resolve_for_broker().
    """
    cls = _RESOLVERS.get(broker)
    if cls is None:
        raise ValueError(f"Unknown broker: {broker}")
    return cls()
