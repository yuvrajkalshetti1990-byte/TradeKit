"""
SymbolResolverAdapter skeleton — NOT wired into the current runtime.

Current symbol resolution path (unchanged):
  data_engine.build_fyers_symbol(index_name, strike_price, opt_type,
                                  expiry_yy, expiry_mm, expiry_dd)
  data_engine._is_monthly_expiry(year, month, day)

These are called from data_engine.fetch_strike_candles() and
strategy_runner._start_ws() via the strike-config loop.

FyersSymbolResolver is a future wrapper around build_fyers_symbol()
and _is_monthly_expiry(). It must NOT be wired into the runtime until
Phase 3 migration is approved and the following gate is met:

  Phase 3 gate: all resolved symbols must produce byte-identical output
  to the current build_fyers_symbol() for every configured strike, expiry,
  and index combination. Validate via a side-by-side comparison before wiring.

Critical rules preserved from data_engine (CLAUDE.md §5):
  Monthly expiry: last occurrence of that weekday in the month
    → symbol format: NSE:NIFTY26MAY23450CE
  Weekly expiry: any earlier occurrence of that weekday
    → symbol format: NSE:NIFTY2660523450CE
  MONTH_COMPACT map: {10: "O", 11: "N", 12: "D"}
  Index → exchange prefix:
    NIFTY    → NSE:NIFTY
    BANKNIFTY → NSE:BANKNIFTY
    SENSEX   → BSE:SENSEX
  Strike is truncated to int: int(strike_price)
"""

from __future__ import annotations

from datetime import date

from app.adapters.interfaces import SymbolResolverAdapter
from app.adapters.models import ExpiryType, ResolvedSymbol


class FyersSymbolResolver(SymbolResolverAdapter):
    """
    Wraps data_engine.build_fyers_symbol() and _is_monthly_expiry().

    NOT instantiated anywhere in the current runtime.

    Phase 3: replace direct calls to build_fyers_symbol() in data_engine
    and strategy_runner with this resolver. Prove output is byte-identical.
    """

    def resolve_option_symbol(
        self,
        index: str,
        strike_price: float,
        option_type: str,
        expiry_date: date,
    ) -> ResolvedSymbol:
        # Phase 3:
        # from app.strategy.data_engine import build_fyers_symbol
        # symbol = build_fyers_symbol(
        #     index_name=index,
        #     strike_price=strike_price,
        #     opt_type=option_type,
        #     expiry_yy=expiry_date.year,
        #     expiry_mm=expiry_date.month,
        #     expiry_dd=expiry_date.day,
        # )
        # expiry_type = self.get_expiry_type(expiry_date)
        # return ResolvedSymbol(
        #     broker_symbol=symbol,
        #     index=index,
        #     strike_price=strike_price,
        #     option_type=option_type,
        #     expiry_date=expiry_date,
        #     expiry_type=expiry_type,
        #     source="FyersSymbolResolver",
        #     validated=False,
        # )
        raise NotImplementedError("Phase 3")

    def get_expiry_type(self, expiry_date: date) -> str:
        # Phase 3:
        # from app.strategy.data_engine import _is_monthly_expiry
        # is_monthly = _is_monthly_expiry(expiry_date.year, expiry_date.month, expiry_date.day)
        # return ExpiryType.MONTHLY if is_monthly else ExpiryType.WEEKLY
        raise NotImplementedError("Phase 3")

    def validate_symbol(self, symbol: str) -> bool:
        # Phase 3: regex validation of Fyers symbol format
        # Pattern: (NSE|BSE):(NIFTY|BANKNIFTY|SENSEX)\d{2}([1-9OND]\d{2}|[A-Z]{3})\d{4,6}(CE|PE)
        # Full validation (REST probe) is separate and optional.
        raise NotImplementedError("Phase 3")

    async def list_available_expiries(
        self,
        index: str,
        from_date: date,
        to_date: date,
    ) -> list[date]:
        # Phase 5: requires Fyers option chain API or NSE holiday calendar
        # to enumerate all valid weekly/monthly expiry Thursdays.
        # For backtest: must resolve expired contracts (no longer listed).
        raise NotImplementedError("Phase 5")


class BacktestSymbolResolver(SymbolResolverAdapter):
    """
    Symbol resolver for backtest replay — can resolve expired contracts.

    In backtest, option symbols for historical dates may no longer be active.
    The resolver must build the symbol string from config alone (no live API call)
    and return validated=False (we cannot validate expired symbols at runtime).

    Phase 5: implement alongside BacktestExecutionAdapter.
    """

    def resolve_option_symbol(
        self,
        index: str,
        strike_price: float,
        option_type: str,
        expiry_date: date,
    ) -> ResolvedSymbol:
        # Phase 5: same logic as FyersSymbolResolver but validated=False always,
        # and no REST probe (expired symbols cannot be validated via live API).
        raise NotImplementedError("Phase 5")

    def get_expiry_type(self, expiry_date: date) -> str:
        # Phase 5: same as FyersSymbolResolver._is_monthly_expiry
        raise NotImplementedError("Phase 5")

    def validate_symbol(self, symbol: str) -> bool:
        # Phase 5: regex-only validation (no REST probe for expired symbols)
        raise NotImplementedError("Phase 5")

    async def list_available_expiries(
        self,
        index: str,
        from_date: date,
        to_date: date,
    ) -> list[date]:
        # Phase 5: enumerate NSE Thursday expiries in date range,
        # using calendar logic + NSE holiday list (offline calendar).
        raise NotImplementedError("Phase 5")
