"""
Fyers adapter implementations — Phase 2: FyersMarketDataAdapter wired.

Phase 2 wiring (this file):
  FyersMarketDataAdapter.subscribe()    → wraps fyers_model.create_ws_socket() + ws.connect() + ws.subscribe()
  FyersMarketDataAdapter.unsubscribe()  → wraps fyers_model.close_ws_socket()
  FyersMarketDataAdapter.get_quotes()   → wraps fyers_model.fetch_quotes(symbols, use_cache=False)
  FyersMarketDataAdapter.health_check() → reads fyers_model module state (no live network call)

WS lifecycle ownership (Phase 2 explicit note):
  The WS callbacks (_on_ws_message, _on_ws_error) are runner-owned closures that capture
  strategy_runner._safe_enqueue and _ws_last_error. They are injected via set_callbacks()
  before subscribe() is called. The runner still owns:
    - _ltp_cache / _ltt_cache / _vol_cache (cache write happens in _tick_loop)
    - _tick_queue (WS → asyncio bridge)
    - _ws_last_connect_at / _ws_last_disconnect_at (set in _start_ws / _stop_ws)
    - _ws (FyersDataSocket handle — set from adapter.ws_handle after subscribe)
  The adapter does NOT duplicate any of the above. See BROKER_DATA_ADAPTER_CONTRACT.md §Phase 2.

Phase 3 (not yet wired):
  FyersHistoricalDataAdapter.get_candles() → fyers_model.fetch_symbol_history()
  Invariants: _history_semaphore, 429 retry, off-grid filtering all stay in data_engine.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.adapters.interfaces import HistoricalDataAdapter, MarketDataAdapter
from app.services import raw_capture as _raw_capture
from app.adapters.models import (
    AdapterHealth,
    Candle,
    DataQualityReport,
    Quote,
    SubscriptionResult,
)

_IST = ZoneInfo("Asia/Kolkata")


class FyersMarketDataAdapter(MarketDataAdapter):
    """
    Thin wrapper over fyers_model live-quote functions.

    Phase 2 boundary rule:
      - adapter owns: WS socket creation, REST quote call wrapping, health state reading
      - runner owns: callbacks, tick queue, LTP/LTT/VOL caches, WS timestamps

    Instantiated once per StrategyRunner in __init__. Callbacks are injected via
    set_callbacks() in _start_ws() before subscribe() is called.
    """

    def __init__(self) -> None:
        self._ws_handle: Any = None   # FyersDataSocket instance; set by subscribe()
        self._on_message: Callable | None = None
        self._on_error: Callable | None = None

    def set_callbacks(self, on_message: Callable, on_error: Callable) -> None:
        """Inject runner-owned WS callbacks before calling subscribe().

        These must be closures created in strategy_runner._start_ws() — they
        capture the runner's _safe_enqueue and _ws_last_error attributes.
        Do NOT pass generic lambdas here; the closures must reference runner state.
        """
        self._on_message = on_message
        self._on_error = on_error

    @property
    def ws_handle(self) -> Any:
        """Return the live FyersDataSocket instance (None before subscribe() or after unsubscribe())."""
        return self._ws_handle

    # ------------------------------------------------------------------
    # MarketDataAdapter — live quote methods
    # ------------------------------------------------------------------

    async def get_quote(self, symbol: str) -> Quote:
        """Fetch a single live quote via Fyers REST (cache bypassed)."""
        quotes = await self.get_quotes([symbol])
        return quotes.get(symbol, Quote(symbol=symbol, ltp=0.0, reliable=False, source="FYERS"))

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Fetch live quotes for multiple symbols via Fyers REST (use_cache=False).

        Returns Quote(reliable=False) for any symbol that is missing or errors.
        Does not raise — degraded quotes are returned instead.
        """
        from app.models.fyers_model import fetch_quotes

        result: dict[str, Quote] = {}
        if not symbols:
            return result

        response = fetch_quotes(symbols, use_cache=False)
        if not response or response.get("s") != "ok":
            return {s: Quote(symbol=s, ltp=0.0, reliable=False, source="FYERS") for s in symbols}

        for entry in response.get("d", []):
            sym = entry.get("n", "") if isinstance(entry, dict) else ""
            if not sym:
                continue
            v = entry.get("v", {}) if isinstance(entry, dict) else {}
            ltp = float(v.get("lp", 0) or 0)
            # Fyers REST quotes use "volume" for total session volume
            vol = int(v.get("volume", 0) or v.get("vol_traded_today", 0) or 0)
            ltt = int(v.get("last_traded_time", 0) or 0)
            ts = datetime.fromtimestamp(ltt, tz=_IST) if ltt > 0 else None
            result[sym] = Quote(
                symbol=sym,
                ltp=ltp,
                volume=vol,
                timestamp=ts,
                source="FYERS",
                reliable=ltp > 0,
            )

        # Symbols not present in the response → unreliable
        for s in symbols:
            if s not in result:
                result[s] = Quote(symbol=s, ltp=0.0, reliable=False, source="FYERS")

        return result

    def subscribe(self, symbols: list[str]) -> SubscriptionResult:
        """Create (or reuse) the Fyers WS socket and subscribe to symbols.

        Requires set_callbacks() to have been called first with runner-owned closures.
        Stores the socket handle in self._ws_handle — caller (strategy_runner) reads it
        back via the ws_handle property and stores it in self._ws.

        WS lifecycle (connect, reconnect, close) remains runner-supervised:
          - connect() and subscribe() are called here
          - close is via unsubscribe()
          - _ws_last_connect_at / _ws_last_disconnect_at are set by the runner, not here
        """
        from app.models.fyers_model import create_ws_socket, _access_token

        if not _access_token:
            return SubscriptionResult(rejected=list(symbols), errors=["NO_ACCESS_TOKEN"])
        if self._on_message is None or self._on_error is None:
            return SubscriptionResult(rejected=list(symbols), errors=["CALLBACKS_NOT_CONFIGURED"])

        ws = create_ws_socket(_access_token, _raw_capture.wrap_ws_on_message(self._on_message), self._on_error, litemode=False)
        ws.connect()
        ws.subscribe(symbols, data_type="SymbolUpdate")
        self._ws_handle = ws
        return SubscriptionResult(accepted=list(symbols))

    def unsubscribe(self, symbols: list[str]) -> SubscriptionResult:
        """Close the active Fyers WS connection.

        Delegates to fyers_model.close_ws_socket() which also clears the SDK singleton.
        Clears self._ws_handle; caller (strategy_runner) clears its self._ws separately.
        """
        from app.models.fyers_model import close_ws_socket

        close_ws_socket()
        self._ws_handle = None
        return SubscriptionResult(accepted=list(symbols))

    def get_ltp(self, symbol: str) -> float | None:
        # LTP cache (_ltp_cache) is runner-owned and written by _tick_loop.
        # Adapter does not duplicate the cache — caller reads runner._ltp_cache directly.
        # Phase 2 explicit hold: moving cache ownership to adapter is Phase 3+ work.
        raise NotImplementedError(
            "get_ltp() not implemented in Phase 2: _ltp_cache is runner-owned. "
            "Read StrategyRunner._ltp_cache directly."
        )

    async def health_check(self) -> AdapterHealth:
        """Return adapter health from fyers_model module state.

        Reads module-level variables only — no live network call, no validate_token().
        Token validity is inferred from _last_validated_at (set by validate_token in auth flow).
        """
        import app.models.fyers_model as fm

        connected = fm._access_token is not None
        authenticated = (
            connected
            and fm._last_validation_error is None
            and fm._last_validated_at is not None
        )
        errors: list[str] = []
        if fm._last_validation_error:
            errors.append(fm._last_validation_error)

        return AdapterHealth(
            connected=connected,
            authenticated=authenticated,
            last_event_at=fm._last_validated_at,
            errors=errors,
            mode="PAPER",
        )


