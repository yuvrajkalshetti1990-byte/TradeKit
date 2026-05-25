"""
Adapter contracts — abstract base classes for all data and execution boundaries.

Six separate contracts (not one god-adapter):
  MarketDataAdapter             — live quotes, websocket, LTP cache
  HistoricalDataAdapter         — candle history, trading days, data quality
  SymbolResolverAdapter         — broker-specific symbol generation and validation
  ExecutionAdapter              — orders, fills, square-off
  PositionReconciliationAdapter — broker positions, margins, reconciliation
  FillModelAdapter              — backtest fill simulation and cost modelling

Rules:
- No Fyers-specific code here.
- No strategy-runner imports.
- Concrete implementations live in fyers_adapter.py, paper_adapter.py,
  symbol_resolver.py, cost_model.py.
- No runtime wiring until Phase 2+ migration is approved and gates are met.

Phase 1: definitions only — zero runtime wiring.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime

from app.adapters.models import (
    AdapterHealth,
    BacktestFillConfig,
    Candle,
    CancelResult,
    DataQualityReport,
    Fill,
    MarginSnapshot,
    OrderRequest,
    OrderResult,
    OrderStatus,
    BrokerPosition,
    Quote,
    ReconciliationReport,
    ResolvedSymbol,
    SubscriptionResult,
)


# ---------------------------------------------------------------------------
# MarketDataAdapter
# ---------------------------------------------------------------------------

class MarketDataAdapter(ABC):
    """
    Contract for live market data: quotes, websocket subscriptions, LTP.

    Allowed modes: PAPER, LIVE
    Not used in BACKTEST (historical adapter is used instead).

    Current Fyers mapping (NOT YET WIRED — Phase 2):
      get_quote / get_quotes  → fyers_model.fetch_quotes(symbols, use_cache=False)
      subscribe               → fyers_model.create_ws_socket() + _ws.subscribe(
                                    symbols, data_type="SymbolUpdate")
      unsubscribe             → fyers_model.close_ws_socket()
      get_ltp                 → strategy_runner._ltp_cache[symbol]
      health_check            → fyers_model.validate_token()

    Invariants for Phase 2 wiring:
      - use_cache=False is MANDATORY in the tick loop (5s cache would reduce 1Hz to 0.2Hz)
      - _ltp_cache ownership stays in strategy_runner — adapter is a call-through
      - WS subscription snapshot guard (vol_traded_today > 0) must be preserved
    """

    @abstractmethod
    async def get_quote(self, symbol: str) -> Quote:
        """
        Fetch a single live quote (no cache bypass implied, but fresh preferred).

        Returns Quote with reliable=False if:
          - symbol not found (do not raise — return degraded Quote)
          - WS disconnected
          - vol_traded_today == 0 (subscription snapshot, not a real market trade)

        Must not raise for missing symbol unless the adapter itself has a fatal error.
        Timeout expectation: < 2s for REST quote.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """
        Fetch live quotes for multiple symbols in a single call (no cache).

        Keys in result must match input symbols exactly.
        Missing symbols return Quote with reliable=False, not KeyError.
        Timeout expectation: < 3s for batch REST quote.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    def subscribe(self, symbols: list[str]) -> SubscriptionResult:
        """
        Subscribe to live price updates via websocket.

        SubscriptionResult.rejected must list any symbols the broker rejected
        (e.g. Fyers -300 Invalid symbol). Caller must log and skip rejected symbols.
        Must not raise if some symbols are rejected — partial subscription is valid.
        State mutation: yes (opens/updates WS connection).
        Allowed modes: PAPER, LIVE.
        """
        ...

    @abstractmethod
    def unsubscribe(self, symbols: list[str]) -> SubscriptionResult:
        """
        Unsubscribe from live price updates.

        State mutation: yes (closes or updates WS connection).
        """
        ...

    @abstractmethod
    def get_ltp(self, symbol: str) -> float | None:
        """
        Return the most recent LTP from the local tick cache.

        Returns None if no quote has been received yet for this symbol this bar.
        None means "no valid quote yet" — caller must not fall back to entry_price.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def health_check(self) -> AdapterHealth:
        """
        Check authentication and websocket connectivity.

        AdapterHealth.connected=False must not crash the caller — it is used
        for the /auth/status endpoint and stale-data banner only.
        Timeout expectation: < 5s (lightweight profile call).
        Idempotent: yes (read-only).
        """
        ...


# ---------------------------------------------------------------------------
# HistoricalDataAdapter
# ---------------------------------------------------------------------------

