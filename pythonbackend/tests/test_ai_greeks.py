"""AI Decision Engine Phase 1 — Black–Scholes Greeks (forecast/greeks.py).

Validation strategy: finite differences of the EXISTING bs_call_price
(self-consistent with the codebase's own pricing function — stronger than
hardcoded textbook numbers), plus put–call parity and fail-closed contracts.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.indicator_model import bs_call_price, calc_delta  # noqa: E402
from app.ai_intel.forecast.greeks import (  # noqa: E402
    bs_delta,
    bs_gamma,
    bs_put_price,
    bs_theta_per_day,
    bs_vega_per_pct,
    greeks_from_market,
)

# Canonical scenario: NIFTY-ish ATM weekly option.
S, K, T, SIGMA, R = 24450.0, 24450.0, 3.0 / 365.0, 0.14, 0.07


def test_put_call_parity():
    call = bs_call_price(S, K, T, SIGMA, R)
    put = bs_put_price(S, K, T, SIGMA, R)
    assert put - call == pytest.approx(K * math.exp(-R * T) - S, abs=1e-6)


def test_delta_matches_indicator_model():
    """Call delta must equal the existing calc_delta (same math, same inputs).
    calc_delta takes IV in percent and DTE in days."""
    ours = bs_delta(S, K, T, SIGMA, R, "CE")
    theirs = calc_delta(S, K, SIGMA * 100.0, 3)
    assert ours == pytest.approx(theirs, abs=1e-6)
    # Put delta via parity.
    assert bs_delta(S, K, T, SIGMA, R, "PE") == pytest.approx(ours - 1.0, abs=1e-9)


def test_gamma_by_finite_difference():
    h = 1.0  # 1 point of spot
    fd = (bs_call_price(S + h, K, T, SIGMA, R) - 2 * bs_call_price(S, K, T, SIGMA, R)
          + bs_call_price(S - h, K, T, SIGMA, R)) / (h * h)
    assert bs_gamma(S, K, T, SIGMA, R) == pytest.approx(fd, rel=1e-3)


def test_vega_by_finite_difference():
    dv = 0.0001  # decimal sigma bump
    fd_per_sigma = (bs_call_price(S, K, T, SIGMA + dv, R)
                    - bs_call_price(S, K, T, SIGMA - dv, R)) / (2 * dv)
    assert bs_vega_per_pct(S, K, T, SIGMA, R) == pytest.approx(fd_per_sigma / 100.0, rel=1e-3)


@pytest.mark.parametrize("opt", ["CE", "PE"])
def test_theta_by_finite_difference(opt):
    dt = 0.01 / 365.0
    price = bs_call_price if opt == "CE" else bs_put_price
    fd_per_day = (price(S, K, T - dt, SIGMA, R) - price(S, K, T, SIGMA, R)) / (dt * 365.0)
    assert bs_theta_per_day(S, K, T, SIGMA, R, opt) == pytest.approx(fd_per_day, rel=2e-3)
    # Long ATM options decay: theta must be negative.
    assert bs_theta_per_day(S, K, T, SIGMA, R, opt) < 0


def test_gamma_vega_identical_for_put_and_call():
    """Gamma/vega are option-type-agnostic by construction — parity sanity via
    finite differences on the put."""
    h = 1.0
    fd_put_gamma = (bs_put_price(S + h, K, T, SIGMA, R) - 2 * bs_put_price(S, K, T, SIGMA, R)
                    + bs_put_price(S - h, K, T, SIGMA, R)) / (h * h)
    assert bs_gamma(S, K, T, SIGMA, R) == pytest.approx(fd_put_gamma, rel=1e-3)


def test_greeks_from_market_happy_path():
    g = greeks_from_market(S, K, SIGMA * 100.0, 3, "CE")
    assert g is not None
    assert g["price"] == pytest.approx(bs_call_price(S, K, T, SIGMA, R), abs=0.01)
    assert set(g) == {"price", "delta", "gamma", "theta_per_day", "vega_per_pct"}
    assert 0.4 < g["delta"] < 0.7  # ATM call
    assert g["gamma"] > 0 and g["vega_per_pct"] > 0 and g["theta_per_day"] < 0


@pytest.mark.parametrize(
    "spot,strike,iv,dte",
    [
        (None, K, 14.0, 3), (S, None, 14.0, 3), (S, K, None, 3), (S, K, 14.0, None),
        (0.0, K, 14.0, 3), (S, K, 0.0, 3), (S, K, 14.0, 0), (S, K, -5.0, 3),
    ],
)
def test_greeks_from_market_fail_closed(spot, strike, iv, dte):
    assert greeks_from_market(spot, strike, iv, dte, "CE") is None


def test_pure_functions_raise_on_invalid():
    with pytest.raises(ValueError):
        bs_gamma(S, K, 0.0, SIGMA, R)
    with pytest.raises(ValueError):
        bs_vega_per_pct(S, K, T, 0.0, R)
