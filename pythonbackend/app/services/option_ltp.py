"""
Read-only FYERS option LTP provider — LIVE-6B preflight support.

Wraps fetch_quotes() with:
  - canonical → FYERS symbol via build_fyers_symbol (pure, no I/O)
  - optional FYERS symbol master validation
  - market session freshness classification
  - structured, fail-closed response on all error paths
  - proposed far-safe limit price for operator review (NOT a trading decision)

Hard constraints:
  - NEVER calls place_order / cancel_order / modify_order / square_off
  - NEVER wires into StrategyRunner, QTP/manual routes, or any live runtime path
  - Token access is read-only (calls existing fyers_model.fetch_quotes + get_fyers_instance)
  - Market-closed quotes are never labelled fresh
  - All error paths fail closed — no guess LTP, no silent fallback
"""

from __future__ import annotations

import math
import time
from datetime import date as _date_cls
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")

# ── Status constants ──────────────────────────────────────────────────────────
STATUS_READY = "READY"
STATUS_STALE = "STALE"
STATUS_MARKET_CLOSED = "MARKET_CLOSED"
STATUS_PROVIDER_ERROR = "PROVIDER_ERROR"
STATUS_SYMBOL_NOT_FOUND = "SYMBOL_NOT_FOUND"
STATUS_NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
STATUS_TOKEN_MISSING = "TOKEN_MISSING"
STATUS_NOT_SUPPORTED = "NOT_SUPPORTED"
# Candidate-level (pre-provider) failure: the contract is already expired.
STATUS_EXPIRED = "EXPIRED"
# Orchestrator-level aggregate statuses (never a provider status)
STATUS_BLOCKED = "BLOCKED"

PROVIDER_FYERS = "FYERS"
PROVIDER_DHAN = "DHAN"
PROVIDER_ZERODHA = "ZERODHA"
SOURCE_FYERS_REST = "FYERS_REST"
SOURCE_ZERODHA_REST = "ZERODHA_REST"

# Session states where fresh LTP is possible
_LIVE_SESSION_STATES = frozenset({"NORMAL_OPEN"})

# Default options tick for NIFTY/BANKNIFTY when master is unavailable
_DEFAULT_TICK = 0.05

# Far-safe BUY-LIMIT proposal for the supervised LIVE-6B "should-not-fill" test.
# The resting limit must sit MEANINGFULLY below LTP. A fixed tick offset alone
# (old behaviour: 10 ticks = ₹0.50) is near-market for a high-premium option
# (e.g. ₹277 LTP → ₹276.75, which would likely fill). Distance below LTP is the
# DEEPEST of three floors — a % of LTP, an absolute ₹ floor, and a minimum tick
# count — then rounded DOWN to the tick grid.
_FAR_SAFE_PCT = 0.05          # at least 5% below LTP
_FAR_SAFE_ABS_FLOOR = 5.0     # at least ₹5 below LTP
_FAR_SAFE_MIN_TICKS = 20      # at least 20 ticks below LTP
_REASON_FAR_SAFE_UNAVAILABLE = "FAR_SAFE_LIMIT_UNAVAILABLE"

# fillRiskAssessment buckets, by distance-below-LTP percentage.
_FILL_RISK_NEAR_MARKET = "FILL_LIKELY_NEAR_MARKET"   # < 1%
_FILL_RISK_POSSIBLE = "FILL_POSSIBLE"                # 1% .. < 3%
_FILL_RISK_FAR_SAFE = "FAR_SAFE_RESTING"             # >= 3%

# Phase 2: exchange-timestamp freshness. If the provider supplies the exchange
# last-trade time, an LTP older than this (during NORMAL_OPEN) is STALE even
# though the REST call itself just succeeded — a frozen upstream serving an old
# price must not read as fresh.
_EXCHANGE_STALENESS_MAX_S = 90

# Phase 2: FYERS error-code classification (trader-readable, fail-closed
# behavior unchanged). Codes not listed stay generic PROVIDER_ERROR.
_FYERS_AUTH_CODES = {-15, -16, -17}
_FYERS_INVALID_SYMBOL_CODES = {-300}
_FYERS_INVALID_INPUT_CODES = {-99}


def _classify_fyers_error(code: Any) -> tuple[str, str, str]:
    """(status, freshness_reason, operator_message) for a FYERS error code."""
    try:
        icode = int(code)
    except (TypeError, ValueError):
        return (STATUS_PROVIDER_ERROR, f"FYERS_ERROR_CODE:{code}",
                f"FYERS rejected the quote request (code={code}). Try again or "
                "check the FYERS service status.")
    if icode in _FYERS_AUTH_CODES:
        return (STATUS_TOKEN_MISSING, f"FYERS_AUTH_ERROR:{icode}",
                "FYERS token is invalid or expired — complete the daily FYERS "
                "login, then retry.")
    if icode in _FYERS_INVALID_SYMBOL_CODES:
        return (STATUS_SYMBOL_NOT_FOUND, f"FYERS_INVALID_SYMBOL:{icode}",
                "FYERS does not recognise this option symbol — verify expiry/"
                "strike and the weekly-vs-monthly symbol format.")
    if icode in _FYERS_INVALID_INPUT_CODES:
        return (STATUS_PROVIDER_ERROR, f"FYERS_INVALID_INPUT:{icode}",
                "FYERS rejected the request as invalid input (-99) — usually a "
                "malformed/unknown symbol or bad request parameters. Verify the "
                "generated symbol against the FYERS symbol master.")
    return (STATUS_PROVIDER_ERROR, f"FYERS_ERROR_CODE:{icode}",
            f"FYERS returned error code {icode}. Quote not proven — retry or "
            "check provider status.")


