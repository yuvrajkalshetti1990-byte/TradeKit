"""
Per-strike state machine — exact Pine Script parity.

Each strike (S1–S5) maintains independent state for:
- Short position tracking (lSig)
- Long position tracking (lSigLong)
- Entry/exit prices and times
- Lowest low / highest high for TSL
- Banked P&L points
- SL-safe flag
- Trade counters per strike per day

This is a 1:1 mapping of Pine Script's per-strike var declarations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.strategy.types import IndicatorSnapshot, StrikeLabel


@dataclass
class StrikeState:
    """
    Per-strike state — maps exactly to Pine Script vars for one strike.

    Pine equivalents:
        lSig1      → lSig          (0=flat, -1=short active)
        lSigLong1  → lSigLong      (0=flat, 2=long active)
        ep1        → ep            (short entry price)
        epLong1    → epLong        (long entry price)
        et1        → et            (entry time)
        xt1        → xt            (exit time)
        banked1    → banked        (realized P&L in points)
        ll1        → ll            (lowest low since short entry)
        hh1        → hh            (highest high since long entry)
        slSafe1    → sl_safe       (smart SL disable flag)
        isLong1    → is_long       (direction flag)
        trig1      → trig          (trigger string)
        cntShort1  → cnt_short     (short trade count today)
        cntLong1   → cnt_long      (long trade count today)
    """
    label: StrikeLabel = StrikeLabel.S3
    strike_price: float = 0.0

    # Position state
    lSig: int = 0          # 0=flat, -1=short active
    lSigLong: int = 0      # 0=flat, 2=long active
    ep: float | None = None       # short entry price
    epLong: float | None = None   # long entry price
    et: datetime | None = None    # entry time
    xt: datetime | None = None    # exit time
    banked: float = 0.0           # realized P&L points (accumulated)
    ll: float | None = None       # lowest low (TSL tracking for short)
    hh: float | None = None       # highest high (TSL tracking for long)
    sl_safe: bool = False         # smart SL disable flag
    trailing_sl_active: bool = False  # TSL trigger crossed; used for crash-recovery restoration
    is_long: bool = False         # direction flag for P&L calc
    # Prevents repeated forced entries when ignore_logic=True; set True after first forced entry, reset daily.
    forced_entry_used: bool = False
    trig: str = "—"               # trigger description
    current_trade_id: str | None = None  # tracks the database ID of the active trade

    # Trade counters (per day)
    cnt_short: int = 0
    cnt_long: int = 0

    # Regime Tracking
    current_regime: str = "SIDEWAYS"
    prev_regime: str = "SIDEWAYS"

    # Latest candle OHLC for this strike's straddle
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0

    # Intra-bar tick tracking for tick-authority execution controls.
    # Reset to None when a new candle is received in _update_strike_data().
    # None means "no valid quote received yet this bar" — exit/entry logic must guard against it.
    # tick_high tracks running intra-bar high (used for Fixed TGT, TSL on long).
    # tick_low tracks running intra-bar low (used for Fixed SL, Smart SL Disable, TSL on short).
    tick_high: float | None = None
    tick_low: float | None = None

    # Fix B — per-leg intra-bar tick extremes. Same lifecycle and None-semantics as
    # tick_high/tick_low above (reset in daily_reset() and on each new candle). Used
    # ONLY when the active trade is single-leg (CE_ONLY / PE_ONLY opening trade): a
    # leg-anchored ep must be compared against that leg's own high/low, never the
    # combined straddle's. STR trades never read these.
    ce_tick_high: float | None = None
    ce_tick_low: float | None = None
    pe_tick_high: float | None = None
    pe_tick_low: float | None = None

    # Phase 1 tick-freshness gate flag. TRANSIENT / runtime-derived: recomputed every
    # tick by the runner (CE or PE tick older than TICK_TRADE_BLOCK_SEC → True). NOT
    # serialized (intentionally absent from to_dict/from_dict) and reset each new day.
    tick_stale: bool = False

    # Per-leg session validity: True once the leg has received a WS tick whose
    # last_traded_time >= 09:15 IST today. Prevents forced entry on WS subscription
    # snapshots that carry yesterday's LTP for options not yet traded in the new session.
    ce_session_tick_valid: bool = False
    pe_session_tick_valid: bool = False

    # First valid session tick per leg — frozen at the exact moment session validity
    # first clears (ltt >= 09:15, vol > 0, ltp > 0). Used by forced 09:15 entry to
    # compute entry_price from the opening straddle tick rather than the drifted
    # latest LTP at the moment both legs' guards clear.
    ce_first_session_ltp: float | None = None
    ce_first_session_ltt: int = 0
    ce_first_session_vol: int = 0
    ce_first_session_seen_at: str | None = None
    pe_first_session_ltp: float | None = None
    pe_first_session_ltt: int = 0
    pe_first_session_vol: int = 0
    pe_first_session_seen_at: str | None = None

    # Day open values
    day_open: float | None = None
    ce_day_open: float | None = None
    pe_day_open: float | None = None
    # Source priority (highest trust first):
    #   "LIVE_TICK_0915_CONFIRMED"  — first valid in-window 09:15 session tick (per-leg); primary
    #   "FINALIZED_CANDLE_0915"     — finalized exact 09:15 candle (authoritative fallback)
    #   "FINALIZED_CANDLE_0915_RECOVERY" / "FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN"
    #   "REST_CANDLE_0915" / "REST_CONFIRMED_TICK_MATCH"
    #   "BROKER_OPTION_OPEN_0915"             — broker open_price corroborated by the finalized
    #                                            09:15 candle (confirmed=True, reliable)
    #   "BROKER_OPTION_OPEN_0915_PROVISIONAL" — broker open_price not yet corroborated; VALUE is
    #                                            displayed but confirmed=False (openReliable=false)
    #   "OPEN_PENDING_BROKER_OPTION_OPEN" | None — not yet available
    day_open_source: str | None = None
    day_open_timestamp: str | None = None   # ISO string when anchor was set
    day_open_confirmed: bool = False        # True only for a genuinely confirmed/corroborated source
    day_open_mismatch: bool = False         # True if a finalized candle corrected a divergent prior anchor

    # Latest CE/PE close (for regime/tType calc)
    ce_close: float = 0.0
    pe_close: float = 0.0

    # Fix B — per-leg bar extremes from the current candle (mirrors high/low, which
    # are the combined straddle's). Sourced from align_and_build_straddle(); 0.0
    # until the first candle carrying them arrives. Candle-path risk controls for a
    # single-leg trade read these; STR trades never do.
    ce_high: float = 0.0
    ce_low: float = 0.0
    pe_high: float = 0.0
    pe_low: float = 0.0

    # Fix B — instrument of the CURRENTLY OPEN trade on this strike. Drives which
    # price series the risk controls (fixed SL / target / TSL) and current_pnl_points
    # measure. STR while flat and for every straddle trade, so all pre-Fix-B behavior
    # is unchanged. Set at entry, cleared on exit/flat/daily reset, persisted so a
    # restart rebuilds the identical risk anchor.
    active_option_type: str = "STR"

    # Per-strike indicators
    indicators: IndicatorSnapshot = field(default_factory=IndicatorSnapshot)
    prev_indicators: IndicatorSnapshot | None = None
    prev2_indicators: IndicatorSnapshot | None = None

    # Per-strike overlays (EMA, VWAP, VWMA) — needed for signal/exit logic
    ema: float | None = None
    vwap: float | None = None
    vwma: float | None = None

    # Per-strike candle buffer for indicator computation
    candle_buffer: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_flat(self) -> bool:
        """True if no position (neither short nor long)."""
        return self.lSig == 0 and self.lSigLong == 0

    @property
    def has_short(self) -> bool:
        return self.lSig == -1

    @property
    def has_long(self) -> bool:
        return self.lSigLong == 2

    @property
    def is_ready(self) -> bool:
        """True if we have valid data and indicators are fully warmed up."""
        if self.close <= 0:
            return False
        # Session anchors must be present
        if self.day_open is None or self.ce_day_open is None or self.pe_day_open is None:
            return False
        # Indicators are ready if EMA and VWMA are populated (meaning warmup is complete)
        if not self.indicators.has_values():
            return False
        return self.indicators.ema is not None and self.indicators.vwma is not None

    @property
    def current_pnl_points(self) -> float:
        """
        Running P&L in points (banked + floating).
        Matches Pine's _runPnl calculation in the P&L table.
        """
        # Fix B: float against the series the position is actually held in. ep/epLong
        # are leg-anchored for a CE_ONLY/PE_ONLY trade, so pairing them with the
        # combined close would report a meaningless spread. STR -> self.close,
        # byte-identical to pre-Fix-B.
        mark = self.close
        if self.active_option_type == "CE":
            mark = self.ce_close
        elif self.active_option_type == "PE":
            mark = self.pe_close

        run = self.banked
        if self.lSig == -1 and self.ep is not None:
            run += (self.ep - mark)
        elif self.lSigLong == 2 and self.epLong is not None:
            run += (mark - self.epLong)
        return run

    def __init__(self, label: StrikeLabel):
        self.label = label
        self.strike_price = 0.0
        self.open = 0.0
        self.high = 0.0
        self.low = 0.0
        self.close = 0.0
        self.ce_close = 0.0
        self.pe_close = 0.0
        self.indicators = IndicatorSnapshot()
        self.prev_indicators = None
        self.prev2_indicators = None
        self.candle_buffer = []
        self.daily_reset()

    def daily_reset(self) -> None:
        """
        Reset all per-day state. Called on ta.change(time("D"))!=0.
        Matches Pine Script's daily reset block exactly.
        """
        self.lSig = 0
        self.lSigLong = 0
        self.ep = None
        self.epLong = None
        self.et = None
        self.xt = None
        self.banked = 0.0
        self.hh = None
        self.ll = None
        self.sl_safe = False
        self.trailing_sl_active = False
        self.is_long = False
        self.forced_entry_used = False
        self.trig = "—"
        self.current_trade_id = None
        self.cnt_short = 0
        self.cnt_long = 0
        self.day_open = None
        self.ce_day_open = None
        self.pe_day_open = None
        self.day_open_source = None
        self.day_open_timestamp = None
        self.day_open_confirmed = False
        self.day_open_mismatch = False
        self.prev_ohlc = None
        self.candle_buffer.clear()
        self.prev_indicators = None
        self.tick_high = None
        self.tick_low = None
        self.ce_tick_high = None
        self.ce_tick_low = None
        self.pe_tick_high = None
        self.pe_tick_low = None
        self.ce_high = 0.0
        self.ce_low = 0.0
        self.pe_high = 0.0
        self.pe_low = 0.0
        self.active_option_type = "STR"
        self.tick_stale = False
        self.ce_session_tick_valid = False
        self.pe_session_tick_valid = False
        self.ce_first_session_ltp = None
        self.ce_first_session_ltt = 0
        self.ce_first_session_vol = 0
        self.ce_first_session_seen_at = None
        self.pe_first_session_ltp = None
        self.pe_first_session_ltt = 0
        self.pe_first_session_vol = 0
        self.pe_first_session_seen_at = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize for API responses."""
        return {
            "label": self.label.value,
            "strikePrice": self.strike_price,
            "lSig": self.lSig,
            "lSigLong": self.lSigLong,
            "ep": self.ep,
            "epLong": self.epLong,
            "entryTime": self.et.isoformat() if self.et else None,
            "exitTime": self.xt.isoformat() if self.xt else None,
            "banked": round(self.banked, 2),
            "pnlPoints": round(self.current_pnl_points, 2),
            "slSafe": self.sl_safe,
            "isLong": self.is_long,
            "forcedEntryUsed": self.forced_entry_used,
            "trig": self.trig,
            "cntShort": self.cnt_short,
            "cntLong": self.cnt_long,
            "close": round(self.close, 2),
            "dayOpen": self.day_open,
            "ceDayOpen": self.ce_day_open,
            "peDayOpen": self.pe_day_open,
            "dayOpenSource": self.day_open_source,
            "dayOpenTimestamp": self.day_open_timestamp,
            "dayOpenConfirmed": self.day_open_confirmed,
            "dayOpenMismatch": self.day_open_mismatch,
            "ceClose": round(self.ce_close, 2),
            "peClose": round(self.pe_close, 2),
            # Fix B — persisted so a restart rebuilds the identical risk anchor for a
            # single-leg position (recovery_service sets ep/epLong from the leg-priced
            # trade row; without this the series selector would fall back to STR).
            "activeOptionType": self.active_option_type,
            "currentTradeId": self.current_trade_id,
            "prevOhlc": self.prev_ohlc,
            "indicators": self.indicators.to_dict() if self.indicators else None,
            "prevIndicators": self.prev_indicators.to_dict() if self.prev_indicators else None,
            "prev2Indicators": self.prev2_indicators.to_dict() if self.prev2_indicators else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StrikeState":
        """Rehydrate from dictionary (DB or API)."""
        from app.strategy.types import StrikeLabel
        label = StrikeLabel(data["label"])
        state = cls(label=label)
        state.strike_price = data.get("strikePrice", 0.0)
        
        state.lSig = data.get("lSig", 0)
        state.lSigLong = data.get("lSigLong", 0)
        state.ep = data.get("ep")
        state.epLong = data.get("epLong")
        # Fix B — pre-Fix-B rows have no key; "STR" keeps their behavior unchanged.
        state.active_option_type = data.get("activeOptionType") or "STR"
        
        if data.get("entryTime"):
            state.et = datetime.fromisoformat(data["entryTime"])
        if data.get("exitTime"):
            state.xt = datetime.fromisoformat(data["exitTime"])
            
        state.banked = data.get("banked", 0.0)
        state.sl_safe = data.get("slSafe", False)
        state.is_long = data.get("isLong", False)
        state.forced_entry_used = data.get("forcedEntryUsed", False)
        state.trig = data.get("trig", "—")
        state.cnt_short = data.get("cntShort", 0)
        state.cnt_long = data.get("cntLong", 0)
        state.day_open = data.get("dayOpen")
        state.ce_day_open = data.get("ceDayOpen")
        state.pe_day_open = data.get("peDayOpen")
        state.day_open_source = data.get("dayOpenSource")
        state.day_open_timestamp = data.get("dayOpenTimestamp")
        state.day_open_confirmed = data.get("dayOpenConfirmed", False)
        state.day_open_mismatch = data.get("dayOpenMismatch", False)
        state.prev_ohlc = data.get("prevOhlc")
        
        ind_data = data.get("indicators")
        if ind_data:
            from app.strategy.types import IndicatorSnapshot, RecursiveState
            rec_data = ind_data.get("recursiveState", {})
            state.indicators = IndicatorSnapshot(
                rsi=ind_data.get("rsi"),
                roc=ind_data.get("roc"),
                plus_di=ind_data.get("plusDI"),
                minus_di=ind_data.get("minusDI"),
                adx=ind_data.get("adx"),
                chop=ind_data.get("chop"),
                ema=ind_data.get("ema"),
                vwap=ind_data.get("vwap"),
                vwma=ind_data.get("vwma"),
                supertrend=ind_data.get("supertrend"),
                supertrend_direction=ind_data.get("supertrendDir"),
                recursive_state=RecursiveState.from_dict(rec_data) if rec_data else RecursiveState(),
            )
            
            p_ind_data = data.get("prevIndicators")
            if p_ind_data:
                state.prev_indicators = IndicatorSnapshot.from_dict(p_ind_data)
                
            p2_ind_data = data.get("prev2Indicators")
            if p2_ind_data:
                state.prev2_indicators = IndicatorSnapshot.from_dict(p2_ind_data)
            
        return state


# Map Pine's table labels (ITM2, ITM1, ATM, OTM1, OTM2) to StrikeLabel
PINE_LABEL_MAP: dict[StrikeLabel, str] = {
    StrikeLabel.S1: "ITM2",
    StrikeLabel.S2: "ITM1",
    StrikeLabel.S3: "ATM",
    StrikeLabel.S4: "OTM1",
    StrikeLabel.S5: "OTM2",
}
