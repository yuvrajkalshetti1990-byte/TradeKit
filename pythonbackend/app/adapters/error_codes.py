"""
Standardized error code constants for all adapter layers.

Used in: OrderResult.error_code, CancelResult.error_code, AdapterHealth.errors,
         DataQualityReport.warnings, ReconciliationReport.warnings.

These are string constants (not enums) to allow pattern matching and
API serialisation without import coupling to enum types.

Phase 1: definitions only. Not enforced at runtime yet.
"""

from __future__ import annotations


class MarketDataErrorCode:
    """Errors from MarketDataAdapter methods."""

    SYMBOL_NOT_FOUND = "SYMBOL_NOT_FOUND"
    # Symbol not recognized by broker REST/WS API.
    # For Fyers: -300 response. Caller must verify symbol format before blaming WS.

    QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
    # Quote fetch returned no data (broker API down, no session, etc.)

    STALE_QUOTE = "STALE_QUOTE"
    # LTP is older than acceptable threshold (Quote.reliable=False).
    # For Fyers: vol_traded_today == 0 means subscription snapshot, not a real trade.

    WS_DISCONNECTED = "WS_DISCONNECTED"
    # WebSocket connection lost. Tick loop must log and attempt reconnect.

    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    # Fyers token expires daily at 06:00 IST. Re-auth required before engine start.

    RATE_LIMITED = "RATE_LIMITED"
    # Broker returned 429. For Fyers history API: retry ×3 with 1s wait.
    # FYERS_429_EXHAUSTED is logged after 3 failed attempts.

    DATA_GAP = "DATA_GAP"
    # Missing tick data in WS stream. May indicate broker-side issue.

    SUBSCRIPTION_PARTIAL = "SUBSCRIPTION_PARTIAL"
    # Some symbols accepted, some rejected (SubscriptionResult.rejected non-empty).
    # Caller must log rejected symbols and skip them — never enter on zero-LTP.


class HistoricalErrorCode:
    """Errors from HistoricalDataAdapter methods."""

    CANDLE_GAP = "CANDLE_GAP"
    # Expected N bars, received fewer. Backtest should not proceed for gapped symbols.

    INCOMPLETE_SESSION = "INCOMPLETE_SESSION"
    # Session has fewer than expected 125 bars (375 min ÷ 3 min).
    # REPLAY_DATA_MISSING guard in strategy_runner requires ≥ INDICATOR_LENGTH=14 bars.

    EXPIRED_SYMBOL_UNAVAILABLE = "EXPIRED_SYMBOL_UNAVAILABLE"
    # Historical option contract no longer available via broker API.
    # Backtest for periods >3 months ahead will likely hit this.

    HOLIDAY_OR_NO_SESSION = "HOLIDAY_OR_NO_SESSION"
    # Requested date is NSE holiday or weekend. Zero bars expected — not an error.

    RATE_LIMITED = "RATE_LIMITED"
    # 429 from broker history API (same as FYERS_429_EXHAUSTED).

    DATA_SOURCE_ERROR = "DATA_SOURCE_ERROR"
    # Generic broker API failure during history fetch.

    TIMEFRAME_MISMATCH = "TIMEFRAME_MISMATCH"
    # Returned candle timestamps do not match the requested timeframe grid.
    # Off-grid candles must be rejected (data_engine._reject_off_grid).