_OPERATOR_MESSAGES: dict[str, str] = {
    STATUS_MARKET_CLOSED: (
        "Market is not open (see sessionState) — LTP can never be proven fresh "
        "outside NORMAL_OPEN. If today should be a trading day, check the "
        "holiday/session calendar."
    ),
    STATUS_STALE: (
        "A quote was received but its exchange last-trade time is too old — "
        "the upstream feed may be frozen. Do not trust this price."
    ),
    STATUS_TOKEN_MISSING: (
        "No usable broker token for this provider — complete the daily login "
        "(FYERS dashboard login / Zerodha registry token flow) and retry."
    ),
    STATUS_SYMBOL_NOT_FOUND: (
        "The option contract could not be resolved for this provider — verify "
        "expiry, strike, option type, and the instrument master."
    ),
    STATUS_PROVIDER_ERROR: (
        "The provider returned an error or unusable response — LTP not proven. "
        "See freshnessReason/warnings for the exact cause."
    ),
    STATUS_NOT_IMPLEMENTED: (
        "This provider is not implemented yet — no quote was attempted."
    ),
    STATUS_EXPIRED: (
        "The candidate option contract has already EXPIRED — no provider was "
        "called (FYERS can still quote dead symbols, which must never produce "
        "a GO). Pick a current expiry from the instrument master."
    ),
}


def _operator_message(status: str) -> str:
    return _OPERATOR_MESSAGES.get(status, "LTP not proven — see freshnessReason.")


def _far_safe_explanation(
    ltp: float, proposed: float, distance: float, pct: float, tick: float, risk: str
) -> str:
    """Honest, risk-aware explanation. Never claims 'should not fill' for a
    near-market price."""
    base = (
        f"Proposed BUY-LIMIT {proposed} (tick {tick}) is {distance} below LTP "
        f"{ltp} ({pct}%). "
    )
    if risk == _FILL_RISK_FAR_SAFE:
        verdict = "Far-safe resting limit, unlikely to fill under normal spread."
    elif risk == _FILL_RISK_POSSIBLE:
        verdict = "Only moderately below market — fill is POSSIBLE, not far-safe."
    else:
        verdict = "Near-market, likely to fill — NOT a safe should-not-fill price."
    return base + verdict + " Safety proposal for the supervised test — NOT a trading decision."


def _exchange_age_fields(
    exchange_epoch_s: float | None, now: datetime
) -> tuple[dict[str, Any], float | None]:
    """Build {exchangeLastTradeTime, exchangeAgeSeconds} from an epoch ts."""
    if not exchange_epoch_s or exchange_epoch_s <= 0:
        return {"exchangeLastTradeTime": None, "exchangeAgeSeconds": None}, None
    ts = datetime.fromtimestamp(float(exchange_epoch_s), _IST)
    age = (now - ts).total_seconds()
    return {
        "exchangeLastTradeTime": ts.isoformat(),
        "exchangeAgeSeconds": round(age, 1),
    }, age


# ── Internal helpers ──────────────────────────────────────────────────────────

def _canonical_dict(
    underlying: str,
    exchange: str,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    strike: float,
    option_type: str,
) -> dict[str, Any]:
    full_year = expiry_yy if expiry_yy >= 2000 else 2000 + expiry_yy
    expiry_date = _date_cls(full_year, expiry_mm, expiry_dd)
    return {
        "underlying": underlying,
        "exchange": exchange,
        "expiry": expiry_date.isoformat(),
        "strike": strike,
        "optionType": option_type,
    }


def _fail_closed(
    *,
    status: str,
    provider: str,
    canonical: dict[str, Any],
    provider_symbol: str | None,
    freshness_reason: str,
    session_state: str = "UNKNOWN",
    warnings: list[str],
    source: str = SOURCE_FYERS_REST,
) -> dict[str, Any]:
    return {
        "status": status,
        "provider": provider,
        "canonical": canonical,
        "providerSymbol": provider_symbol,
        "ltp": None,
        "timestamp": None,
        "fresh": False,
        "freshnessReason": freshness_reason,
        "source": source,
        "sessionState": session_state,
        "tickSize": None,
        "proposedFarSafeLimit": None,
        "tickAligned": None,
        "distanceBelowLtp": None,
        "fillRiskAssessment": "NOT_PROVEN_MARKET_CLOSED" if status == STATUS_MARKET_CLOSED else "UNKNOWN",
        "operatorMessage": _operator_message(status),
        "warnings": warnings,
    }


def _tick_align_down(price: float, tick: float) -> float:
    return math.floor(price / tick) * tick


def _fill_risk_pct(distance_below_percent: float) -> str:
    """Classify fill risk by how far below LTP the limit sits (explicit, tested)."""
    if distance_below_percent < 1.0:
        return _FILL_RISK_NEAR_MARKET
    if distance_below_percent < 3.0:
        return _FILL_RISK_POSSIBLE
    return _FILL_RISK_FAR_SAFE


