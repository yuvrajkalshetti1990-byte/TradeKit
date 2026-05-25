"""
Fyers adapter skeletons — NOT wired into the current runtime.

Current data path (unchanged):
  strategy_runner._start_ws()   → fyers_model.create_ws_socket() + _ws.subscribe()
  strategy_runner._tick_update() → fyers_model.fetch_quotes(symbols, use_cache=False)
  strategy_runner._tick_loop()   → _ltp_cache / _ltt_cache / _vol_cache
  data_engine.fetch_strike_candles() → fyers_model.fetch_symbol_history()

Phase 2 migration: wrap _start_ws() and fetch_quotes() calls behind
FyersMarketDataAdapter — prove main table live feed unchanged before merging.

Phase 3 migration: wrap fetch_symbol_history() calls behind
FyersHistoricalDataAdapter — prove strategy boot unchanged before merging.

Symbol resolution (Fyers-specific, NOT in this adapter):
  data_engine.build_fyers_symbol() handles weekly/monthly compact format.
  That logic stays in data_engine until a SymbolResolver contract is defined
  and proven equivalent (separate future task).
"""

from __future__ import annotations

from datetime import date, datetime

from app.adapters.interfaces import HistoricalDataAdapter, MarketDataAdapter
from app.adapters.models import (
    AdapterHealth,
    Candle,
    DataQualityReport,
    Quote,
    SubscriptionResult,
)


class FyersMarketDataAdapter(MarketDataAdapter):
    """
    Skeleton mapping fyers_model → MarketDataAdapter contract.

    NOT instantiated anywhere in the current runtime.
    self.broker_adapter in strategy_runner is assigned from the legacy
    broker_adapters.get_broker_adapter() and is also never called.
    """

    async def get_quote(self, symbol: str) -> Quote:
        # Phase 2: from app.models.fyers_model import fetch_quotes
        # response = fetch_quotes([symbol], use_cache=False)
        # d = response["d"][0]["v"]
        # return Quote(symbol=symbol, ltp=d["lp"], volume=d["volume"], ...)
        raise NotImplementedError("Phase 2")

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        # Phase 2: fetch_quotes(symbols, use_cache=False) → normalise each "d" entry
        raise NotImplementedError("Phase 2")

    def subscribe(self, symbols: list[str]) -> SubscriptionResult:
        # Phase 2: fyers_model.create_ws_socket(token, on_message, on_error, litemode=False)
        #          _ws.subscribe(symbols, data_type="SymbolUpdate")
        raise NotImplementedError("Phase 2")

    def unsubscribe(self, symbols: list[str]) -> SubscriptionResult:
        # Phase 2: fyers_model.close_ws_socket()
        raise NotImplementedError("Phase 2")

    def get_ltp(self, symbol: str) -> float | None:
        # Phase 2: delegate to caller's _ltp_cache dict (owned by strategy_runner)
        # The cache stays in strategy_runner — adapter is a call-through, not cache owner.
        raise NotImplementedError("Phase 2")

    async def health_check(self) -> AdapterHealth:
        # Phase 2: await fyers_model.validate_token()
        # connected = bool(fyers_model._access_token)
        # authenticated = validate_token() result
        raise NotImplementedError("Phase 2")


class FyersHistoricalDataAdapter(HistoricalDataAdapter):
    """
    Skeleton mapping fyers_model.fetch_symbol_history → HistoricalDataAdapter.

    NOT instantiated anywhere in the current runtime.

    Important invariants to preserve during Phase 3 wiring:
    - _history_semaphore (Semaphore(1)) must remain — prevents Fyers 429s.
    - 429 retry: up to 3× with 1s wait (FYERS_429_RETRY / FYERS_429_EXHAUSTED).
    - 0.3s post-request sleep inside semaphore (api_time + 0.3s hold).
    - Off-grid candle filtering stays in data_engine._reject_off_grid() — adapter
      returns raw bars; caller filters grid.
    """

    async def get_candles(
        self,
        symbol: str,
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> list[Candle]:
        # Phase 3:
        # raw = await fyers_model.fetch_symbol_history(
        #     symbol=symbol,
        #     resolution=str(timeframe_minutes),
        #     range_from=from_time.strftime("%Y-%m-%d"),
        #     range_to=to_time.strftime("%Y-%m-%d"),
        # )
        # return [Candle(symbol=symbol, timestamp=..., open=c["open"], ...) for c in raw]
        raise NotImplementedError("Phase 3")

    async def get_trading_days(self, index: str, from_date: date, to_date: date) -> list[date]:
        # Phase 5: requires NSE holiday calendar (not available via Fyers API directly)
        raise NotImplementedError("Phase 5: NSE holiday calendar not yet integrated")

    async def validate_data_availability(
        self,
        symbols: list[str],
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> DataQualityReport:
        # Phase 5: probe each symbol, check bar count vs expected
        raise NotImplementedError("Phase 5")