class HistoricalDataAdapter(ABC):
    """
    Contract for historical candle data, trading day calendars, and data quality.

    Allowed modes: PAPER (for warmup/backfill), BACKTEST, REPLAY_VALIDATION
    Not used in LIVE tick path.

    Current Fyers mapping (NOT YET WIRED — Phase 3):
      get_candles → fyers_model.fetch_symbol_history(symbol, resolution,
                    range_from, range_to)
                    Serialized via _history_semaphore (Semaphore(1)).
                    429 retry: up to 3× with 1s wait.
                    0.3s post-request sleep inside semaphore.
      get_trading_days        → NOT IMPLEMENTED (requires NSE holiday calendar)
      validate_data_availability → NOT IMPLEMENTED

    Invariants for Phase 3 wiring:
      - _history_semaphore must be preserved — it prevents Fyers 429s.
      - Off-grid candle filtering stays in data_engine._reject_off_grid().
        Adapter returns raw bars; caller filters grid anchored at 09:15 IST.
      - Candle.finalized=True for all historical bars.
        Forming (sub-timeframe) bars must be rejected by caller.
    """

    @abstractmethod
    async def get_candles(
        self,
        symbol: str,
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> list[Candle]:
        """
        Fetch OHLCV bars for symbol in [from_time, to_time] at given timeframe.

        Returned candles may include off-grid bars — caller must filter via
        data_engine._is_on_grid(ts_str, timeframe_minutes).
        Returns empty list on 429 exhaustion (logged as FYERS_429_EXHAUSTED).
        Does not raise on data gap — returns what is available.
        DataQualityReport is produced via validate_data_availability, not here.
        Timeout: controlled by _history_semaphore; each call may hold for api_time + 0.3s.
        Idempotent: yes (read-only, cached internally).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def get_trading_days(
        self,
        index: str,
        from_date: date,
        to_date: date,
    ) -> list[date]:
        """
        Return all trading days in [from_date, to_date] for the given index.

        Must exclude NSE holidays and weekends.
        Required before any 6-month backtest to build the replay calendar.
        Idempotent: yes.
        State mutation: no.
        """
        ...

    @abstractmethod
    async def validate_data_availability(
        self,
        symbols: list[str],
        from_time: datetime,
        to_time: datetime,
        timeframe_minutes: int,
    ) -> DataQualityReport:
        """
        Check that sufficient candle data exists for all symbols in the window.

        DataQualityReport.complete=False means backtest must not proceed for
        affected symbols.
        Idempotent: yes.
        State mutation: no.
        """
        ...


# ---------------------------------------------------------------------------
# SymbolResolverAdapter
# ---------------------------------------------------------------------------

class SymbolResolverAdapter(ABC):
    """
    Contract for broker-specific option symbol generation and validation.

    Separated from MarketDataAdapter because:
      - Symbol format is broker-specific (Fyers compact weekly vs month-name monthly)
      - Backtest needs to resolve expired symbols (not available via live quote APIs)
      - Zerodha has a different symbol format
      - Symbol validation (via broker API or regex) is independent of quote fetching

    Current Fyers mapping (NOT YET WIRED — Phase 3):
      resolve_option_symbol → data_engine.build_fyers_symbol() +
                              data_engine._is_monthly_expiry()
      validate_symbol       → NOT IMPLEMENTED (requires Fyers symbol master lookup)
      list_available_expiries → NOT IMPLEMENTED

    Critical Fyers rule (from CLAUDE.md §5):
      Monthly expiry (last weekday occurrence in month): NSE:NIFTY26MAY23450CE
      Weekly expiry (any earlier occurrence):            NSE:NIFTY2660523450CE
      MONTH_COMPACT map: {10: "O", 11: "N", 12: "D"}
      Do NOT assume compact weekly format for monthly expiry or Fyers returns -300.
    """

    @abstractmethod
    def resolve_option_symbol(
        self,
        index: str,       # "NIFTY" | "BANKNIFTY" | "SENSEX"
        strike_price: float,
        option_type: str, # "CE" | "PE"
        expiry_date: date,
    ) -> ResolvedSymbol:
        """
        Generate the broker-specific trading symbol for an option contract.

        Must correctly distinguish weekly vs monthly expiry.
        Returns ResolvedSymbol with validated=False until validate_symbol() confirms.
        Must not raise — return a ResolvedSymbol with broker_symbol="" on failure and
        log the error with sufficient context (index, strike, expiry).
        Idempotent: yes (pure function for Fyers).
        State mutation: no.
        """
        ...

    @abstractmethod
    def get_expiry_type(self, expiry_date: date) -> str:
        """
        Determine if expiry_date is a weekly (ExpiryType.WEEKLY) or
        monthly (ExpiryType.MONTHLY) expiry.

        For Fyers: monthly = last occurrence of that weekday in the month.
        Critical: this controls compact vs month-name format in the symbol.
        Idempotent: yes.
        State mutation: no.
        """
        ...

    @abstractmethod
    def validate_symbol(self, symbol: str) -> bool:
        """
        Validate that a symbol string is well-formed for this broker.

        For Fyers: regex check of exchange:root+expiry+strike+type format.
        Deeper validation (REST quote probe) is optional and expensive.
        Returns True if format is valid; False if format is wrong.
        Does not guarantee the instrument is currently tradeable.
        Idempotent: yes.
        State mutation: no.
        """
        ...

    @abstractmethod
    async def list_available_expiries(
        self,
        index: str,
        from_date: date,
        to_date: date,
    ) -> list[date]:
        """
        Return all valid option expiry dates in [from_date, to_date].

        Required for backtest replay to enumerate which weekly/monthly contracts
        were active on each trading day.
        For expired backtest contracts: must be able to resolve even if the
        instrument is no longer listed on the exchange.
        Idempotent: yes.
        State mutation: no.
        """
        ...


# ---------------------------------------------------------------------------
# ExecutionAdapter
# ---------------------------------------------------------------------------

class ExecutionAdapter(ABC):
    """
    Contract for order placement, square-off, fills, and cancellation.

    PAPER mode:
      - Must never call broker APIs.
      - Fills are synthetic (entry_price = strike.close at tick time).
      - Fill.fill_type = FillType.PAPER.
      - No order IDs, no partial fills, no reconciliation.
      - Current path: strategy_runner._execute_entry()/_execute_exit()/book_trade()

    LIVE mode:
      - Must reject ALL methods with LIVE_REQUIRES_BROKER_EXECUTION until:
          * broker auth complete
          * place_order() returns real broker order_id
          * fill confirmed before any DB mutation
          * get_order_status() polling available
          * partial-fill handling implemented
          * position reconciliation on restart implemented
      - Current production guard: strategy_runner.book_trade() checks
        execution_mode == "LIVE" → returns LIVE_BOOK_REQUIRES_BROKER_EXECUTION.

    BACKTEST mode:
      - Must operate on isolated state — no writes to live trades DB.
      - Fill.fill_type = FillType.BACKTEST.
      - Fill model is configurable via FillModelAdapter.
    """

    @abstractmethod
    async def place_order(self, order: OrderRequest) -> OrderResult:
        """
        Submit an order.

        PAPER:  synchronous synthetic fill at strike.close. Returns accepted=True
                immediately. order_id is a synthetic UUID for tracing only.
        LIVE:   broker API call. Returns accepted=True only after broker
                acknowledgement (not fill confirmation — that is via get_order_status).
                Must return accepted=False with error_code if broker rejects.
        BACKTEST: deterministic fill via FillModelAdapter. Returns accepted=True
                  with synthetic fill price and fees applied.

        Must never return accepted=True without a mechanism to track the outcome.
        Idempotent: NO — placing an order has side effects.
        State mutation: yes (creates trade record or pending order).
        """
        ...

    @abstractmethod
    async def square_off(self, position_ref: str) -> OrderResult:
        """
        Close a position by reference.

        position_ref: trade_id (PAPER/BACKTEST) or broker position identifier (LIVE).

        PAPER: closes DB trade, updates StrikeState.banked (via book_trade).
               Must preserve the exact banked-update logic.
        LIVE:  places broker market order to close position. Returns accepted=True
               only after broker order accepted (not fill confirmed).
               DB trade must NOT be closed until fill is confirmed.
        BACKTEST: simulated close via FillModelAdapter.

        LIVE safety: fake square-off (writing DB close without broker fill) is
        PROHIBITED. If broker call fails, return accepted=False with SQUAREOFF_FAILED.
        Idempotent: NO.
        State mutation: yes.
        """
        ...

    @abstractmethod
    async def get_order_status(self, order_id: str) -> OrderStatus:
        """
        Poll current state of a placed order from broker.

        PAPER: not applicable — fills are synchronous. Raise NotImplementedError.
        LIVE:  broker API call. May be called repeatedly until FILLED/CANCELLED/REJECTED.
               OrderStatus.filled_qty and pending_qty must be correct for partial fills.
        BACKTEST: not applicable — fills are synchronous.

        Timeout expectation: < 3s.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """
        Return confirmed fills.

        order_id=None: return all fills for the session.
        order_id set: return fills for that specific order.

        PAPER:    reconstruct from trades DB rows (entry_price, exit_price).
                  Fill.fill_type = FillType.PAPER.
        LIVE:     query broker fill ledger. Fill.fill_type = FillType.BROKER.
                  Fill.broker_trade_id must be populated.
        BACKTEST: return fills computed during replay. Fill.fill_type = FillType.BACKTEST.

        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def cancel_order(self, order_id: str) -> CancelResult:
        """
        Cancel a pending order.

        PAPER:    not applicable (no pending orders). Return CancelResult(cancelled=False,
                  error_code="NOT_APPLICABLE_PAPER").
        LIVE:     broker API call. CancelResult.cancelled=True only after broker confirms.
                  A cancelled order must not become a filled trade.
        BACKTEST: not applicable.

        Idempotent: uncertain — broker may reject duplicate cancel requests.
        State mutation: yes (cancels pending order).
        """
        ...


# ---------------------------------------------------------------------------
# PositionReconciliationAdapter
# ---------------------------------------------------------------------------

class PositionReconciliationAdapter(ABC):
    """
    Contract for broker-side position and margin reconciliation.

    Required before LIVE execution can be trusted on restart.
    NOT needed for PAPER (strategy_runner._sync_strike_state_from_db is authoritative).
    NOT needed for BACKTEST (isolated state, no broker positions).

    Current Fyers partial mapping (NOT YET WIRED — Phase 6):
      get_positions → fyers_model.fetch_positions() → netPositions list
                      (format differs from BrokerPosition — needs normalisation)
      get_margins   → NOT IMPLEMENTED
      reconcile     → NOT IMPLEMENTED

    LIVE startup rule:
      If reconcile() returns ReconciliationReport.has_critical=True,
      strategy_runner MUST NOT allow new entries.
      If reconcile() returns mismatches that are WARNING only,
      operator must acknowledge before entries resume.
    """

    @abstractmethod
    async def get_positions(self) -> list[BrokerPosition]:
        """
        Fetch all current positions from broker.

        Must normalise broker-specific format to BrokerPosition.
        Returns empty list on broker API failure — must NOT raise.
        Timeout expectation: < 5s.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def get_margins(self) -> MarginSnapshot:
        """
        Fetch available/used margin from broker.

        Returns zeroed MarginSnapshot on failure — must NOT raise.
        Idempotent: yes (read-only).
        State mutation: no.
        """
        ...

    @abstractmethod
    async def reconcile(
        self,
        expected_positions: list[BrokerPosition],
    ) -> ReconciliationReport:
        """
        Compare expected (from local DB/runtime) vs broker-reported positions.

        Must surface ALL mismatches — do not auto-resolve.
        ReconciliationReport.has_critical=True → LIVE startup must block.
        Severity assignment:
          CRITICAL: qty sign differs (local long, broker short or vice versa)
          CRITICAL: local has position, broker shows zero (orphan local)
          WARNING:  qty magnitude differs but sign matches
          WARNING:  broker shows position, local has none (orphan broker)
          INFO:     pnl drift within acceptable threshold

        Must not modify strategy state or close/open any trades.
        Idempotent: yes (read-only comparison).
        State mutation: no.
        """
        ...


# ---------------------------------------------------------------------------
# FillModelAdapter
# ---------------------------------------------------------------------------

class FillModelAdapter(ABC):
    """
    Contract for backtest fill simulation and cost modelling.

    Used in BACKTEST mode only.
    Not used in PAPER (fills are synchronous at strike.close) or LIVE (broker fills).

    Implementations:
      MarketCloseFillModel  — fill at bar close (conservative for entries on signal)
      NextBarOpenFillModel  — fill at next bar open (realistic for signal-on-close)
      VWAPFillModel         — fill at bar VWAP (average-price approximation)
      WorstCaseFillModel    — fill at bar high (BUY) or bar low (SELL) (pessimistic)
    """

    @abstractmethod
    def compute_fill(
        self,
        order: OrderRequest,
        candle: Candle,
    ) -> Fill:
        """
        Compute synthetic fill for a backtest order on the given bar.

        candle is the bar during which the order was triggered (for MARKET_CLOSE)
        or the next bar (for NEXT_BAR_OPEN).
        Fill.fill_type must be FillType.BACKTEST.
        Fill.fees is NOT included here — use compute_charges() separately.
        Returns Fill with is_partial=False (backtest assumes full fills unless
        liquidity model is added later).
        Idempotent: yes.
        State mutation: no.
        """
        ...

    @abstractmethod
    def compute_charges(
        self,
        fill: Fill,
        config: BacktestFillConfig,
    ) -> float:
        """
        Compute total charges (brokerage + STT + exchange fees + stamp duty).

        STT: 0.0125% of sell-side premium for options.
        Exchange fee: config.exchange_fee_percent of turnover.
        Stamp duty: config.stamp_duty_percent of buy-side premium.
        Brokerage: config.brokerage_per_lot * lots.

        Returns total charge in INR (positive = cost, deducted from gross P&L).
        Idempotent: yes.
        State mutation: no.
        """
        ...

    @abstractmethod
    def describe(self) -> str:
        """
        Return human-readable description of fill assumptions.

        Must be recorded in BacktestRunResult.warnings or run metadata so
        every backtest run has an audit trail of what fill model was used.
        Idempotent: yes.
        State mutation: no.
        """
        ...
