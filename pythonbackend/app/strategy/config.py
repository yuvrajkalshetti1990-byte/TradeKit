"""
Strategy configuration — maps every Pine Script input() parameter.

Default values match the Pine Script exactly. The StrategyConfig
dataclass is the single source of truth for all user-configurable
parameters in the Python engine.

The UI (StrategySettingsModal.tsx, settings/page.tsx) already
has fields for every parameter here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.strategy.types import CalcMode, IndexType, BrokerType, SlippageMode

logger = logging.getLogger(__name__)

# Opening-trade instrument modes (applies ONLY to the ignore_logic opening entry).
# See docs/AUDIT_SINGLE_LEG_STRIKE_SELECTION.md (v2.1) and docs/IMPL_PLAN_OPENING_TRADE_MODE.md.
OPENING_TRADE_MODES = ("BOTH", "CE_ONLY", "PE_ONLY")


def opening_option_type(mode: str | None):
    """Map an opening_trade_mode value to the trade instrument (OptionType).

    BOTH / unknown / None -> OptionType.STR (combined synthetic straddle — today's behavior)
    CE_ONLY -> OptionType.CE
    PE_ONLY -> OptionType.PE
    """
    from app.strategy.types import OptionType
    return {"CE_ONLY": OptionType.CE, "PE_ONLY": OptionType.PE}.get(
        str(mode).strip().upper() if mode else "", OptionType.STR
    )


# ── Per-strike override resolution ───────────────────────────────────────────
# Single authority for "what lots / max trades does THIS strike use?". Every
# consumption site calls these instead of reading config.<leg>.<field>, so the
# inherit-vs-override rule lives in exactly one place.
#
# Module-level functions, not StrategyConfig methods, so they resolve against any
# config-shaped object. A config with no matching strike entry inherits the leg
# value — that IS the rule, not a fallback: "no override recorded for this strike"
# and "no entry for this strike" are the same state.


def _find_strike(config: Any, label: Any) -> "StrikeConfig | None":
    """Look up a StrikeConfig by label. Accepts 'S3' or StrikeLabel.S3."""
    want = getattr(label, "value", label)
    for s in getattr(config, "strikes", None) or ():
        if getattr(s, "label", None) == want:
            return s
    return None


def resolve_lots(config: Any, label: Any, is_long: bool) -> int:
    """Lots for this strike/side: per-strike override if set, else the leg value."""
    leg = config.long if is_long else config.short
    sc = _find_strike(config, label)
    override = getattr(sc, "long_lots" if is_long else "short_lots", None) if sc else None
    # Validated at load, but re-guard: an out-of-range value must never size a
    # real order. Inherit rather than raise.
    if override is None or int(override) < 1:
        return int(leg.lots)
    return int(override)


def resolve_max_trades(config: Any, label: Any, is_long: bool) -> int:
    """Max trades for this strike/side: per-strike override if set, else the leg value.

    0 is a LEGITIMATE override meaning UNLIMITED (Pine semantics) — which is exactly
    why the not-set sentinel is None and never 0.
    """
    leg = config.long if is_long else config.short
    sc = _find_strike(config, label)
    override = getattr(sc, "long_max_trades" if is_long else "short_max_trades", None) if sc else None
    if override is None or int(override) < 0:
        return int(leg.max_trades)
    return int(override)


def _strike_override(raw: Any, label: str, field: str, *, min_value: int) -> int | None:
    """Parse a per-strike override. None/absent/blank → None (inherit).

    An invalid value is IGNORED (falls back to inherit) and logged — never raised.
    Config load must not be able to fail because of a bad override; a strategy that
    will not start is worse than one that uses its leg-wide default.
    """
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("PER_STRIKE_OVERRIDE_INVALID | strike=%s | field=%s | value=%r | reason=not_an_int",
                       label, field, raw)
        return None
    if value < min_value:
        logger.warning("PER_STRIKE_OVERRIDE_INVALID | strike=%s | field=%s | value=%d | reason=below_min(%d)",
                       label, field, value, min_value)
        return None
    return value


@dataclass
class StrikeConfig:
    """Per-strike slot configuration — maps to Pine Script strike rows."""
    label: str = "S3"          # S1..S5
    enabled: bool = True
    chart: bool = False
    show_index: bool = True
    price: float = 0.0        # Manual override (0 = auto from spot)

    # Per-strike overrides of the leg-wide sizing/limit settings.
    # None = inherit the leg value (config.short.* / config.long.*).
    # The sentinel MUST be None, never 0: for max_trades, 0 already means
    # "unlimited" (Pine semantics), so 0 is a meaningful override value and
    # cannot double as "not set".
    short_lots: int | None = None
    long_lots: int | None = None
    short_max_trades: int | None = None
    long_max_trades: int | None = None


@dataclass
class ScopeConfig:
    """Which strike slots are in scope for a strategy leg."""
    s1: bool = False
    s2: bool = True
    s3: bool = True
    s4: bool = True
    s5: bool = False

    def is_in_scope(self, label: str) -> bool:
        return getattr(self, label.lower(), False)


@dataclass
class DayConfig:
    """Which weekdays are enabled for trading."""
    mon: bool = True
    tue: bool = True
    wed: bool = True
    thu: bool = True
    fri: bool = True

    def is_enabled(self, weekday: int) -> bool:
        """weekday: 0=Mon, 1=Tue, ..., 4=Fri"""
        names = {0: "mon", 1: "tue", 2: "wed", 3: "thu", 4: "fri"}
        name = names.get(weekday)
        if name is None:
            return False
        return getattr(self, name, False)


@dataclass
class TrailingStopConfig:
    """Trailing stop loss parameters."""
    enabled: bool = False
    activation_points: float = 20.0   # Points profit to activate
    trailing_distance: float = 10.0   # Distance from high/low


@dataclass
class ShortStrategyConfig:
    """
    Short (straddle selling) strategy configuration.
    Maps to Pine Script Section 4: SHORT STRATEGY.
    """
    enabled: bool = True
    lots: int = 2
    days: DayConfig = field(default_factory=DayConfig)
    max_trades: int = 0              # 0 = unlimited
    start_time: str = "09:15"        # HH:MM
    ignore_logic: bool = False       # Use start time instead of signal
    # BOTH | CE_ONLY | PE_ONLY — instrument of the ignore_logic OPENING entry only.
    # Consumed with forced_entry_used; every other entry is always the CE+PE straddle.
    opening_trade_mode: str = "BOTH"
    restrict_scope: bool = True
    scope: ScopeConfig = field(default_factory=lambda: ScopeConfig(
        s1=False, s2=True, s3=True, s4=True, s5=False
    ))
    time_exit_enabled: bool = True
    time_exit_hour: int = 14
    time_exit_minute: int = 30
    fixed_sl: float = 0.0           # 0 = disabled
    fixed_target: float = 0.0       # 0 = disabled
    smart_sl_disable: bool = True
    smart_sl_points: float = 10.0
    trailing_sl: TrailingStopConfig = field(default_factory=lambda: TrailingStopConfig(
        enabled=False, activation_points=20.0, trailing_distance=10.0
    ))


@dataclass
class LongStrategyConfig:
    """
    Long (directional buying) strategy configuration.
    Maps to Pine Script Section 5: LONG STRATEGY.
    """
    enabled: bool = True
    lots: int = 6
    days: DayConfig = field(default_factory=DayConfig)
    max_trades: int = 1              # 0 = unlimited
    start_time: str = "09:15"        # HH:MM
    ignore_logic: bool = True        # Use start time instead of signal
    # BOTH | CE_ONLY | PE_ONLY — instrument of the ignore_logic OPENING entry only.
    opening_trade_mode: str = "BOTH"
    adx_threshold: float = 20.0     # Min ADX for long entry
    strict_entry: bool = True        # Strict entry filter
    restrict_scope: bool = True
    scope: ScopeConfig = field(default_factory=lambda: ScopeConfig(
        s1=False, s2=True, s3=False, s4=True, s5=False
    ))
    time_exit_enabled: bool = True
    time_exit_hour: int = 15
    time_exit_minute: int = 10
    fixed_sl: float = 0.0           # 0 = disabled
    fixed_target: float = 0.0       # 0 = disabled
    trailing_sl: TrailingStopConfig = field(default_factory=lambda: TrailingStopConfig(
        enabled=False, activation_points=15.0, trailing_distance=10.0
    ))


@dataclass
class LogicConfig:
    """
    Logic / signal generation settings.
    Maps to Pine Script Section 3: LOGIC SETTINGS.
    """
    calc_mode: CalcMode = CalcMode.AUTO
    filter_chop: bool = True
    chop_threshold: float = 61.8
    breakdown_window: int = 0
    use_momentum: bool = True
    use_trend: bool = False
    use_vwap_rev: bool = False
    min_reversal_size: float = 5.0
    restrict_vwap_scope: bool = False
    vwap_scope: ScopeConfig = field(default_factory=ScopeConfig)


@dataclass
class VisualConfig:
    """
    Visual/display settings.
    Maps to Pine Script Section 6: VISUALS.
    """
    main_table: str = "Hide"
    pnl_table: str = "Bottom"
    show_regime: bool = True
    show_ind_reg: bool = True
    show_t_mode: bool = True
    show_t_type: bool = True
    show_supertrend: bool = False
    supertrend_factor: float = 3.0
    supertrend_period: int = 10
    show_ema20: bool = True
    ema_period: int = 20
    show_vwap: bool = True
    show_vwma: bool = True
    vwma_length: int = 35
    show_momentum_labels: bool = False
    show_directional_labels: bool = False


@dataclass
class SlippageConfig:
    """Configuration for structured slippage models."""
    mode: SlippageMode = SlippageMode.FIXED
    fixed_points: float = 0.0
    percentage: float = 0.0        # e.g. 0.01 for 1%
    vol_multiplier: float = 0.0    # e.g. 0.1 for 10% of candle range

@dataclass
class RiskConfig:
    """Configuration for risk kill switches and safeguards."""
    max_daily_loss: float = 50000.0  # Stop all trading if daily loss exceeds this
    max_consecutive_losses: int = 5   # Stop if N trades in a row are losses
    stale_data_halt_sec: int = 300    # Halt if data is older than 5 minutes
    max_revisions_halt: int = 10      # Halt if > 10 candle revisions in a day
    api_stability_halt: bool = True  # Halt if API error rate > threshold


@dataclass
class ScopedMtmConfig:
    """Per-scope MTM trailing-stop protection settings (PAPER only)."""
    enabled: bool = False
    mtm_target: float | None = None      # optional profit-take trigger (>0 if set)
    trail_trigger: float | None = None   # peak threshold to activate trailing (must pair with trail_jump)
    trail_jump: float | None = None      # stop advance per trigger multiple (must pair with trail_trigger)
    mtm_sl: float = 0.0                  # base stop level (negative=loss-based, 0+=profit-lock)


@dataclass
class MtmConfig:
    """Scoped MTM protection — account, strategy, and manual/QTP buckets."""
    account: ScopedMtmConfig = field(default_factory=lambda: ScopedMtmConfig(
        enabled=False,
        mtm_target=50000.0,
        trail_trigger=50000.0,
        trail_jump=10000.0,
        mtm_sl=20000.0,
    ))
    strategy: ScopedMtmConfig = field(default_factory=ScopedMtmConfig)
    manual: ScopedMtmConfig = field(default_factory=ScopedMtmConfig)


@dataclass
class StrategyConfig:
    """
    Root configuration object — contains ALL Pine Script input() parameters.

    This is the single source of truth for the Python engine.
    Every field has a default matching the Pine Script default value.
    """

    # Section 1: Setup
    index: IndexType = IndexType.NIFTY
    broker: BrokerType = BrokerType.FYERS
    expiry_dd: int = 12
    expiry_mm: int = 5
    expiry_yy: int = 26
    start_dd: int = 30
    start_mm: int = 12
    start_yy: int = 2025
    end_dd: int = 31
    end_mm: int = 12
    end_yy: int = 2099

    # Section 2: Strike Selection
    strikes: list[StrikeConfig] = field(default_factory=lambda: [
        StrikeConfig(label="S1", enabled=False, chart=False, show_index=True, price=0),
        StrikeConfig(label="S2", enabled=True, chart=False, show_index=True, price=0),
        StrikeConfig(label="S3", enabled=True, chart=False, show_index=True, price=0),
        StrikeConfig(label="S4", enabled=True, chart=True, show_index=True, price=0),
        StrikeConfig(label="S5", enabled=False, chart=False, show_index=True, price=0),
    ])

    # Section 3: Logic
    logic: LogicConfig = field(default_factory=LogicConfig)

    # Section 4: Short Strategy
    short: ShortStrategyConfig = field(default_factory=ShortStrategyConfig)

    # Section 5: Long Strategy
    long: LongStrategyConfig = field(default_factory=LongStrategyConfig)

    # Section 6: Visuals
    visuals: VisualConfig = field(default_factory=VisualConfig)

    # Strategy Tag
    strategy_tag: str = "Yuvi-N-Short/Long"
    
    # Trading Mode — controls data/broker connectivity ("live", "paper", "replay")
    trading_mode: str = "live"

    # Execution Mode — DEMOTED (LIVE-13). This field is NO LONGER the routing
    # authority. The single source of truth for execution routing is the operator's
    # SELECTED mode: routing/behavior must read
    # ``execution_orchestrator.get_selected_mode()`` instead of this. This field is
    # retained only as a non-authoritative compat value. Default and invalid values
    # MUST still resolve to "PAPER" for safety.
    execution_mode: str = "PAPER"

    # Timeframe in minutes (3 for NIFTY straddle)
    timeframe_minutes: int = 3

    # Capital
    initial_capital: float = 2_334_515.0
    max_capital_per_trade: float = 10_000.0
    risk_percentage: float = 2.0

    # Risk Management
    risk: RiskConfig = field(default_factory=RiskConfig)

    # MTM Protection
    mtm: MtmConfig = field(default_factory=MtmConfig)

    # Strategy lag
    strategy_lag: int = 0

    # Simulation settings
    slippage: SlippageConfig = field(default_factory=SlippageConfig)

    @property
    def index_config(self) -> Any:
        """Return the IndexConfig for the current index."""
        from app.strategy.constants import get_index_config
        return get_index_config(self.index)

    def get_enabled_strikes(self) -> list[StrikeConfig]:
        """Return only strikes that are enabled."""
        return [s for s in self.strikes if s.enabled]

    # ── Independent LONG/SHORT — Project A assumption (A1) ──────────────────────
    # OPERATOR DECISION: independent LONG/SHORT execution REQUIRES explicit, disjoint,
    # non-empty RESTRICTED strike scopes for both sides. Each strategy owns only the
    # strikes selected in its Restrict Scope config; overlapping restricted strikes are
    # invalid and block config SAVE. This is a deliberate, dynamic (per-save) assumption
    # — NOT permanent ownership — the execution architecture relies on. The runtime
    # per-strike mutex still independently prevents a shared strike; this assumption
    # makes each side's ownership EXPLICIT at config time. See
    # PLAN-independent-long-short-architecture.md §3.1 / A1. All methods pure.
    def effective_strikes(self, leg: Any) -> set[str]:
        """Enabled strike labels a leg may trade. Disabled leg → empty. Unrestricted
        leg → all enabled strikes; restricted leg → enabled strikes in its scope."""
        if not getattr(leg, "enabled", False):
            return set()
        enabled = {str(s.label) for s in self.get_enabled_strikes()}
        if not getattr(leg, "restrict_scope", True):
            return set(enabled)
        return {lab for lab in enabled if leg.scope.is_in_scope(lab)}

    def validate_independent_sides(self) -> tuple[bool, str, dict[str, Any]]:
        """(ok, code, detail). Enforced ONLY when BOTH legs are enabled (the domain of
        independent both-side operation); a single enabled side cannot collide.
        Codes: RESTRICT_SCOPE_REQUIRED · EMPTY_STRIKE_SELECTION · SIDE_STRIKE_OVERLAP.
        ok=True → ("", {}). Fail-closed reject basis for config save."""
        if not (getattr(self.short, "enabled", False) and getattr(self.long, "enabled", False)):
            return True, "", {}
        unrestricted = [name for name, leg in (("SHORT", self.short), ("LONG", self.long))
                        if not getattr(leg, "restrict_scope", False)]
        if unrestricted:
            return False, "RESTRICT_SCOPE_REQUIRED", {"sides": unrestricted}
        short_set = self.effective_strikes(self.short)
        long_set = self.effective_strikes(self.long)
        empty = [name for name, st in (("SHORT", short_set), ("LONG", long_set)) if not st]
        if empty:
            return False, "EMPTY_STRIKE_SELECTION", {"sides": empty}
        shared = sorted(short_set & long_set)
        if shared:
            return False, "SIDE_STRIKE_OVERLAP", {"sharedStrikes": shared}
        return True, "", {}

    def scope_fingerprint(self) -> dict[str, Any]:
        """Normalized, ENTRY-SCOPE-CRITICAL fingerprint for runtime/persisted sync
        validation (used to fail closed if runtime scope drifts from saved scope).

        Includes ONLY fields that determine which strikes a leg may trade:
          - per-leg enabled + restrict_scope + per-strike scope flags (S1..S5)
          - per-strike enabled + strike price
          - index + expiry
        Excludes noisy/non-scope fields: visuals, indicator toggles, MTM,
        time-exit, SL/TGT, trailing, days, and all UI-only values.
        """
        def _leg(leg: Any) -> dict[str, Any]:
            return {
                "enabled": bool(leg.enabled),
                "restrictScope": bool(leg.restrict_scope),
                "s1": bool(leg.scope.s1),
                "s2": bool(leg.scope.s2),
                "s3": bool(leg.scope.s3),
                "s4": bool(leg.scope.s4),
                "s5": bool(leg.scope.s5),
            }

        idx = self.index.value if hasattr(self.index, "value") else str(self.index)
        return {
            "index": idx,
            "expiry": f"{self.expiry_yy:02d}-{self.expiry_mm:02d}-{self.expiry_dd:02d}",
            "short": _leg(self.short),
            "long": _leg(self.long),
            "strikes": {
                s.label: {"enabled": bool(s.enabled), "price": float(s.price)}
                for s in self.strikes
            },
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dict for API responses."""
        return {
            "index": self.index.value,
            "broker": self.broker.value,
            "lotSize": self.index_config.lot_size,
            "expiry_dd": self.expiry_dd,
            "expiry_mm": self.expiry_mm,
            "expiry_yy": self.expiry_yy,
            "start_dd": self.start_dd,
            "start_mm": self.start_mm,
            "start_yy": self.start_yy,
            "end_dd": self.end_dd,
            "end_mm": self.end_mm,
            "end_yy": self.end_yy,
            "strikes": [
                {
                    "label": s.label,
                    "enabled": s.enabled,
                    "chart": s.chart,
                    "show_index": s.show_index,
                    "price": s.price,
                    # Per-strike overrides. Emitted as null when inheriting, so the
                    # UI can distinguish "inherit" (null) from an explicit 0.
                    "shortLots": s.short_lots,
                    "longLots": s.long_lots,
                    "shortMaxTrades": s.short_max_trades,
                    "longMaxTrades": s.long_max_trades,
                }
                for s in self.strikes
            ],
            "strategyTag": self.strategy_tag,
            "tradingMode": self.trading_mode,
            "executionMode": self.execution_mode,
            "timeframeMinutes": self.timeframe_minutes,
            "initialCapital": self.initial_capital,
            "logic": {
                "calcMode": self.logic.calc_mode.value,
                "filterChop": self.logic.filter_chop,
                "chopThreshold": self.logic.chop_threshold,
                "breakdownWindow": self.logic.breakdown_window,
                "useMomentum": self.logic.use_momentum,
                "useTrend": self.logic.use_trend,
                "useVwapRev": self.logic.use_vwap_rev,
                "minReversalSize": self.logic.min_reversal_size,
                "restrictVwapScope": self.logic.restrict_vwap_scope,
                "vwapScope": {
                    "s1": self.logic.vwap_scope.s1,
                    "s2": self.logic.vwap_scope.s2,
                    "s3": self.logic.vwap_scope.s3,
                    "s4": self.logic.vwap_scope.s4,
                    "s5": self.logic.vwap_scope.s5,
                }
            },
            "short": {
                "enabled": self.short.enabled,
                "lots": self.short.lots,
                "days": {
                    "mon": self.short.days.mon,
                    "tue": self.short.days.tue,
                    "wed": self.short.days.wed,
                    "thu": self.short.days.thu,
                    "fri": self.short.days.fri,
                },
                "maxTrades": self.short.max_trades,
                "startTime": self.short.start_time,
                "ignoreLogic": self.short.ignore_logic,
                "openingTradeMode": self.short.opening_trade_mode,
                "restrictScope": self.short.restrict_scope,
                "scope": {
                    "s1": self.short.scope.s1,
                    "s2": self.short.scope.s2,
                    "s3": self.short.scope.s3,
                    "s4": self.short.scope.s4,
                    "s5": self.short.scope.s5,
                },
                "fixedSL": self.short.fixed_sl,
                "fixedTarget": self.short.fixed_target,
                "smartSlDisable": self.short.smart_sl_disable,
                "smartSlPoints": self.short.smart_sl_points,
                "trailingSL": {
                    "enabled": self.short.trailing_sl.enabled,
                    "activation": self.short.trailing_sl.activation_points,
                    "distance": self.short.trailing_sl.trailing_distance,
                },
                "timeExit": {
                    "enabled": self.short.time_exit_enabled,
                    "hour": self.short.time_exit_hour,
                    "minute": self.short.time_exit_minute,
                },
            },
            "long": {
                "enabled": self.long.enabled,
                "lots": self.long.lots,
                "days": {
                    "mon": self.long.days.mon,
                    "tue": self.long.days.tue,
                    "wed": self.long.days.wed,
                    "thu": self.long.days.thu,
                    "fri": self.long.days.fri,
                },
                "maxTrades": self.long.max_trades,
                "startTime": self.long.start_time,
                "ignoreLogic": self.long.ignore_logic,
                "openingTradeMode": self.long.opening_trade_mode,
                "adxThreshold": self.long.adx_threshold,
                "strictEntry": self.long.strict_entry,
                "restrictScope": self.long.restrict_scope,
                "scope": {
                    "s1": self.long.scope.s1,
                    "s2": self.long.scope.s2,
                    "s3": self.long.scope.s3,
                    "s4": self.long.scope.s4,
                    "s5": self.long.scope.s5,
                },
                "fixedSL": self.long.fixed_sl,
                "fixedTarget": self.long.fixed_target,
                "trailingSL": {
                    "enabled": self.long.trailing_sl.enabled,
                    "activation": self.long.trailing_sl.activation_points,
                    "distance": self.long.trailing_sl.trailing_distance,
                },
                "timeExit": {
                    "enabled": self.long.time_exit_enabled,
                    "hour": self.long.time_exit_hour,
                    "minute": self.long.time_exit_minute,
                },
            },
            "visuals": {
                "mainTable": self.visuals.main_table,
                "pnlTable": self.visuals.pnl_table,
                "showRegime": self.visuals.show_regime,
                "showIndReg": self.visuals.show_ind_reg,
                "showTMode": self.visuals.show_t_mode,
                "showTType": self.visuals.show_t_type,
                "showSupertrend": self.visuals.show_supertrend,
                "supertrendFactor": self.visuals.supertrend_factor,
                "supertrendPeriod": self.visuals.supertrend_period,
                "showEma20": self.visuals.show_ema20,
                "emaPeriod": self.visuals.ema_period,
                "showVwap": self.visuals.show_vwap,
                "showVwma": self.visuals.show_vwma,
                "vwmaLength": self.visuals.vwma_length,
                "showMomentumLabels": self.visuals.show_momentum_labels,
                "showDirectionalLabels": self.visuals.show_directional_labels,
            },
            "risk": {
                "maxDailyLoss": self.risk.max_daily_loss,
                "maxConsecutiveLosses": self.risk.max_consecutive_losses,
                "staleDataHaltSec": self.risk.stale_data_halt_sec,
                "maxRevisionsHalt": self.risk.max_revisions_halt,
                "apiStabilityHalt": self.risk.api_stability_halt,
            },
            "slippage": {
                "mode": self.slippage.mode.value,
                "fixedPoints": self.slippage.fixed_points,
                "percentage": self.slippage.percentage,
                "volMultiplier": self.slippage.vol_multiplier,
            },
            "mtm": {
                "account": {
                    "enabled": self.mtm.account.enabled,
                    "mtmTarget": self.mtm.account.mtm_target,
                    "trailTrigger": self.mtm.account.trail_trigger,
                    "trailJump": self.mtm.account.trail_jump,
                    "mtmSl": self.mtm.account.mtm_sl,
                },
                "strategy": {
                    "enabled": self.mtm.strategy.enabled,
                    "mtmTarget": self.mtm.strategy.mtm_target,
                    "trailTrigger": self.mtm.strategy.trail_trigger,
                    "trailJump": self.mtm.strategy.trail_jump,
                    "mtmSl": self.mtm.strategy.mtm_sl,
                },
                "manual": {
                    "enabled": self.mtm.manual.enabled,
                    "mtmTarget": self.mtm.manual.mtm_target,
                    "trailTrigger": self.mtm.manual.trail_trigger,
                    "trailJump": self.mtm.manual.trail_jump,
                    "mtmSl": self.mtm.manual.mtm_sl,
                },
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StrategyConfig:
        """Deserialize from API request / saved config."""
        config = cls()

        if "index" in data:
            config.index = IndexType(data["index"])
        elif "index_config" in data and isinstance(data["index_config"], dict):
            # Legacy fallback: extract index from index_config if present
            config.index = IndexType(data["index_config"].get("index", "NIFTY"))
            
        if "broker" in data:
            config.broker = BrokerType(data["broker"])
            
        # Setup
        for field in ["expiry_dd", "expiry_mm", "expiry_yy", "start_dd", "start_mm", "start_yy", "end_dd", "end_mm", "end_yy"]:
            if field in data:
                setattr(config, field, int(data[field]))
        
        # Strikes
        if "strikes" in data and isinstance(data["strikes"], list):
            config.strikes = []
            for s_data in data["strikes"]:
                label = s_data.get("label", "S?")
                config.strikes.append(StrikeConfig(
                    label=label,
                    enabled=bool(s_data.get("enabled", False)),
                    chart=bool(s_data.get("chart", False)),
                    show_index=bool(s_data.get("show_index", True)),
                    price=float(s_data.get("price", 0)),
                    # Absent key → None → inherit the leg value, so config JSON
                    # written before per-strike overrides existed loads unchanged.
                    short_lots=_strike_override(s_data.get("shortLots"), label, "shortLots", min_value=1),
                    long_lots=_strike_override(s_data.get("longLots"), label, "longLots", min_value=1),
                    short_max_trades=_strike_override(s_data.get("shortMaxTrades"), label, "shortMaxTrades", min_value=0),
                    long_max_trades=_strike_override(s_data.get("longMaxTrades"), label, "longMaxTrades", min_value=0),
                ))

        if "strategyTag" in data:
            config.strategy_tag = data["strategyTag"]
        if "tradingMode" in data:
            config.trading_mode = data["tradingMode"]
        if "executionMode" in data:
            # Fail safe: unknown values resolve to PAPER, not LIVE.
            config.execution_mode = "LIVE" if data["executionMode"] == "LIVE" else "PAPER"
        if "timeframeMinutes" in data:
            config.timeframe_minutes = int(data["timeframeMinutes"])
        if "initialCapital" in data:
            config.initial_capital = float(data["initialCapital"])

        logic = data.get("logic") or {}
        if "calcMode" in logic:
            config.logic.calc_mode = CalcMode(logic["calcMode"])
        if "filterChop" in logic:
            config.logic.filter_chop = bool(logic["filterChop"])
        if "chopThreshold" in logic:
            config.logic.chop_threshold = float(logic["chopThreshold"])
        if "breakdownWindow" in logic:
            config.logic.breakdown_window = int(logic["breakdownWindow"])
        if "useMomentum" in logic:
            config.logic.use_momentum = bool(logic["useMomentum"])
        if "useTrend" in logic:
            config.logic.use_trend = bool(logic["useTrend"])
        if "useVwapRev" in logic:
            config.logic.use_vwap_rev = bool(logic["useVwapRev"])
        if "minReversalSize" in logic:
            config.logic.min_reversal_size = float(logic["minReversalSize"])
        if "restrictVwapScope" in logic:
            config.logic.restrict_vwap_scope = bool(logic["restrictVwapScope"])
        
        v_scope = logic.get("vwapScope") or {}
        for s in ["s1", "s2", "s3", "s4", "s5"]:
            if s in v_scope:
                setattr(config.logic.vwap_scope, s, bool(v_scope[s]))

        short = data.get("short") or {}
        if "enabled" in short:
            config.short.enabled = bool(short["enabled"])
        if "lots" in short:
            config.short.lots = int(short["lots"])
        if "maxTrades" in short:
            config.short.max_trades = int(short["maxTrades"])
        if "startTime" in short:
            config.short.start_time = str(short["startTime"])
        short_days = short.get("days") or {}
        for _d in ["mon", "tue", "wed", "thu", "fri"]:
            if _d in short_days:
                setattr(config.short.days, _d, bool(short_days[_d]))
        if "ignoreLogic" in short:
            config.short.ignore_logic = bool(short["ignoreLogic"])
        if "openingTradeMode" in short:
            _otm = str(short["openingTradeMode"]).strip().upper()
            # Defense-in-depth normalization; the PUT route rejects invalid values with 400.
            config.short.opening_trade_mode = _otm if _otm in OPENING_TRADE_MODES else "BOTH"
        if "restrictScope" in short:
            config.short.restrict_scope = bool(short["restrictScope"])
            
        s_scope = short.get("scope") or {}
        for s in ["s1", "s2", "s3", "s4", "s5"]:
            if s in s_scope:
                setattr(config.short.scope, s, bool(s_scope[s]))

        if "fixedSL" in short:
            config.short.fixed_sl = float(short["fixedSL"])
        if "fixedTarget" in short:
            config.short.fixed_target = float(short["fixedTarget"])
        if "smartSlDisable" in short:
            config.short.smart_sl_disable = bool(short["smartSlDisable"])
        if "smartSlPoints" in short:
            config.short.smart_sl_points = float(short["smartSlPoints"])

        short_tsl = short.get("trailingSL") or {}
        if "enabled" in short_tsl:
            config.short.trailing_sl.enabled = bool(short_tsl["enabled"])
        if "activation" in short_tsl:
            config.short.trailing_sl.activation_points = float(short_tsl["activation"])
        if "distance" in short_tsl:
            config.short.trailing_sl.trailing_distance = float(short_tsl["distance"])

        short_te = short.get("timeExit") or {}
        if "enabled" in short_te:
            config.short.time_exit_enabled = bool(short_te["enabled"])
        if "hour" in short_te:
            config.short.time_exit_hour = int(short_te["hour"])
        if "minute" in short_te:
            config.short.time_exit_minute = int(short_te["minute"])

        lng = data.get("long") or {}
        if "enabled" in lng:
            config.long.enabled = bool(lng["enabled"])
        if "lots" in lng:
            config.long.lots = int(lng["lots"])
        if "maxTrades" in lng:
            config.long.max_trades = int(lng["maxTrades"])
        if "startTime" in lng:
            config.long.start_time = str(lng["startTime"])
        long_days = lng.get("days") or {}
        for _d in ["mon", "tue", "wed", "thu", "fri"]:
            if _d in long_days:
                setattr(config.long.days, _d, bool(long_days[_d]))
        if "ignoreLogic" in lng:
            config.long.ignore_logic = bool(lng["ignoreLogic"])
        if "openingTradeMode" in lng:
            _otm = str(lng["openingTradeMode"]).strip().upper()
            config.long.opening_trade_mode = _otm if _otm in OPENING_TRADE_MODES else "BOTH"
        if "adxThreshold" in lng:
            config.long.adx_threshold = float(lng["adxThreshold"])
        if "strictEntry" in lng:
            config.long.strict_entry = bool(lng["strictEntry"])
        if "restrictScope" in lng:
            config.long.restrict_scope = bool(lng["restrictScope"])
            
        l_scope = lng.get("scope") or {}
        for s in ["s1", "s2", "s3", "s4", "s5"]:
            if s in l_scope:
                setattr(config.long.scope, s, bool(l_scope[s]))

        if "fixedSL" in lng:
            config.long.fixed_sl = float(lng["fixedSL"])
        if "fixedTarget" in lng:
            config.long.fixed_target = float(lng["fixedTarget"])

        long_tsl = lng.get("trailingSL") or {}
        if "enabled" in long_tsl:
            config.long.trailing_sl.enabled = bool(long_tsl["enabled"])
        if "activation" in long_tsl:
            config.long.trailing_sl.activation_points = float(long_tsl["activation"])
        if "distance" in long_tsl:
            config.long.trailing_sl.trailing_distance = float(long_tsl["distance"])

        long_te = lng.get("timeExit") or {}
        if "enabled" in long_te:
            config.long.time_exit_enabled = bool(long_te["enabled"])
        if "hour" in long_te:
            config.long.time_exit_hour = int(long_te["hour"])
        if "minute" in long_te:
            config.long.time_exit_minute = int(long_te["minute"])

        visuals = data.get("visuals") or {}
        if "mainTable" in visuals:
            config.visuals.main_table = str(visuals["mainTable"])
        if "pnlTable" in visuals:
            config.visuals.pnl_table = str(visuals["pnlTable"])
        if "showRegime" in visuals:
            config.visuals.show_regime = bool(visuals["showRegime"])
        if "showIndReg" in visuals:
            config.visuals.show_ind_reg = bool(visuals["showIndReg"])
        if "showTMode" in visuals:
            config.visuals.show_t_mode = bool(visuals["showTMode"])
        if "showTType" in visuals:
            config.visuals.show_t_type = bool(visuals["showTType"])
        if "showSupertrend" in visuals:
            config.visuals.show_supertrend = bool(visuals["showSupertrend"])
        if "supertrendFactor" in visuals:
            config.visuals.supertrend_factor = float(visuals["supertrendFactor"])
        if "supertrendPeriod" in visuals:
            config.visuals.supertrend_period = int(visuals["supertrendPeriod"])
        if "showEma20" in visuals:
            config.visuals.show_ema20 = bool(visuals["showEma20"])
        if "emaPeriod" in visuals:
            config.visuals.ema_period = max(1, int(visuals["emaPeriod"]))
        if "showVwap" in visuals:
            config.visuals.show_vwap = bool(visuals["showVwap"])
        if "showVwma" in visuals:
            config.visuals.show_vwma = bool(visuals["showVwma"])
        if "vwmaLength" in visuals:
            config.visuals.vwma_length = int(visuals["vwmaLength"])
        if "showMomentumLabels" in visuals:
            config.visuals.show_momentum_labels = bool(visuals["showMomentumLabels"])
        if "showDirectionalLabels" in visuals:
            config.visuals.show_directional_labels = bool(visuals["showDirectionalLabels"])

        risk = data.get("risk") or {}
        if "maxDailyLoss" in risk:
            config.risk.max_daily_loss = float(risk["maxDailyLoss"])
        if "maxConsecutiveLosses" in risk:
            config.risk.max_consecutive_losses = int(risk["maxConsecutiveLosses"])
        if "staleDataHaltSec" in risk:
            config.risk.stale_data_halt_sec = int(risk["staleDataHaltSec"])
        if "maxRevisionsHalt" in risk:
            config.risk.max_revisions_halt = int(risk["maxRevisionsHalt"])
        if "apiStabilityHalt" in risk:
            config.risk.api_stability_halt = bool(risk["apiStabilityHalt"])

        slippage = data.get("slippage") or {}
        if "mode" in slippage:
            from app.strategy.types import SlippageMode
            config.slippage.mode = SlippageMode(slippage["mode"])
        if "fixedPoints" in slippage:
            config.slippage.fixed_points = float(slippage["fixedPoints"])
        if "percentage" in slippage:
            config.slippage.percentage = float(slippage["percentage"])
        if "volMultiplier" in slippage:
            config.slippage.vol_multiplier = float(slippage["volMultiplier"])

        mtm = data.get("mtm") or {}
        # Backward compat: old flat format has "enabled" at root with no nested "account"
        if "enabled" in mtm and "account" not in mtm:
            config.mtm.account = ScopedMtmConfig(
                enabled=bool(mtm.get("enabled", False)),
                mtm_target=float(mtm["mtmTarget"]) if "mtmTarget" in mtm else 50000.0,
                trail_trigger=float(mtm["trailTrigger"]) if "trailTrigger" in mtm else 50000.0,
                trail_jump=max(1.0, float(mtm["trailJump"])) if "trailJump" in mtm else 10000.0,
                mtm_sl=float(mtm["mtmSl"]) if "mtmSl" in mtm else 20000.0,
            )
            # strategy and manual remain as defaults (disabled)
        else:
            for _scope_name in ("account", "strategy", "manual"):
                _scope_data = mtm.get(_scope_name) or {}
                _scope_obj: ScopedMtmConfig = getattr(config.mtm, _scope_name)
                if "enabled" in _scope_data:
                    _scope_obj.enabled = bool(_scope_data["enabled"])
                if "mtmTarget" in _scope_data:
                    _v = _scope_data["mtmTarget"]
                    _scope_obj.mtm_target = float(_v) if _v is not None else None
                if "trailTrigger" in _scope_data:
                    _v = _scope_data["trailTrigger"]
                    _scope_obj.trail_trigger = float(_v) if _v is not None else None
                if "trailJump" in _scope_data:
                    _v = _scope_data["trailJump"]
                    _scope_obj.trail_jump = (max(1.0, float(_v)) if _v is not None else None)
                if "mtmSl" in _scope_data:
                    _scope_obj.mtm_sl = float(_scope_data["mtmSl"])

        return config

    @staticmethod
    def _get_path(index: IndexType) -> str:
        import os
        data_dir = "data"
        if not os.path.exists(data_dir):
            os.makedirs(data_dir)
        return os.path.join(data_dir, f"strategy_config_{index.value.lower()}.json")

    def save_to_disk(self):
        """Save the current configuration to disk."""
        import json
        path = self._get_path(self.index)
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=4)

    @classmethod
    def load_from_disk(cls, index: IndexType) -> StrategyConfig:
        """Load configuration from disk or return default if not found."""
        import json
        import os
        path = cls._get_path(index)
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    data = json.load(f)
                return cls.from_dict(data)
            except Exception:
                pass
        return cls(index=index)