def _far_safe_limit_block(ltp: float, tick_size: float) -> dict[str, Any]:
    """Build the far-safe BUY-LIMIT proposal fields for a proven, positive LTP.

    Pure read-only math — no DB, no network, no order. Distance below LTP is the
    DEEPEST of (% of LTP, absolute ₹ floor, min ticks), rounded down to the tick
    grid. Returns the limit fields on success; on a too-low LTP that cannot yield
    a should-not-fill price above zero, returns proposedFarSafeLimit=None with
    fillRiskAssessment=FAR_SAFE_LIMIT_UNAVAILABLE (caller treats as NO-GO).
    """
    eff_tick = tick_size if tick_size and tick_size > 0 else _DEFAULT_TICK
    if not isinstance(ltp, (int, float)) or ltp <= 0:
        distance_target = _FAR_SAFE_ABS_FLOOR
        proposed = None
    else:
        distance_target = max(
            _FAR_SAFE_PCT * ltp, _FAR_SAFE_ABS_FLOOR, _FAR_SAFE_MIN_TICKS * eff_tick
        )
        proposed = _tick_align_down(ltp - distance_target, eff_tick)

    if proposed is None or proposed <= 0:
        return {
            "tickSize": eff_tick,
            "proposedFarSafeLimit": None,
            "tickAligned": False,
            "distanceBelowLtp": None,
            "distanceBelowPercent": None,
            "fillRiskAssessment": _REASON_FAR_SAFE_UNAVAILABLE,
            "farSafeLimitExplanation": (
                f"Cannot build a far-safe BUY-LIMIT above zero for LTP {ltp} "
                f"(needs at least {round(distance_target, 4)} below LTP). "
                f"{_REASON_FAR_SAFE_UNAVAILABLE}. Safety proposal only — NOT a trading decision."
            ),
            "farSafeLimitReason": _REASON_FAR_SAFE_UNAVAILABLE,
        }

    distance = round(ltp - proposed, 6)
    pct = round(distance / ltp * 100.0, 4)
    tick_ratio = proposed / eff_tick
    tick_aligned = abs(tick_ratio - round(tick_ratio)) < 1e-6
    risk = _fill_risk_pct(pct)
    return {
        "tickSize": eff_tick,
        "proposedFarSafeLimit": proposed,
        "tickAligned": tick_aligned,
        "distanceBelowLtp": distance,
        "distanceBelowPercent": pct,
        "fillRiskAssessment": risk,
        "farSafeLimitExplanation": _far_safe_explanation(
            ltp, proposed, distance, pct, eff_tick, risk),
        "farSafeLimitReason": None,
    }


# ── FYERS option LTP provider ─────────────────────────────────────────────────