class FyersHistoricalDataAdapter(HistoricalDataAdapter):
    """
    Phase 3 implementation: wraps fyers_model.fetch_symbol_history() behind the adapter boundary.

    Phase 3 boundary rule:
      - adapter owns: parameter forwarding to fyers_model.fetch_symbol_history()
      - fyers_model owns: _history_semaphore (Semaphore(1)), 429 retry (×3, 1s wait),
        30s response cache, health counters (_history_last_fetch_at,
        _history_last_success_at, _history_last_error, _history_429_count_today,
        _history_429_exhausted_count_today)
      - data_engine owns: off-grid filtering (_reject_off_grid), straddle alignment,
        candle DB persistence, StrikeCandleSet construction
      - market_data_health_routes reads fm._ counters directly — unchanged by Phase 3

    fetch_raw_candles() is the Phase 3 wiring point used by data_engine.fetch_strike_candles().
    get_candles() implements the ABC contract (list[Candle]) for future adapter consumers.
    """

    async def fetch_raw_candles(
        self,
        symbol: str,
        resolution: str,
        range_from: str,
        range_to: str,
    ) -> list[dict]:
        """Thin delegation to fyers_model.fetch_symbol_history().

        Returns list[dict] in the exact format data_engine consumes:
          {"date": ISO str, "open": float, "high": float, "low": float,
           "close": float, "volume": int}

        Semaphore, retry, cache, and health counters are all inside
        fetch_symbol_history() — this call is a zero-overhead pass-through.
        Phase 3 wiring point: data_engine.fetch_strike_candles() calls this
        instead of importing and calling fyers_model directly.
        """
        from app.models.fyers_model import fetch_symbol_history
        return await fetch_symbol_history(symbol, resolution, range_from, range_to)

    async def get_candles(
        self,
        symbol: str,
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> list[Candle]:
        """ABC implementation — delegates via fetch_raw_candles, converts to Candle objects.

        Off-grid filtering is NOT done here — data_engine._reject_off_grid() filters after.
        finalized=True for all returned bars (historical candles only).
        """
        _IST = ZoneInfo("Asia/Kolkata")
        raw = await self.fetch_raw_candles(
            symbol,
            str(timeframe_minutes),
            from_time.strftime("%Y-%m-%d"),
            to_time.strftime("%Y-%m-%d"),
        )
        result: list[Candle] = []
        for d in raw:
            try:
                ts_str = d.get("date", "")
                if not ts_str:
                    continue
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=_IST)
                result.append(Candle(
                    symbol=symbol,
                    timestamp=ts,
                    open=float(d.get("open", 0)),
                    high=float(d.get("high", 0)),
                    low=float(d.get("low", 0)),
                    close=float(d.get("close", 0)),
                    volume=int(d.get("volume", 0)),
                    source="FYERS",
                    finalized=True,
                ))
            except (ValueError, TypeError):
                continue
        return result

    async def get_trading_days(self, index: str, from_date: date, to_date: date) -> list[date]:
        # Phase 5: full NSE calendar integration
        raise NotImplementedError("Phase 5")

    async def validate_data_availability(
        self,
        symbols: list[str],
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> DataQualityReport:
        raise NotImplementedError("Phase 5")
