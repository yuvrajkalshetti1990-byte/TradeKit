"""Black–Scholes Greeks for the Premium Forecast Builder.

Adds gamma / theta / vega, which exist nowhere else in the codebase (verified:
app/models/indicator_model.py provides only bs_call_price, calc_delta and the
IV Newton solver). Conventions match indicator_model.py exactly so numbers are
mutually consistent:

    * t      — time to expiry in YEARS (days / 365)
    * sigma  — volatility as a DECIMAL (0.20 == 20%); pack IVs are percent and
               must be divided by 100 by callers (greeks_from_market does this)
    * rate   — risk-free rate, default 0.07 (same hardcode as indicator_model)

Units of the outputs:
    * gamma          — per 1 point of spot
    * theta_per_day  — premium points per CALENDAR day (negative for longs)
    * vega_per_pct   — premium points per 1 percentage point of IV

Fail-closed: invalid inputs (t<=0, sigma<=0, spot/strike<=0) return None from
greeks_from_market; the pure functions raise ValueError instead of guessing.

indicator_model.py is HIGH-RISK and is imported, never edited.
Design: docs/IMPL_PLAN_AI_DECISION_ENGINE.md §3.3.
"""

from __future__ import annotations

import math
from typing import Any

from app.models.indicator_model import bs_call_price

DEFAULT_RATE = 0.07  # same convention as indicator_model.py
_DAYS_PER_YEAR = 365.0


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _d1_d2(spot: float, strike: float, t: float, sigma: float, rate: float) -> tuple[float, float]:
    if spot <= 0 or strike <= 0 or t <= 0 or sigma <= 0:
        raise ValueError("d1/d2 undefined for non-positive spot/strike/t/sigma")
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    return d1, d1 - sigma * math.sqrt(t)


def bs_put_price(spot: float, strike: float, t: float, sigma: float, rate: float = DEFAULT_RATE) -> float:
    """European put via put–call parity on the existing bs_call_price."""
    call = bs_call_price(spot, strike, t, sigma, rate)
    return call - spot + strike * math.exp(-rate * t)


def bs_gamma(spot: float, strike: float, t: float, sigma: float, rate: float = DEFAULT_RATE) -> float:
    """Gamma (same for call and put), per 1 point of spot."""
    d1, _ = _d1_d2(spot, strike, t, sigma, rate)
    return _norm_pdf(d1) / (spot * sigma * math.sqrt(t))


def bs_vega_per_pct(spot: float, strike: float, t: float, sigma: float, rate: float = DEFAULT_RATE) -> float:
    """Vega (same for call and put), premium points per 1 PERCENTAGE POINT of IV."""
    d1, _ = _d1_d2(spot, strike, t, sigma, rate)
    return spot * _norm_pdf(d1) * math.sqrt(t) / 100.0


def bs_theta_per_day(
    spot: float, strike: float, t: float, sigma: float,
    rate: float = DEFAULT_RATE, option_type: str = "CE",
) -> float:
    """Theta in premium points per CALENDAR day. option_type: 'CE' | 'PE'."""
    d1, d2 = _d1_d2(spot, strike, t, sigma, rate)
    common = -(spot * _norm_pdf(d1) * sigma) / (2.0 * math.sqrt(t))
    if str(option_type).upper() == "PE":
        per_year = common + rate * strike * math.exp(-rate * t) * _norm_cdf(-d2)
    else:
        per_year = common - rate * strike * math.exp(-rate * t) * _norm_cdf(d2)
    return per_year / _DAYS_PER_YEAR


def bs_delta(spot: float, strike: float, t: float, sigma: float,
             rate: float = DEFAULT_RATE, option_type: str = "CE") -> float:
    """Delta. Call = N(d1) (identical math to indicator_model.calc_delta);
    put via parity = N(d1) - 1."""
    d1, _ = _d1_d2(spot, strike, t, sigma, rate)
    call_delta = _norm_cdf(d1)
    return call_delta if str(option_type).upper() != "PE" else call_delta - 1.0


def greeks_from_market(
    spot: float | None, strike: float | None, iv_pct: float | None,
    days_to_expiry: float | None, option_type: str = "CE",
    rate: float = DEFAULT_RATE,
) -> dict[str, Any] | None:
    """Convenience wrapper over market-convention inputs (IV in percent, DTE in
    days). Returns {price, delta, gamma, theta_per_day, vega_per_pct} or None
    (fail-closed) when any input is missing/non-positive."""
    try:
        if spot is None or strike is None or iv_pct is None or days_to_expiry is None:
            return None
        spot_f, strike_f, iv_f, dte_f = float(spot), float(strike), float(iv_pct), float(days_to_expiry)
        if spot_f <= 0 or strike_f <= 0 or iv_f <= 0 or dte_f <= 0:
            return None
        t = dte_f / _DAYS_PER_YEAR
        sigma = iv_f / 100.0
        is_put = str(option_type).upper() == "PE"
        price = bs_put_price(spot_f, strike_f, t, sigma, rate) if is_put \
            else bs_call_price(spot_f, strike_f, t, sigma, rate)
        return {
            "price": round(float(price), 2),
            "delta": round(bs_delta(spot_f, strike_f, t, sigma, rate, option_type), 4),
            "gamma": round(bs_gamma(spot_f, strike_f, t, sigma, rate), 6),
            "theta_per_day": round(bs_theta_per_day(spot_f, strike_f, t, sigma, rate, option_type), 4),
            "vega_per_pct": round(bs_vega_per_pct(spot_f, strike_f, t, sigma, rate), 4),
        }
    except (ValueError, TypeError, OverflowError):
        return None