def fetch_option_ltp(
    *,
    underlying: str,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    strike: float,
    option_type: str,
    validate_master: bool = True,
    use_cache: bool = False,
) -> dict[str, Any]:
    """Fetch option LTP from FYERS REST. Never places an order.

    Returns a structured result dict. Fails closed on all error paths.

    Parameters
    ----------
    underlying      : "NIFTY" / "BANKNIFTY" / "SENSEX"
    expiry_yy/mm/dd : expiry date components (yy may be 2-digit or 4-digit)
    strike          : strike price (float)
    option_type     : "CE" or "PE"
    validate_master : if True, check the FYERS symbol master before quoting
    use_cache       : passed to fetch_quotes (False = bypass 5s cache for live probe)
    """
    underlying = underlying.upper()
    option_type = option_type.upper()
    exchange = "BSE" if underlying == "SENSEX" else "NSE"

    canonical = _canonical_dict(
        underlying=underlying,
        exchange=exchange,
        expiry_yy=expiry_yy,
        expiry_mm=expiry_mm,
        expiry_dd=expiry_dd,
        strike=strike,
        option_type=option_type,
    )
    warnings: list[str] = []

    # Build FYERS symbol (pure, no I/O)
    from app.strategy.data_engine import build_fyers_symbol
    provider_symbol = build_fyers_symbol(
        index_name=underlying,
        strike_price=strike,
        opt_type=option_type,
        expiry_yy=expiry_yy,
        expiry_mm=expiry_mm,
        expiry_dd=expiry_dd,
    )

    # Session state
    session_state = "UNKNOWN"
    try:
        from app.models.market_session import compute_session_state
        session = compute_session_state(underlying)
        session_state = session.get("sessionState", "UNKNOWN")
        warnings.extend(w for w in session.get("warnings", []) if w)
    except Exception as exc:
        warnings.append(f"SESSION_STATE_ERROR:{exc!s}")

    market_open = session_state in _LIVE_SESSION_STATES

    # ── Symbol master check ───────────────────────────────────────────────────
    tick_size: float | None = None
    if validate_master:
        try:
            from app.models.symbol_master import (
                find_master_file,
                ensure_loaded as _sm_ensure_loaded,
                lookup as _sm_lookup,
            )
            master_present, master_path = find_master_file()
            if not master_present:
                warnings.append("FYERS_SYMBOL_MASTER_MISSING")
            else:
                # ensure_loaded must be called before lookup — lookup is cache-only
                _sm_ensure_loaded()
                # Strip exchange prefix for master lookup
                trading_sym = provider_symbol.split(":", 1)[-1] if ":" in provider_symbol else provider_symbol
                row = _sm_lookup(trading_sym)
                if row is None:
                    return _fail_closed(
                        status=STATUS_SYMBOL_NOT_FOUND,
                        provider=PROVIDER_FYERS,
                        canonical=canonical,
                        provider_symbol=provider_symbol,
                        freshness_reason="SYMBOL_NOT_IN_FYERS_MASTER",
                        session_state=session_state,
                        warnings=warnings + [f"SYMBOL_NOT_IN_MASTER:{trading_sym}"],
                    )
                tick_size = row.tick_size if row.tick_size > 0 else None
        except ImportError:
            warnings.append("SYMBOL_MASTER_MODULE_UNAVAILABLE")
        except Exception as exc:
            warnings.append(f"SYMBOL_MASTER_CHECK_ERROR:{exc!s}")

    # ── Token / FYERS instance check ──────────────────────────────────────────
    try:
        import app.models.fyers_model as _fm
        if not _fm._access_token:
            return _fail_closed(
                status=STATUS_TOKEN_MISSING,
                provider=PROVIDER_FYERS,
                canonical=canonical,
                provider_symbol=provider_symbol,
                freshness_reason="FYERS_TOKEN_MISSING",
                session_state=session_state,
                warnings=warnings + ["FYERS_TOKEN_MISSING"],
            )
        if _fm.get_fyers_instance() is None:
            return _fail_closed(
                status=STATUS_TOKEN_MISSING,
                provider=PROVIDER_FYERS,
                canonical=canonical,
                provider_symbol=provider_symbol,
                freshness_reason="FYERS_INSTANCE_UNAVAILABLE",
                session_state=session_state,
                warnings=warnings + ["FYERS_INSTANCE_UNAVAILABLE_OR_LOCKED_OUT"],
            )
    except Exception as exc:
        warnings.append(f"FYERS_TOKEN_CHECK_ERROR:{exc!s}")

    # ── Market-closed early return ─────────────────────────────────────────────
    # Still attempt the quote so the caller sees the raw FYERS response code
    # in the warnings, but the result is never labelled READY or fresh.
    if not market_open:
        # Attempt quote anyway for diagnostic purposes
        _diag_warnings = list(warnings)
        _diag_warnings.append(f"DIAGNOSTIC_QUOTE_SESSION_STATE:{session_state}")
        try:
            import app.models.fyers_model as _fm
            resp = _fm.fetch_quotes([provider_symbol], use_cache=False)
            if resp is None:
                _diag_warnings.append("FYERS_RESP_NONE_MARKET_CLOSED")
            elif resp.get("s") != "ok":
                _diag_warnings.append(
                    f"FYERS_ERROR_MARKET_CLOSED code={resp.get('code')} msg={resp.get('message', '')}"
                )
        except Exception:
            pass
        return _fail_closed(
            status=STATUS_MARKET_CLOSED,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason=f"MARKET_NOT_OPEN:{session_state}",
            session_state=session_state,
            warnings=_diag_warnings,
        )

    # ── Live quote fetch ──────────────────────────────────────────────────────
    observed_at: datetime | None = None
    try:
        import app.models.fyers_model as _fm
        resp = _fm.fetch_quotes([provider_symbol], use_cache=use_cache)
        observed_at = datetime.now(_IST)
    except Exception as exc:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason="FYERS_QUOTE_EXCEPTION",
            session_state=session_state,
            warnings=warnings + [f"FETCH_QUOTES_EXCEPTION:{type(exc).__name__}:{exc!s}"],
        )

    if resp is None:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason="FYERS_NULL_RESPONSE",
            session_state=session_state,
            warnings=warnings + ["FYERS_RESP_NONE"],
        )

    if resp.get("s") != "ok":
        code = resp.get("code")
        msg = resp.get("message", "")
        # Phase 2: classify known FYERS codes (-99 invalid input, -300 invalid
        # symbol, -15/-16/-17 auth) — still fail-closed, just readable.
        cls_status, cls_reason, cls_msg = _classify_fyers_error(code)
        result = _fail_closed(
            status=cls_status,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason=cls_reason,
            session_state=session_state,
            warnings=warnings + [f"FYERS_ERROR code={code} msg={msg}"],
        )
        result["operatorMessage"] = cls_msg
        return result

    # ── Parse LTP (+ exchange last-trade time when available) ────────────────
    ltp: float | None = None
    exch_tt: float | None = None
    for entry in resp.get("d", []):
        if (entry.get("n") or "").strip() == provider_symbol:
            v = entry.get("v") or {}
            raw = v.get("lp")
            if isinstance(raw, (int, float)) and float(raw) > 0:
                ltp = float(raw)
            # Exchange last-trade epoch seconds — FYERS REST "tt" field
            # (same field the strategy_runner tick guard reads).
            tt_raw = v.get("tt")
            if isinstance(tt_raw, (int, float)) and float(tt_raw) > 0:
                exch_tt = float(tt_raw)
            break

    if ltp is None:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason="LTP_NOT_FOUND_OR_NOT_POSITIVE",
            session_state=session_state,
            warnings=warnings + ["LTP_MISSING_OR_ZERO_IN_FYERS_RESPONSE"],
        )

    # ── Exchange-timestamp freshness (Phase 2) ────────────────────────────────
    exch_fields, exch_age = _exchange_age_fields(exch_tt, observed_at)
    if exch_age is None:
        warnings.append("EXCHANGE_TIMESTAMP_UNAVAILABLE_FYERS")
    elif exch_age > _EXCHANGE_STALENESS_MAX_S:
        result = _fail_closed(
            status=STATUS_STALE,
            provider=PROVIDER_FYERS,
            canonical=canonical,
            provider_symbol=provider_symbol,
            freshness_reason=f"EXCHANGE_TIMESTAMP_STALE:{round(exch_age, 1)}s",
            session_state=session_state,
            warnings=warnings + [
                f"FYERS_EXCHANGE_LTT_AGE_S={round(exch_age, 1)} "
                f"max={_EXCHANGE_STALENESS_MAX_S}"
            ],
        )
        result.update(exch_fields)
        return result

    # ── Proposed far-safe limit (percentage/absolute/tick-aware) ──────────────
    fs = _far_safe_limit_block(ltp, tick_size)
    fs_warnings = warnings + ([fs["farSafeLimitReason"]] if fs.get("farSafeLimitReason") else [])

    return {
        "status": STATUS_READY,
        "provider": PROVIDER_FYERS,
        "canonical": canonical,
        "providerSymbol": provider_symbol,
        "ltp": ltp,
        "timestamp": observed_at.isoformat(),
        "fresh": True,
        "freshnessReason": (
            "MARKET_OPEN_FYERS_REST" if exch_age is None
            else f"MARKET_OPEN_FYERS_REST_EXCHANGE_LTT_{round(exch_age, 1)}s"
        ),
        "source": SOURCE_FYERS_REST,
        "sessionState": session_state,
        "tickSize": fs["tickSize"],
        "proposedFarSafeLimit": fs["proposedFarSafeLimit"],
        "tickAligned": fs["tickAligned"],
        "distanceBelowLtp": fs["distanceBelowLtp"],
        "distanceBelowPercent": fs["distanceBelowPercent"],
        "fillRiskAssessment": fs["fillRiskAssessment"],
        "farSafeLimitExplanation": fs["farSafeLimitExplanation"],
        "operatorMessage": "LTP proven fresh from FYERS REST during NORMAL_OPEN.",
        **exch_fields,
        "warnings": fs_warnings,
    }


