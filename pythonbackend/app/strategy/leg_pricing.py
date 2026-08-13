"""Leg-aware price resolution for STRATEGY trades (Opening Trade Mode).

Strategy twin of manual_price_resolver.resolve_manual_ltp, keyed off the
trade's OptionType instead of manual instrument_type/leg fields.

Feature: docs/AUDIT_SINGLE_LEG_STRIKE_SELECTION.md (v2.1, Revision R5) and
docs/IMPL_PLAN_OPENING_TRADE_MODE.md (Phase 2.1).

Price ownership:
    OptionType.STR → strike.close            (combined CE+PE synthetic — today's behavior)
    OptionType.CE  → strike.ce_close
    OptionType.PE  → strike.pe_close

Forced (tick-path, ignore_logic exact-time) opening entry:
    OptionType.STR → ce_first_session_ltp + pe_first_session_ltp (both required)
    OptionType.CE  → ce_first_session_ltp
    OptionType.PE  → pe_first_session_ltp

Fail-closed: returns None when the relevant price is missing or <= 0. NEVER
falls back to the combined close for a single-leg trade (and vice versa).
Pure functions over the StrikeState duck-type; no runner/execution imports.
"""

from __future__ import annotations

from typing import Any

from app.strategy.types import OptionType


def _pos(value: Any) -> float | None:
    """Return float(value) when it is a positive number, else None."""
    try:
        if value is not None and float(value) > 0:
            return float(value)
    except (TypeError, ValueError):
        pass
    return None


def resolve_trade_price(strike: Any, option_type: OptionType) -> float | None:
    """Current/settlement price for a strategy trade by its instrument.

    STR -> strike.close (combined synthetic); CE -> strike.ce_close;
    PE -> strike.pe_close. Fail-closed None when unavailable/<=0.
    """
    if strike is None:
        return None
    if option_type is OptionType.CE:
        return _pos(getattr(strike, "ce_close", None))
    if option_type is OptionType.PE:
        return _pos(getattr(strike, "pe_close", None))
    # STR (and any future/unknown value fails toward today's combined behavior)
    return _pos(getattr(strike, "close", None))


def resolve_exit_price(strike: Any, trade: Any, default: float,
                       *, fallback_option_type: Any = None) -> float:
    """Settlement (exit) price for a strategy trade.

    STR / unknown → ``default`` (the caller's existing ``strike.close`` value) —
    byte-identical to pre-feature behavior.
    CE/PE → the leg's close; if momentarily unavailable, fall back to the
    trade's ``current_price`` (kept leg-fresh by the MTM tick sync) so
    must-complete exits (square-off, kill switch) always book; final fallback
    is ``default``.

    C6 Phase 3 — ``fallback_option_type`` is consulted when ``trade`` is None.
    Callers look the trade up in the in-memory ``state.active_trades`` list, which is
    rebuilt only on CRASH_RECOVERY; a miss used to settle straight at ``default``,
    i.e. a CE-only trade booked at the COMBINED straddle close — roughly double its
    real exit price. Pass ``strike.active_option_type`` (the persisted mirror of the
    open trade's instrument) so the shape survives that miss.

    IMPORTANT ORDERING: the exit paths reset ``strike.active_option_type`` to "STR" as
    part of going flat, and several do so BEFORE calling this. Capture the value at the
    top of the exit routine, before any state reset, or the fallback reads "STR" and
    does nothing.
    """
    ot = getattr(trade, "option_type", None) if trade is not None else None
    if ot is None:
        raw = getattr(fallback_option_type, "value", fallback_option_type)
        if isinstance(raw, str) and raw.strip().upper() in ("CE", "PE"):
            ot = OptionType.CE if raw.strip().upper() == "CE" else OptionType.PE
    if ot in (OptionType.CE, OptionType.PE):
        px = resolve_trade_price(strike, ot)
        if px is not None:
            return px
        cp = _pos(getattr(trade, "current_price", None))
        if cp is not None:
            return cp
    return default


def resolve_risk_ohlc(
    option_type: Any,
    *,
    combined: tuple[float, float, float],
    ce: tuple[float, float, float],
    pe: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Select the (close, high, low) series the RISK controls run on (Fix B).

    Fixed SL, fixed target, trailing SL, smart-SL-disable and ll/hh tracking must
    measure the instrument actually held:

        STR (or None/unknown) -> ``combined``  (byte-identical to pre-Fix-B)
        CE                    -> ``ce``
        PE                    -> ``pe``

    Structure break, panic, smart-guard and signal exits are NOT risk controls —
    they are Pine signal-structure on the synthetic straddle series and keep using
    the combined close regardless of this selection.

    Fail-safe: a leg triple carrying a non-positive close falls back to
    ``combined``. A leg-anchored ep compared against a zero leg high/low would
    fire an instant false SL (combined 250 vs PE ep 221), so an unavailable leg
    price must never reach the risk comparison.
    """
    # Accepts an OptionType or its plain-string value ("CE"/"PE"/"STR") — StrikeState
    # persists the string form, callers hold the enum.
    ot = getattr(option_type, "value", option_type)
    if ot == "CE" and _pos(ce[0]) is not None:
        return ce
    if ot == "PE" and _pos(pe[0]) is not None:
        return pe
    return combined


def select_leg_ltp(option_type: OptionType, ce_ltp: Any, pe_ltp: Any) -> float | None:
    """Select the opening-entry price from a captured CE/PE LTP pair.

    Used by the tick-path forced entry (MarketOpenEntryService), which prices
    from the exact LTPs captured at execution rather than strike state.

    STR -> ce_ltp + pe_ltp (both required — identical to the pre-feature sum);
    CE -> ce_ltp; PE -> pe_ltp. Fail-closed None. Caller applies rounding.
    """
    ce = _pos(ce_ltp)
    pe = _pos(pe_ltp)
    if option_type is OptionType.CE:
        return ce
    if option_type is OptionType.PE:
        return pe
    if ce is not None and pe is not None:
        return ce + pe
    return None
