"""
Replay domain models — Phase 5.1.

Plain dataclasses, JSON-serialisable via dataclasses.asdict(). No DB, no broker,
no strategy-runner imports. These describe replay inputs and the six output files:
  config_snapshot.json   — full StrategyConfig.to_dict() (written directly, not modelled here)
  data_quality.json      — ReplayDataQuality
  indicator_replay.json  — IndicatorReplay
  parity_report.json     — ParityReport
  run_metadata.json      — RunMetadata
  report.json            — ReplayReport (top-level summary)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

@dataclass
class ReplayInput:
    """Resolved replay inputs for a single one-day run."""
    index: str
    date: str                      # YYYY-MM-DD (target replay date)
    expiry: str                    # YY-MM-DD (from config)
    timeframe_minutes: int
    initial_capital: float
    ema_length: int
    vwma_length: int
    expected_bars: int             # 375 // timeframe_minutes
    warmup_days: int = 0           # trading-day lookback before target
    warmup_start: str | None = None    # earliest fetched date (YYYY-MM-DD)
    warmup_trading_days: list[str] = field(default_factory=list)
    strikes: list[dict[str, Any]] = field(default_factory=list)  # {label, price, enabled}


# ---------------------------------------------------------------------------
# Data quality
# ---------------------------------------------------------------------------

@dataclass
class StrikeDataQuality:
    """Per-strike data quality facts (target-day metrics for the headline)."""
    label: str
    strike_price: float
    ce_symbol: str
    pe_symbol: str
    ce_candles_loaded: int = 0     # target-day CE candles
    pe_candles_loaded: int = 0     # target-day PE candles
    straddle_candles: int = 0      # target-day straddle bars
    warmup_straddle_candles: int = 0   # warmup straddle bars (excluded from headline)
    has_0915_candle: bool = False  # target-day 09:15 present
    duplicate_timestamps: list[str] = field(default_factory=list)
    offgrid_timestamps: list[str] = field(default_factory=list)
    alignment_failures: list[str] = field(default_factory=list)
    first_timestamp: str | None = None   # target-day first
    last_timestamp: str | None = None    # target-day last
    status: str = "FAIL"           # OK / DEGRADED / FAIL
    skip_reason: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class ReplayDataQuality:
    """Aggregate data quality across all replayed strikes."""
    index: str
    date: str                      # target date
    timeframe_minutes: int
    expected_bars: int
    warmup_days: int = 0
    warmup_start: str | None = None
    warmup_trading_days: list[str] = field(default_factory=list)
    symbols_requested: list[str] = field(default_factory=list)
    strikes: list[StrikeDataQuality] = field(default_factory=list)
    status: str = "FAIL"           # OK / DEGRADED / FAIL
    warmup_status: str = "NOT_REQUESTED"   # OK / DEGRADED / FAIL / NOT_REQUESTED
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Indicator replay
# ---------------------------------------------------------------------------

@dataclass
class IndicatorRow:
    """One bar of replayed indicator output for a strike."""
    bar_index: int
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    rsi: float | None = None
    roc: float | None = None
    plus_di: float | None = None
    minus_di: float | None = None
    adx: float | None = None
    chop: float | None = None
    ema: float | None = None
    vwap: float | None = None
    vwma: float | None = None
    supertrend: float | None = None
    supertrend_direction: int | None = None


@dataclass
class StrikeIndicatorReplay:
    label: str
    strike_price: float
    bars: int = 0
    rows: list[IndicatorRow] = field(default_factory=list)


@dataclass
class IndicatorReplay:
    index: str
    date: str
    ema_length: int
    vwma_length: int
    strikes: list[StrikeIndicatorReplay] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parity gate
# ---------------------------------------------------------------------------

@dataclass
class ParityMismatch:
    """A single field/bar mismatch between replay engine and reference."""
    strike: str
    bar_index: int
    field: str
    replay_value: float | None
    reference_value: float | None
    delta: float | None


@dataclass
class ParityCheck:
    """Result of one parity check."""
    name: str
    status: str                    # PASS / FAIL / PARTIAL / NOT_ENOUGH_DATA
    detail: str = ""
    compared: int = 0
    mismatched: int = 0


@dataclass
class FieldParity:
    """Per-indicator-field parity result against the Pine reference (target bars)."""
    field: str
    field_class: str               # "exact_seed" | "recursive_seed"
    status: str                    # PASS / FAIL / PARTIAL / NOT_AVAILABLE
    strikes_compared: int = 0
    bars_compared: int = 0
    bars_failed_tolerance: int = 0
    max_abs_delta: float | None = None
    first_bar_delta: float | None = None
    last_bar_delta: float | None = None
    decay_ratio: float | None = None       # last_quartile_max / early_quartile_max (recursive)
    converging: bool | None = None
    affects_signal: str = "unknown"        # "true" | "false" | "unknown"
    notes: str = ""


@dataclass
class OrchestrationStep:
    """One step in the per-bar processing order, compared live vs replay."""
    step: str
    live_order: int
    replay_order: int | None
    status: str                    # MATCH / PARTIAL / MISSING
    reason: str = ""


@dataclass
class OrchestrationParity:
    """Per-bar processing-order parity between live _process_bar and replay."""
    live_source: str = "strategy_runner._process_bar"
    replay_source: str = "app/replay/orchestration.compute_strike_signals"
    steps: list[OrchestrationStep] = field(default_factory=list)
    status: str = "PARTIAL"        # PASS / FAIL / PARTIAL
    notes: list[str] = field(default_factory=list)


@dataclass
class ParityReport:
    """Golden-scenario / reference parity gate output."""
    index: str
    date: str
    parity_validated: bool = False     # only true when ALL parity dimensions close
    parity_status: str = "NOT_ENOUGH_DATA"   # PASS / FAIL / PARTIAL / NOT_ENOUGH_DATA
    tolerance: float = 1e-6
    checks: list[ParityCheck] = field(default_factory=list)
    indicator_parity: dict[str, Any] = field(default_factory=dict)   # keyed by field name
    indicator_fields: list[FieldParity] = field(default_factory=list)
    orchestration_parity: OrchestrationParity | None = None
    mismatches: list[ParityMismatch] = field(default_factory=list)
    next_required_fixtures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Signal parity
# ---------------------------------------------------------------------------

@dataclass
class SignalRecord:
    """One replayed per-bar signal snapshot for a strike (experimental, not trusted)."""
    timestamp: str
    label: str
    strike_price: float
    regime: str
    trade_type: str
    trig: str                      # proc_signal trigger string ("—"/"OLD"/"NEW"/"BASE"/"VWAP.REV")
    buy: bool
    sell: bool


@dataclass
class SignalFieldComparison:
    field: str                     # regime / trade_type / signal
    compared: int = 0
    matched: int = 0
    mismatched: int = 0
    status: str = "NOT_ENOUGH_DATA"


@dataclass
class SignalParity:
    index: str
    date: str
    status: str = "NOT_ENOUGH_DATA"   # PASS / FAIL / PARTIAL / NOT_ENOUGH_DATA
    reference_source: str = ""
    reference_rows: int = 0
    replay_signals: list[SignalRecord] = field(default_factory=list)
    field_comparisons: list[SignalFieldComparison] = field(default_factory=list)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    trusted: bool = False


# ---------------------------------------------------------------------------
# Trade simulation (Phase 5.4 — diagnostic, candle-close fills, NOT trusted)
# ---------------------------------------------------------------------------

@dataclass
class ReplayTrade:
    """One simulated replay trade. Diagnostic only — fills are candle-close, not
    broker/tick fills. trusted is always False in Phase 5.4."""
    trade_id: str
    index: str
    label: str
    strike: float
    direction: str                 # SHORT / LONG
    trade_type: str                # T.TYPE at entry (Sell Str / Buy CE / ...)
    entry_time: str
    entry_signal: str              # proc_signal trig at entry ("OLD"/"NEW"/forced reason)
    entry_price: float
    entry_price_source: str        # SIGNAL_CLOSE
    exit_time: str | None = None
    exit_reason: str | None = None
    exit_price: float | None = None
    exit_price_source: str | None = None   # SIGNAL_CLOSE when closed
    points: float | None = None
    lots: int = 0
    lot_size: int = 0
    gross_pnl: float | None = None
    charges: float = 0.0           # placeholder — no charges modelled in 5.4
    net_pnl: float | None = None
    fill_model: str = "SIGNAL_CLOSE"
    status: str = "OPEN"           # OPEN / CLOSED
    trusted: bool = False
    notes: str = ""
    # Opening Trade Mode: STR (combined straddle, default) | CE | PE — non-STR only
    # for the ignore_logic opening entry (docs/IMPL_PLAN_OPENING_TRADE_MODE.md).
    option_type: str = "STR"


@dataclass
class TradeSummary:
    """Aggregate of simulated replay trades for the target day (diagnostic)."""
    index: str
    date: str
    fill_model: str = "SIGNAL_CLOSE"
    total_trades: int = 0
    open_trades: int = 0
    closed_trades: int = 0
    wins: int = 0
    losses: int = 0
    gross_pnl: float = 0.0
    net_pnl: float = 0.0
    total_points: float = 0.0
    by_strike: dict[str, Any] = field(default_factory=dict)
    by_direction: dict[str, Any] = field(default_factory=dict)
    trade_simulation_trusted: bool = False
    limitations: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Run metadata + top-level report
# ---------------------------------------------------------------------------

@dataclass
class RunMetadata:
    run_id: str
    created_at: str                # ISO IST
    index: str
    date: str
    cli_args: dict[str, Any] = field(default_factory=dict)
    safety: dict[str, bool] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)


@dataclass
class ReplayReport:
    """Top-level summary tying the run together (report.json)."""
    run_id: str
    index: str
    date: str
    simulated: bool = True
    trades: list[Any] = field(default_factory=list)   # empty unless --simulate-trades
    headline_pnl: float | None = None                 # null until trade_simulation_trusted
    trade_simulation_trusted: bool = False
    trade_simulation_status: str = "NOT_RUN"          # NOT_RUN / SIMULATED_UNTRUSTED
    fill_model: str | None = None                     # SIGNAL_CLOSE when simulated
    diagnostic_headline_pnl: float | None = None      # diagnostic net P&L (NOT trusted)
    limitations: list[str] = field(default_factory=list)
    data_quality_status: str = "FAIL"
    warmup_status: str = "NOT_REQUESTED"
    parity_status: str = "NOT_ENOUGH_DATA"
    parity_validated: bool = False
    indicator_parity_status: str = "NOT_ENOUGH_DATA"
    orchestration_parity_status: str = "PARTIAL"
    signal_parity_status: str = "NOT_ENOUGH_DATA"
    candleSource: str = "REST"
    candleSourceMode: str = "exploratory"
    sourceMismatchRisk: str = "HIGH"
    replayMatchesLiveRecorded: bool | None = None
    reconciliationRunId: str | None = None
    strikes_loaded: int = 0
    indicator_bars_total: int = 0      # target-day bars
    warmup_bars_total: int = 0
    warnings: list[str] = field(default_factory=list)
    next_required_fixtures: list[str] = field(default_factory=list)
    files_generated: list[str] = field(default_factory=list)
    note: str = ""