# ── Dhan fallback scaffold (NOT IMPLEMENTED) ──────────────────────────────────

def fetch_option_ltp_dhan(
    *,
    underlying: str,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    strike: float,
    option_type: str,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Dhan option LTP provider — NOT IMPLEMENTED.

    Returns NOT_IMPLEMENTED status. No network call is made.
    Planned: resolve via Dhan scrip master (security_id + exchange_segment).
    """
    underlying = underlying.upper()
    exchange = "BSE" if underlying == "SENSEX" else "NSE"
    canonical = _canonical_dict(
        underlying=underlying,
        exchange=exchange,
        expiry_yy=expiry_yy,
        expiry_mm=expiry_mm,
        expiry_dd=expiry_dd,
        strike=strike,
        option_type=option_type.upper(),
    )
    return {
        "status": STATUS_NOT_IMPLEMENTED,
        "provider": PROVIDER_DHAN,
        "canonical": canonical,
        "providerSymbol": None,
        "ltp": None,
        "timestamp": None,
        "fresh": False,
        "freshnessReason": "PROVIDER_NOT_IMPLEMENTED",
        "source": "DHAN_REST",
        "sessionState": "UNKNOWN",
        "tickSize": None,
        "proposedFarSafeLimit": None,
        "tickAligned": None,
        "distanceBelowLtp": None,
        "fillRiskAssessment": "NOT_PROVEN_PROVIDER_NOT_IMPLEMENTED",
        "warnings": ["DHAN_PROVIDER_NOT_IMPLEMENTED"],
    }


# ── Zerodha read-only option quote ────────────────────────────────────────────

def fetch_option_ltp_zerodha(
    *,
    underlying: str,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    strike: float,
    option_type: str,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Read-only Zerodha option LTP via kite.quote(). Fallback when FYERS is unavailable.

    Uses Zerodha resolver to get tradingsymbol — NEVER uses a FYERS symbol for the
    Zerodha call, and the Zerodha tradingsymbol is NEVER passed to FYERS.
    Never places, cancels, or modifies any order. Fails closed on all error paths.
    """
    underlying = underlying.upper()
    option_type = option_type.upper()
    exchange = "BSE" if underlying == "SENSEX" else "NSE"
    full_year = expiry_yy if expiry_yy >= 2000 else 2000 + expiry_yy
    expiry_date = _date_cls(full_year, expiry_mm, expiry_dd)

    canonical = _canonical_dict(
        underlying=underlying, exchange=exchange,
        expiry_yy=expiry_yy, expiry_mm=expiry_mm, expiry_dd=expiry_dd,
        strike=strike, option_type=option_type,
    )
    warnings: list[str] = []

    # Session state
    session_state = "UNKNOWN"
    try:
        from app.models.market_session import compute_session_state
        session = compute_session_state(underlying)
        session_state = session.get("sessionState", "UNKNOWN")
        warnings.extend(w for w in session.get("warnings", []) if w)
    except Exception as exc:
        warnings.append(f"SESSION_STATE_ERROR:{exc!s}")
    market_open = session_state in _LIVE_SESSION_STATES

    # Resolve Zerodha tradingsymbol — broker-specific, never FYERS format
    provider_symbol: str | None = None
    tick_size: float | None = None
    try:
        from app.adapters.instruments import CanonicalInstrument
        from app.adapters.zerodha_resolver import (
            resolve_zerodha_instrument,
            ZerodhaResolutionError,
        )
        canonical_inst = CanonicalInstrument(
            exchange=exchange, underlying=underlying, segment="OPTIDX",
            expiry=expiry_date, strike=float(strike), option_type=option_type,
        )
        ref = resolve_zerodha_instrument(canonical_inst)
        kite_exchange = ref.exchange_segment or ("BFO" if exchange == "BSE" else "NFO")
        provider_symbol = f"{kite_exchange}:{ref.tradingsymbol}"
        tick_size = ref.tick_size if ref.tick_size and ref.tick_size > 0 else None
    except ZerodhaResolutionError as exc:
        return _fail_closed(
            status=STATUS_SYMBOL_NOT_FOUND, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=None,
            freshness_reason=f"ZERODHA_RESOLUTION_FAILED:{exc.code}",
            session_state=session_state,
            warnings=warnings + [f"ZERODHA_RESOLVER:{exc.code}"],
            source=SOURCE_ZERODHA_REST,
        )
    except Exception as exc:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=None,
            freshness_reason="ZERODHA_RESOLVER_EXCEPTION",
            session_state=session_state,
            warnings=warnings + [f"ZERODHA_RESOLVER_EXCEPTION:{type(exc).__name__}:{exc!s}"],
            source=SOURCE_ZERODHA_REST,
        )

    # ── Token source: validated Broker Registry account (LIVE-6B-P1D fix) ──────
    # Use the SAME validated registry account/token that Zerodha profile/readiness
    # use — NOT the module-level zerodha_model file token (_access_token from
    # zerodha-token.json). Previously this read _zm._access_token, which is empty
    # even when the registry account is tokenStatus=VALID, so the fallback wrongly
    # reported TOKEN_MISSING. get_zerodha_instrument_refresh_creds() returns the
    # best enabled ZERODHA account's (api_key, access_token), preferring
    # strategyExecution + VALID and excluding known-bad (EXPIRED/INVALID) tokens.
    # Phase 2 (preflight↔submit same-account): PREFER the registry-designated
    # strategyExecution account — the same account the LIVE-6B submit gate
    # (Phase 1E) pins to — so an LTP proven here is proven with the submit
    # account. Fall back to best-available creds (with a warning) only when no
    # usable designated account exists; the submit-side assertion will then
    # catch any divergence via zerodhaApiKeyLast4.
    api_key: str | None = None
    access_token: str | None = None
    creds_source: str | None = None
    try:
        from app.services.broker_registry import (
            get_strategy_execution_zerodha_account,
            get_zerodha_instrument_refresh_creds,
        )
        acct = get_strategy_execution_zerodha_account()
        if acct and acct.get("apiKey") and acct.get("accessToken") \
                and acct.get("tokenStatus") not in ("EXPIRED", "INVALID"):
            api_key, access_token = acct["apiKey"], acct["accessToken"]
            creds_source = "STRATEGY_EXECUTION_ACCOUNT"
        else:
            creds = get_zerodha_instrument_refresh_creds()
            if creds:
                api_key, access_token = creds
                creds_source = "BEST_AVAILABLE"
                warnings.append("ZERODHA_CREDS_BEST_AVAILABLE_FALLBACK")
    except Exception as exc:
        warnings.append(f"ZERODHA_REGISTRY_CREDS_ERROR:{type(exc).__name__}:{exc!s}")

    if not api_key or not access_token:
        # No usable registry token (missing, or EXPIRED/INVALID and thus excluded).
        return _fail_closed(
            status=STATUS_TOKEN_MISSING, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason="ZERODHA_REGISTRY_TOKEN_MISSING",
            session_state=session_state,
            warnings=warnings + ["ZERODHA_REGISTRY_TOKEN_MISSING"],
            source=SOURCE_ZERODHA_REST,
        )

    # Market-closed early return
    if not market_open:
        return _fail_closed(
            status=STATUS_MARKET_CLOSED, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason=f"MARKET_NOT_OPEN:{session_state}",
            session_state=session_state, warnings=warnings,
            source=SOURCE_ZERODHA_REST,
        )

    # Live read-only quote via kite.quote() — never touches order APIs.
    # Kite instance is built from the explicit registry creds (no module-state
    # mutation). A registry token accepted as VALID but rejected at runtime
    # (truly expired/revoked) surfaces here as a kite.quote() exception →
    # PROVIDER_ERROR (fail-closed).
    observed_at: datetime | None = None
    try:
        import app.models.zerodha_model as _zm
        kite = _zm.build_readonly_kite_instance(api_key, access_token)
        if kite is None:
            return _fail_closed(
                status=STATUS_TOKEN_MISSING, provider=PROVIDER_ZERODHA,
                canonical=canonical, provider_symbol=provider_symbol,
                freshness_reason="ZERODHA_KITE_INSTANCE_UNAVAILABLE",
                session_state=session_state,
                warnings=warnings + ["ZERODHA_KITE_INSTANCE_UNAVAILABLE"],
                source=SOURCE_ZERODHA_REST,
            )
        resp = kite.quote([provider_symbol])
        observed_at = datetime.now(_IST)
    except Exception as exc:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason="ZERODHA_QUOTE_EXCEPTION",
            session_state=session_state,
            warnings=warnings + [f"ZERODHA_QUOTE_EXCEPTION:{type(exc).__name__}:{exc!s}"],
            source=SOURCE_ZERODHA_REST,
        )

    if resp is None:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason="ZERODHA_NULL_RESPONSE",
            session_state=session_state,
            warnings=warnings + ["ZERODHA_RESP_NONE"],
            source=SOURCE_ZERODHA_REST,
        )

    entry = (resp or {}).get(provider_symbol, {})
    ltp_raw = entry.get("last_price")
    if not isinstance(ltp_raw, (int, float)) or float(ltp_raw) <= 0:
        return _fail_closed(
            status=STATUS_PROVIDER_ERROR, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason="ZERODHA_LTP_NOT_POSITIVE",
            session_state=session_state,
            warnings=warnings + ["ZERODHA_LTP_MISSING_OR_ZERO"],
            source=SOURCE_ZERODHA_REST,
        )

    # ── Exchange-timestamp freshness (Phase 2) ────────────────────────────────
    # kite.quote() returns last_trade_time as a datetime (or ISO string).
    exch_fields: dict[str, Any] = {
        "exchangeLastTradeTime": None, "exchangeAgeSeconds": None}
    exch_age: float | None = None
    ltt_raw = entry.get("last_trade_time")
    try:
        if ltt_raw:
            ltt_dt = (ltt_raw if isinstance(ltt_raw, datetime)
                      else datetime.fromisoformat(str(ltt_raw)))
            if ltt_dt.tzinfo is None:
                ltt_dt = ltt_dt.replace(tzinfo=_IST)
            exch_age = (observed_at - ltt_dt).total_seconds()
            exch_fields = {
                "exchangeLastTradeTime": ltt_dt.isoformat(),
                "exchangeAgeSeconds": round(exch_age, 1),
            }
    except Exception as exc:
        warnings.append(f"ZERODHA_LTT_PARSE_ERROR:{type(exc).__name__}")
    if exch_age is None:
        warnings.append("EXCHANGE_TIMESTAMP_UNAVAILABLE_ZERODHA")
    elif exch_age > _EXCHANGE_STALENESS_MAX_S:
        result = _fail_closed(
            status=STATUS_STALE, provider=PROVIDER_ZERODHA,
            canonical=canonical, provider_symbol=provider_symbol,
            freshness_reason=f"EXCHANGE_TIMESTAMP_STALE:{round(exch_age, 1)}s",
            session_state=session_state,
            warnings=warnings + [
                f"ZERODHA_EXCHANGE_LTT_AGE_S={round(exch_age, 1)} "
                f"max={_EXCHANGE_STALENESS_MAX_S}"
            ],
            source=SOURCE_ZERODHA_REST,
        )
        result.update(exch_fields)
        return result

    ltp = float(ltp_raw)
    fs = _far_safe_limit_block(ltp, tick_size)
    fs_warnings = warnings + ([fs["farSafeLimitReason"]] if fs.get("farSafeLimitReason") else [])

    return {
        "status": STATUS_READY,
        "provider": PROVIDER_ZERODHA,
        "canonical": canonical,
        "providerSymbol": provider_symbol,   # "NFO:TRADINGSYMBOL" — never FYERS format
        "ltp": ltp,
        "timestamp": observed_at.isoformat(),
        "fresh": True,
        "freshnessReason": (
            "MARKET_OPEN_ZERODHA_REST" if exch_age is None
            else f"MARKET_OPEN_ZERODHA_REST_EXCHANGE_LTT_{round(exch_age, 1)}s"
        ),
        "source": SOURCE_ZERODHA_REST,
        "sessionState": session_state,
        "tickSize": fs["tickSize"],
        "proposedFarSafeLimit": fs["proposedFarSafeLimit"],
        "tickAligned": fs["tickAligned"],
        "distanceBelowLtp": fs["distanceBelowLtp"],
        "distanceBelowPercent": fs["distanceBelowPercent"],
        "fillRiskAssessment": fs["fillRiskAssessment"],
        "farSafeLimitExplanation": fs["farSafeLimitExplanation"],
        "operatorMessage": "LTP proven fresh from Zerodha REST during NORMAL_OPEN.",
        # Phase 2 same-account assertion inputs (no secrets — last 4 only):
        "zerodhaCredsSource": creds_source,
        "zerodhaApiKeyLast4": (api_key[-4:] if api_key else None),
        **exch_fields,
        "warnings": fs_warnings,
    }


