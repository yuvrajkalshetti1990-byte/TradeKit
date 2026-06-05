"""
BA-2 — Canonical instrument identity (broker-neutral).

This module defines the economic identity of a tradable contract, independent of
ANY broker's symbol scheme, plus a per-broker symbol-mapping reference.

Why two models:
  - CanonicalInstrument  → "what the contract IS" (NIFTY 2026-06-09 23300 CE).
                           Contains NO broker symbols. Same object regardless of
                           which broker provides data or executes the order.
  - BrokerInstrumentRef  → "how a specific broker names that contract" for a role
                           (data vs execution). FYERS data symbol != Zerodha
                           tradingsymbol/token != DHAN security id.

CONTRACT/SPEC ONLY. No runtime imports this module yet. No broker SDK is imported.
No order is placed anywhere here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from enum import Enum
from typing import Any


# ── Enums (broker-neutral) ──────────────────────────────────────────────────
class Broker(str, Enum):
    FYERS = "FYERS"
    DHAN = "DHAN"
    ZERODHA = "ZERODHA"


class InstrumentRole(str, Enum):
    """Which role a broker symbol is being resolved for.

    Market data and execution are deliberately separate roles — the same
    contract may use a different symbol per broker per role.
    """
    MARKET_DATA = "MARKET_DATA"
    HISTORICAL_DATA = "HISTORICAL_DATA"
    EXECUTION = "EXECUTION"


class OptionType(str, Enum):
    CE = "CE"
    PE = "PE"


class Segment(str, Enum):
    OPTIDX = "OPTIDX"   # index options (the only segment used today)
    OPTSTK = "OPTSTK"   # reserved for future stock options
    FUTIDX = "FUTIDX"   # reserved for future index futures


# ── Canonical instrument ────────────────────────────────────────────────────
@dataclass(frozen=True)
class CanonicalInstrument:
    """Broker-neutral economic identity of a contract.

    MUST NOT contain any FYERS/Zerodha/DHAN symbol string. It represents the
    contract, not how any broker spells it.
    """
    exchange: str            # "NSE" | "BSE"
    underlying: str          # "NIFTY" | "BANKNIFTY" | "SENSEX"
    segment: str             # Segment value, e.g. "OPTIDX"
    expiry: date             # contract expiry date
    strike: int | float      # strike price
    option_type: str         # OptionType value: "CE" | "PE"
    lot_size: int | None = None
    tick_size: float | None = None

    def key(self) -> str:
        """Stable, human-readable identity key. Used as a dict key in adapters."""
        strike = int(self.strike) if float(self.strike).is_integer() else self.strike
        return (
            f"{self.exchange}:{self.underlying}:{self.segment}:"
            f"{self.expiry.isoformat()}:{strike}:{self.option_type}"
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["expiry"] = self.expiry.isoformat()
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CanonicalInstrument":
        exp = data["expiry"]
        exp_date = exp if isinstance(exp, date) else date.fromisoformat(str(exp))
        return cls(
            exchange=data["exchange"],
            underlying=data["underlying"],
            segment=data["segment"],
            expiry=exp_date,
            strike=data["strike"],
            option_type=data["option_type"],
            lot_size=data.get("lot_size"),
            tick_size=data.get("tick_size"),
        )

    def __str__(self) -> str:  # e.g. "NIFTY 2026-06-09 23300 CE"
        strike = int(self.strike) if float(self.strike).is_integer() else self.strike
        return f"{self.underlying} {self.expiry.isoformat()} {strike} {self.option_type}"


# ── Broker symbol mapping ───────────────────────────────────────────────────
@dataclass(frozen=True)
class BrokerInstrumentRef:
    """How a specific broker names a CanonicalInstrument.

    Different brokers populate different fields:
      - FYERS    → data_symbol / execution_symbol (same string, e.g. NSE:NIFTY2660923300CE)
      - ZERODHA  → tradingsymbol + instrument_token + exchange_segment
      - DHAN     → security_id + exchange_segment

    A FYERS symbol must NEVER be passed to a Zerodha order API — callers resolve
    per broker per role via the resolver, then read the field the broker needs.
    """
    broker: str                          # Broker value
    canonical: CanonicalInstrument
    data_symbol: str | None = None       # FYERS/DHAN market+history symbol
    execution_symbol: str | None = None  # symbol used on the order API
    instrument_token: str | None = None  # Zerodha numeric token (as str)
    security_id: str | None = None       # DHAN security id
    exchange_segment: str | None = None  # broker-specific segment code
    tradingsymbol: str | None = None     # Zerodha tradingsymbol
    # Per-broker contract specs (LIVE-2) — populated when the broker master has
    # them (e.g. Zerodha instruments dump). Additive/optional; None when unknown.
    lot_size: int | None = None
    tick_size: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "broker": self.broker,
            "canonical": self.canonical.to_dict(),
            "data_symbol": self.data_symbol,
            "execution_symbol": self.execution_symbol,
            "instrument_token": self.instrument_token,
            "security_id": self.security_id,
            "exchange_segment": self.exchange_segment,
            "tradingsymbol": self.tradingsymbol,
            "lot_size": self.lot_size,
            "tick_size": self.tick_size,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BrokerInstrumentRef":
        return cls(
            broker=data["broker"],
            canonical=CanonicalInstrument.from_dict(data["canonical"]),
            data_symbol=data.get("data_symbol"),
            execution_symbol=data.get("execution_symbol"),
            instrument_token=data.get("instrument_token"),
            security_id=data.get("security_id"),
            exchange_segment=data.get("exchange_segment"),
            tradingsymbol=data.get("tradingsymbol"),
            lot_size=data.get("lot_size"),
            tick_size=data.get("tick_size"),
        )
