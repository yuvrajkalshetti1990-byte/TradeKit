"""
Exit Engine — exact Pine Script exit priority parity.

Short exit priority (checked in order, first match wins):
1. Time Exit (isHardExitShort)
2. Target Hit (fixedTarget > 0 AND low <= ep - target)
3. Smart Guard Exit (TSL trigger met AND close > EMA AND close > VWMA)
4. TSL Hit (profit from ll >= trigger AND high >= ll + dist)
5. Smart SL Disable (profit >= points → set slSafe, NO exit)
6. Fixed SL Hit (high >= ep + SL AND NOT slSafe)
7. Buy signal reversal exit (buy_cond is True)

Long exit priority:
1. Time Exit (isHardExitLong)
2. Target Hit
3. Fixed SL Hit
4. TSL Hit
5. Structure Break (close < EMA AND close < VWMA AND close < VWAP)
6. Panic Exit (close < VWAP AND VWAP < VWMA)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("Asia/Kolkata")


@dataclass
class ExitResult:
    """Result of exit check."""
    should_exit: bool = False
    reason: str = ""
    pnl_points: float = 0.0


def check_short_exit(
    lSig: int,
    ep: float | None,
    ll: float | None,
    sl_safe: bool,
    # Current bar OHLC
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    # Overlays
    ema: float,
    vwma: float,
    # Config
    fixed_sl: float,
    fixed_target: float,
    disable_sl_en: bool,
    disable_sl_pts: float,
    use_tsl: bool,
    tsl_trigger: float,
    tsl_dist: float,
    use_hard_exit: bool,
    hard_exit_hour: int,
    hard_exit_min: int,
    # State
    current_time: datetime,
    buy_cond: bool,
    overlays_current_session: bool = True,
    risk_close: float | None = None,
    risk_high: float | None = None,
    risk_low: float | None = None,
) -> tuple[ExitResult, float | None, bool]:
    """
    Check short exit conditions in exact Pine Script priority order.

    ``risk_close``/``risk_high``/``risk_low`` (Fix B) — the price series the RISK
    controls measure: fixed target, TSL, smart-SL-disable, fixed SL, ll tracking
    and the returned pnl. For a single-leg (CE_ONLY/PE_ONLY) opening trade this is
    that LEG's series, because ``ep`` is leg-anchored and comparing it against the
    combined straddle's high/low fires false stops. Structure/panic/smart-guard/
    signal exits are NOT risk controls and always use ``bar_close`` (combined
    synthetic) — they are Pine signal-structure on the straddle series.
    All three default to None -> fall back to bar_*, i.e. byte-identical to
    pre-Fix-B for every straddle trade and every existing caller.

    ``overlays_current_session`` (Fix A) — False when ``ema``/``vwma`` were
    computed from a bar belonging to a PREVIOUS session, which is the case for
    every tick between 09:15:00 and the first current-session bar close (09:18).
    Overlay-derived exits are suppressed while it is False; price-derived exits
    (target, TSL, fixed SL, time exit, signal reversal) always run. Default True
    keeps the candle path byte-identical.

    Returns: (exit_result, updated_ll, updated_sl_safe)
    """
    if lSig != -1 or ep is None:
        return ExitResult(), ll, sl_safe

    ist = current_time.astimezone(MARKET_TZ) if current_time.tzinfo else current_time

    # Fix B — risk series (defaults to the combined bar = pre-Fix-B behavior).
    r_close = bar_close if risk_close is None else risk_close
    r_high = bar_high if risk_high is None else risk_high
    r_low = bar_low if risk_low is None else risk_low

    # 1. Time Exit
    if use_hard_exit:
        is_hard = ist.hour > hard_exit_hour or (
            ist.hour == hard_exit_hour and ist.minute >= hard_exit_min
        )
        if is_hard:
            pnl = ep - _nz(r_close)
            return ExitResult(True, "TIME_EXIT", pnl), ll, False

    # Update ll tracking (risk series — ll feeds the TSL comparison against ep)
    if ll is None:
        ll = r_low
    else:
        ll = min(ll, r_low)

    # 2. Target Hit: low <= ep - target
    if fixed_target > 0 and r_low <= (ep - fixed_target):
        pnl = fixed_target  # ep - (ep - target) = target
        return ExitResult(True, "FIXED_TARGET", pnl), ll, False

    # 3. Smart Guard Exit: TSL trigger met AND close > EMA AND close > VWMA
    #    Overlay-derived — suppressed while ema/vwma are previous-session (Fix A).
    #    Structure-based, so it compares the COMBINED close against the overlays.
    tsl_trigger_met = use_tsl and (ep - ll) >= tsl_trigger
    if overlays_current_session and tsl_trigger_met and bar_close > ema and bar_close > vwma:
        pnl = ep - _nz(r_close)
        return ExitResult(True, "SMART_EXIT", pnl), ll, False

    # 4. TSL Hit: profit from ll >= trigger AND high >= ll + dist
    if use_tsl and (ep - ll) >= tsl_trigger and r_high >= (ll + tsl_dist):
        pnl = ep - (ll + tsl_dist)
        return ExitResult(True, "TRAILING_SL", pnl), ll, False

    # 5. Smart SL Disable: set flag, do NOT exit
    if disable_sl_en and (ep - r_low) >= disable_sl_pts:
        sl_safe = True

    # 6. Fixed SL Hit: high >= ep + SL AND NOT slSafe
    if fixed_sl > 0 and r_high >= (ep + fixed_sl) and not sl_safe:
        pnl = -(fixed_sl)  # ep - (ep + SL) = -SL
        return ExitResult(True, "FIXED_SL", pnl), ll, False

    # 7. Buy signal reversal exit
    #    Signal-triggered (combined series decides IF); pnl is still booked on the
    #    held instrument, hence r_close.
    if buy_cond:
        pnl = ep - _nz(r_close)
        return ExitResult(True, "SIGNAL_EXIT", pnl), ll, False

    return ExitResult(), ll, sl_safe


def check_long_exit(
    lSigLong: int,
    epLong: float | None,
    hh: float | None,
    # Current bar OHLC
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    # Overlays
    ema: float,
    vwap: float,
    vwma: float,
    # Config
    long_fixed_sl: float,
    long_target: float,
    use_long_tsl: bool,
    tsl_long_trigger: float,
    tsl_long_dist: float,
    use_hard_exit: bool,
    hard_exit_hour: int,
    hard_exit_min: int,
    # State
    current_time: datetime,
    panic_long: bool,
    overlays_current_session: bool = True,
    risk_close: float | None = None,
    risk_high: float | None = None,
    risk_low: float | None = None,
) -> tuple[ExitResult, float | None]:
    """
    Check long exit conditions in exact Pine Script priority order.

    ``risk_close``/``risk_high``/``risk_low`` (Fix B) — the price series the RISK
    controls measure: target, fixed SL, TSL, hh tracking and the returned pnl.
    For a single-leg (CE_ONLY/PE_ONLY) opening trade this is that LEG's series,
    because ``epLong`` is leg-anchored. Structure break and panic keep using
    ``bar_close`` (combined synthetic) against the overlays. All default to None
    -> fall back to bar_*, byte-identical to pre-Fix-B.

    ``overlays_current_session`` (Fix A) — False when ``ema``/``vwma``/``vwap``
    were computed from a bar belonging to a PREVIOUS session. Between 09:15:00
    and the first current-session bar close (09:18) no current-session bar
    exists, so a market-open (ignore_logic) long was evaluated against the
    PREVIOUS session's overlays: STRUCTURE_BREAK fired deterministically on the
    first tick after entry, killing every forced long in ~0.2-12s (prod RCA
    2026-08-10, S5 PE, 224ms lifetime). ignore_logic bypasses this exact filter
    at ENTRY (entry_engine ``strVal``), so applying it as an EXIT on stale
    overlays made the entry and exit gates contradict each other.

    Suppresses ONLY the overlay-derived exits (structure break, panic). Target,
    fixed SL, TSL and time exit always run — real protection is never off.
    Default True keeps the candle path byte-identical.

    Returns: (exit_result, updated_hh)
    """
    if lSigLong != 2 or epLong is None:
        return ExitResult(), hh

    ist = current_time.astimezone(MARKET_TZ) if current_time.tzinfo else current_time

    # Fix B — risk series (defaults to the combined bar = pre-Fix-B behavior).
    r_close = bar_close if risk_close is None else risk_close
    r_high = bar_high if risk_high is None else risk_high
    r_low = bar_low if risk_low is None else risk_low

    # Update hh tracking (risk series — hh feeds the TSL comparison against epLong)
    if hh is None:
        hh = r_high
    else:
        hh = max(hh, r_high)

    # Collect all exit conditions
    cond_hard = use_hard_exit and (
        ist.hour > hard_exit_hour
        or (ist.hour == hard_exit_hour and ist.minute >= hard_exit_min)
    )
    cond_tgt = long_target > 0 and r_high >= epLong + long_target
    cond_sl = long_fixed_sl > 0 and r_low <= epLong - long_fixed_sl
    cond_tsl = (
        use_long_tsl
        and (hh - epLong) >= tsl_long_trigger
        and r_low <= hh - tsl_long_dist
    )
    # Overlay-derived — suppressed while ema/vwma/vwap are previous-session (Fix A).
    cond_str = (overlays_current_session
                and bar_close < ema and bar_close < vwma and bar_close < vwap)
    cond_panic = overlays_current_session and panic_long

    if not (cond_hard or cond_tgt or cond_sl or cond_tsl or cond_str or cond_panic):
        return ExitResult(), hh

    # Determine P&L and reason following Pine's priority (pnl on the held instrument)
    pnl = _nz(r_close) - epLong
    reason = ""

    if cond_tgt:
        pnl = long_target
        reason = "FIXED_TARGET"
    elif cond_sl:
        pnl = -(long_fixed_sl)
        reason = "FIXED_SL"
    elif cond_tsl:
        pnl = (hh - tsl_long_dist) - epLong
        reason = "TRAILING_SL"
    elif cond_str:
        reason = "STRUCTURE_BREAK"
    elif cond_hard:
        reason = "TIME_EXIT"
    elif cond_panic:
        reason = "PANIC_EXIT"

    return ExitResult(True, reason, pnl), hh


def _nz(v: float | None, default: float = 0.0) -> float:
    return v if v is not None else default