# ── Provider priority + dispatch ──────────────────────────────────────────────
# Priority order for read-only multi-provider LTP fallback:
#   1. FYERS REST   — primary (token auth, fetch_quotes, same session as data feed)
#   2. Zerodha REST — real fallback via kite.quote() (read-only, uses resolver for tradingsymbol)
#   3. Dhan REST    — NOT_IMPLEMENTED (requires Dhan account + scrip master + security_id)
#
# DO NOT change priority without operator approval. FYERS is the data broker and
# its quotes are authoritative for the current session.
PROVIDER_PRIORITY = [PROVIDER_FYERS, PROVIDER_ZERODHA, PROVIDER_DHAN]

# Maps a provider name to its read-only fetch function NAME. Resolved against
# module globals at call time so monkeypatching the provider function works.
# Zerodha is a real read-only fallback (kite.quote()). Provider ownership is
# always explicit: selectedProvider, providerAttempts, and source are present in
# every response. Zerodha quote result is NEVER used as broker execution proof.
_PROVIDER_FUNC_NAMES = {
    PROVIDER_FYERS: "fetch_option_ltp",
    PROVIDER_DHAN: "fetch_option_ltp_dhan",
    PROVIDER_ZERODHA: "fetch_option_ltp_zerodha",
}


def _resolve_provider_fn(provider: str):
    """Resolve the provider fetch function by name at call time (patch-friendly)."""
    return globals().get(_PROVIDER_FUNC_NAMES.get(provider, ""))