class ExecutionErrorCode:
    """Errors from ExecutionAdapter methods."""

    ORDER_REJECTED = "ORDER_REJECTED"
    # Broker explicitly rejected the order (margin, risk check, etc.)
    # Must not create a DB trade record on rejection.

    ORDER_TIMEOUT = "ORDER_TIMEOUT"
    # No response from broker within timeout. Status unknown — must poll.

    PARTIAL_FILL = "PARTIAL_FILL"
    # Order partially filled. Fill.is_partial=True. Remaining qty still pending.
    # LIVE: must track pending_qty and continue polling.

    NO_FILL = "NO_FILL"
    # Order placed but no fill received within session. May need cancellation.

    BROKER_DISCONNECTED = "BROKER_DISCONNECTED"
    # Lost connection to broker API during order lifecycle.

    LIVE_REQUIRES_BROKER_EXECUTION = "LIVE_REQUIRES_BROKER_EXECUTION"
    # General LIVE execution guard. Mirrors strategy_runner.book_trade() guard.
    # All LIVE execution paths return this until broker fill ownership exists.

    LIVE_BOOK_REQUIRES_BROKER_EXECUTION = "LIVE_BOOK_REQUIRES_BROKER_EXECUTION"
    # Specific guard for user-initiated Book action in LIVE mode.
    # Maps 1:1 to the existing production guard in strategy_runner.book_trade().

    SQUAREOFF_FAILED = "SQUAREOFF_FAILED"
    # Broker rejected or timed out on square-off request.
    # DB trade must NOT be closed — position state is unknown.

    SQUAREOFF_PARTIAL = "SQUAREOFF_PARTIAL"
    # Square-off partially filled. Remaining qty still open.

    NOT_APPLICABLE_PAPER = "NOT_APPLICABLE_PAPER"
    # Method called in PAPER mode but is LIVE-only (e.g., get_order_status).

    NOT_APPLICABLE_BACKTEST = "NOT_APPLICABLE_BACKTEST"
    # Method called in BACKTEST mode but is not applicable.

    PAPER_MODE_NO_BROKER = "PAPER_MODE_NO_BROKER"
    # Attempt to call broker API from PAPER mode. Strictly forbidden.

    BACKTEST_MODE_NO_BROKER = "BACKTEST_MODE_NO_BROKER"
    # Attempt to call broker API from BACKTEST mode. Strictly forbidden.


class ReconciliationErrorCode:
    """Errors from PositionReconciliationAdapter methods."""

    BROKER_POSITION_MISMATCH = "BROKER_POSITION_MISMATCH"
    # Local and broker positions differ in qty (same sign, different magnitude).
    # Severity: WARNING.

    LOCAL_ORPHAN_POSITION = "LOCAL_ORPHAN_POSITION"
    # Local DB/runtime has an active trade but broker shows zero position.
    # Severity: CRITICAL — suggests position was closed externally.
    # LIVE startup must block until operator resolves.

    BROKER_ORPHAN_POSITION = "BROKER_ORPHAN_POSITION"
    # Broker shows an open position that local DB does not know about.
    # Severity: WARNING — could be a manual order placed outside the system.

    SIGN_MISMATCH = "SIGN_MISMATCH"
    # Local shows SHORT, broker shows LONG (or vice versa).
    # Severity: CRITICAL — state is inverted; all exit logic would be wrong.

    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    # Engine restarted in LIVE mode with active trades.
    # Mirrors existing LIVE_RECONCILIATION_REQUIRED log in strategy_runner.
    # Startup must not allow new entries until reconcile() is called and passes.

    RECONCILIATION_FAILED = "RECONCILIATION_FAILED"
    # reconcile() returned has_critical=True.
    # LIVE startup blocked until operator resolves.

    RECONCILIATION_BLOCKED = "RECONCILIATION_BLOCKED"
    # Broker API unavailable during startup reconciliation.
    # LIVE entry must remain blocked until reconciliation succeeds.


class SymbolErrorCode:
    """Errors from SymbolResolverAdapter methods."""

    SYMBOL_FORMAT_INVALID = "SYMBOL_FORMAT_INVALID"
    # Generated symbol does not match expected broker regex/format.

    EXPIRY_NOT_FOUND = "EXPIRY_NOT_FOUND"
    # Requested expiry date not available for this index.

    STRIKE_NOT_FOUND = "STRIKE_NOT_FOUND"
    # Requested strike price not available at the given expiry.

    WEEKLY_MONTHLY_MISMATCH = "WEEKLY_MONTHLY_MISMATCH"
    # Symbol was built with wrong format (compact weekly used for monthly expiry
    # or month-name used for weekly). Fyers returns -300 for this.

    BROKER_REJECTION = "BROKER_REJECTION"
    # Broker REST/WS API rejected the resolved symbol. Format may be correct
    # but symbol may be expired, delisted, or invalid for other reasons.

    BACKTEST_SYMBOL_UNAVAILABLE = "BACKTEST_SYMBOL_UNAVAILABLE"
    # Historical option contract no longer available via broker API.
    # Resolver must still be able to build the symbol string for
    # data source lookup even if the instrument is expired.