def _is_go(result: dict[str, Any]) -> bool:
    """Single GO predicate. A provider result is GO only if it proves a fresh,
    positive, tick-aligned LTP with a usable far-safe limit. Fail-closed."""
    return (
        result.get("status") == STATUS_READY
        and result.get("fresh") is True
        and isinstance(result.get("ltp"), (int, float))
        and float(result.get("ltp") or 0) > 0
        and result.get("providerSymbol")
        and result.get("proposedFarSafeLimit") is not None
        and result.get("tickAligned") is True
    )


def _attempt_entry(provider: str, result: dict[str, Any],
                   latency_ms: float | None = None) -> dict[str, Any]:
    """Condense a provider result into a providerAttempts[] entry. Each entry
    carries ONLY that provider's own symbol — never another provider's symbol."""
    return {
        "provider": provider,
        "status": result.get("status"),
        "providerSymbol": result.get("providerSymbol"),
        "reason": result.get("freshnessReason"),
        "latencyMs": latency_ms,  # Phase 5: broker round-trip latency
        "warnings": list(result.get("warnings") or []),
    }


def run_ltp_preflight_orchestrated(
    *,
    underlying: str,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    strike: float,
    option_type: str,
    validate_master: bool = True,
    use_cache: bool = False,
) -> dict[str, Any]:
    """Read-only multi-provider LTP preflight orchestrator.

    Iterates PROVIDER_PRIORITY (FYERS → ZERODHA → DHAN). Returns the first
    provider that proves a fresh, tick-aligned LTP (status=READY). If no provider
    proves a quote, returns status=BLOCKED with no proposed limit.

    NEVER places/cancels/modifies an order, NEVER touches the DB, NEVER enables
    LIVE. Pure read-only proof aggregation.
    """
    underlying = underlying.upper()
    option_type = option_type.upper()
    exchange = "BSE" if underlying == "SENSEX" else "NSE"
    canonical = _canonical_dict(
        underlying=underlying,
        exchange=exchange,
        expiry_yy=expiry_yy,
        expiry_mm=expiry_mm,
        expiry_dd=expiry_dd,
        strike=strike,
        option_type=option_type,
    )

    # ── Candidate expiry gate (2026-06-12 defect fix) ─────────────────────────
    # An expired contract must NEVER reach a provider call: FYERS still serves
    # a quote for dead symbols (observed live: expired weekly returned LTP 0.1
    # with s=ok and no `tt`), which previously produced a false GO.
    # Rule: expired iff expiry_date < today's IST date. Expiry DAY itself is
    # still tradable and passes through.
    full_year = expiry_yy if expiry_yy >= 2000 else 2000 + expiry_yy
    expiry_date = _date_cls(full_year, expiry_mm, expiry_dd)
    today_ist = datetime.now(_IST).date()
    if expiry_date < today_ist:
        expired_proof = _fail_closed(
            status=STATUS_EXPIRED,
            provider="NONE",
            canonical=canonical,
            provider_symbol=None,
            freshness_reason=f"CANDIDATE_EXPIRED:{expiry_date.isoformat()}<{today_ist.isoformat()}",
            warnings=[f"CANDIDATE_EXPIRED expiry={expiry_date.isoformat()} today={today_ist.isoformat()}"],
        )
        return {
            "status": STATUS_BLOCKED,
            "selectedProvider": None,
            "canonical": canonical,
            "ltpProof": expired_proof,
            "providerAttempts": [],  # providers intentionally never attempted
            "proposedFarSafeLimit": None,
            "fresh": False,
            "warnings": list(expired_proof["warnings"]),
            "errors": [],
        }

    attempts: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    primary_full: dict[str, Any] | None = None  # first provider's full result, for BLOCKED detail

    for provider in PROVIDER_PRIORITY:
        fn = _resolve_provider_fn(provider)
        if fn is None:
            attempts.append({
                "provider": provider, "status": STATUS_NOT_IMPLEMENTED,
                "providerSymbol": None, "reason": "NO_DISPATCH", "warnings": [],
            })
            continue

        _t0 = time.monotonic()
        try:
            if provider == PROVIDER_FYERS:
                result = fn(
                    underlying=underlying,
                    expiry_yy=expiry_yy, expiry_mm=expiry_mm, expiry_dd=expiry_dd,
                    strike=strike, option_type=option_type,
                    validate_master=validate_master, use_cache=use_cache,
                )
            else:
                # Dhan / Zerodha scaffolds — no network, no validate/cache kwargs needed
                result = fn(
                    underlying=underlying,
                    expiry_yy=expiry_yy, expiry_mm=expiry_mm, expiry_dd=expiry_dd,
                    strike=strike, option_type=option_type,
                )
        except Exception as exc:  # a provider must never crash the orchestrator
            errors.append(f"{provider}_ORCHESTRATOR_EXCEPTION:{type(exc).__name__}:{exc!s}")
            attempts.append({
                "provider": provider, "status": STATUS_PROVIDER_ERROR,
                "providerSymbol": None,
                "reason": f"ORCHESTRATOR_EXCEPTION:{type(exc).__name__}",
                "warnings": [],
            })
            continue

        if primary_full is None:
            primary_full = result
        attempts.append(_attempt_entry(
            provider, result,
            latency_ms=round((time.monotonic() - _t0) * 1000.0, 1)))
        warnings.extend(w for w in (result.get("warnings") or []) if w)

        if _is_go(result):
            return {
                "status": STATUS_READY,
                "selectedProvider": provider,
                "canonical": canonical,
                "ltpProof": result,
                "providerAttempts": attempts,
                "proposedFarSafeLimit": result.get("proposedFarSafeLimit"),
                "fresh": True,
                "warnings": warnings,
                "errors": errors,
            }

    # No provider proved a fresh LTP → fail closed. ltpProof carries the primary
    # (FYERS) provider's full failure result so callers retain status/fresh/reason.
    return {
        "status": STATUS_BLOCKED,
        "selectedProvider": None,
        "canonical": canonical,
        "ltpProof": primary_full,
        "providerAttempts": attempts,
        "proposedFarSafeLimit": None,
        "fresh": False,
        "warnings": warnings,
        "errors": errors,
    }
