"""AI Decision Engine Phase 2 — Premium Forecast Builder.

Pins: opening-ATM anchor chain (§3.2a, review Q3), spot-source branches,
BS repricing consistency with greeks_from_market, like-for-like reference
repricing on ATM shift, outlook thresholds, the §3.4 confidence formula
term-by-term, fail-closed paths, and determinism.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai_intel.forecast.greeks import greeks_from_market  # noqa: E402
from app.ai_intel.forecast.premium_forecast import (  # noqa: E402
    _DEFAULTS,
    build_premium_forecast,
)

SPOT, ATM, IV_CE, IV_PE, DTE = 24450.0, 24450.0, 14.2, 13.8, 3.0


def _pack(**over):
    pack = {
        "chain": {
            "atmStrike": ATM,
            "spotPrice": SPOT,
            "daysToExpiry": DTE,
            "atmIv": {"ceIv": IV_CE, "peIv": IV_PE, "atmIv": (IV_CE + IV_PE) / 2},
            "ivRank": {"value": 42.0, "source": "HISTORY", "sessionsUsed": 120},
            "atmStraddlePrice": 380.0,
        },
        "price": {
            "prevDay": {"open": 24380.0, "high": 24500.0, "low": 24350.0,
                        "close": 24450.0, "vwap_at_close": 24430.0},
            "gapHistory": [
                {"gapPts": 20.0}, {"gapPts": -35.0}, {"gapPts": 50.0},
                {"gapPts": 10.0}, {"gapPts": -15.0},
            ],
        },
        "dataQuality": {"missingComponents": []},
    }
    for key, value in over.items():
        section, _, leaf = key.partition(".")
        if leaf:
            pack[section][leaf] = value
        else:
            pack[section] = value
    return pack


# ── Anchor chain (§3.2a) ────────────────────────────────────────────────────


def test_anchor_from_strike_master_wins():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    assert pf.anchor_strike == 24500.0
    assert pf.anchor_source == "ATM_FROM_STRIKE_MASTER"


def test_anchor_derived_from_preopen():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0)
    assert pf.anchor_strike == 24500.0            # half-up to the 50-pt grid
    assert pf.anchor_source == "ATM_DERIVED_FROM_PREOPEN"
    pf2 = build_premium_forecast(pack=_pack(), indicative_open=24524.9)
    assert pf2.anchor_strike == 24500.0
    pf3 = build_premium_forecast(pack=_pack(), indicative_open=24525.0)
    assert pf3.anchor_strike == 24550.0           # half-up boundary


def test_anchor_stale_evening_fallback():
    pf = build_premium_forecast(pack=_pack())
    assert pf.anchor_strike == ATM
    assert pf.anchor_source == "ATM_STALE_EVENING"
    assert "ATM_STALE_EVENING" in pf.data_flags


def test_atm_shift_flags_iv_approx():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    assert "ATM_SHIFTED_IV_APPROX" in pf.data_flags
    assert "REFERENCE_REPRICED" in pf.data_flags   # like-for-like reference


# ── Spot source (§3.1) ──────────────────────────────────────────────────────


def test_spot_from_indicative():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0)
    assert pf.expected_spot_open == 24512.0
    assert pf.spot_source == "PREOPEN_INDICATIVE"


def test_spot_gap_model_uses_median():
    pf = build_premium_forecast(pack=_pack())
    # median of [20, -35, 50, 10, -15] = 10
    assert pf.expected_spot_open == pytest.approx(24450.0 + 10.0)
    assert pf.spot_source == "GAP_MODEL"
    assert "GAP_MODEL_FALLBACK" in pf.data_flags


# ── Pricing (§3.2) ──────────────────────────────────────────────────────────


def test_repricing_matches_greeks_module():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    ce = greeks_from_market(24512.0, 24500.0, IV_CE, DTE, "CE")
    pe = greeks_from_market(24512.0, 24500.0, IV_PE, DTE, "PE")
    assert pf.expected_ce_premium == ce["price"]
    assert pf.expected_pe_premium == pe["price"]
    assert pf.expected_combined_premium == pytest.approx(ce["price"] + pe["price"], abs=0.01)


def test_reference_observed_when_anchor_unshifted():
    pf = build_premium_forecast(pack=_pack())
    assert pf.reference_combined_premium == 380.0   # market atmStraddlePrice
    assert "REFERENCE_REPRICED" not in pf.data_flags


def test_expiry_day_flag_and_floor():
    pf = build_premium_forecast(pack=_pack(**{"chain.daysToExpiry": 0.5}))
    assert "EXPIRY_DAY" in pf.data_flags
    assert pf.drivers["dte_used"] >= _DEFAULTS["dteFloorDays"] - 1e-9


# ── Outlook (§3.5) ──────────────────────────────────────────────────────────


def test_outlook_thresholds():
    base = _pack()
    pf = build_premium_forecast(pack=base, indicative_open=24512.0, opening_atm=24500.0)
    assert pf.premium_change_pct is not None
    expected = ("EXPANSION" if pf.premium_change_pct >= 2.0
                else "CONTRACTION" if pf.premium_change_pct <= -2.0 else "NEUTRAL")
    assert pf.premium_outlook == expected
    # Force a big theta-driven contraction: same spot, tiny DTE remaining.
    pf2 = build_premium_forecast(pack=base, indicative_open=SPOT, dte_days=0.2)
    assert pf2.premium_change_pct < -2.0
    assert pf2.premium_outlook == "CONTRACTION"


# ── Confidence (§3.4) — term-by-term ────────────────────────────────────────


def test_confidence_preopen_full_quality():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    cc = pf.confidence_components
    assert cc["cSpot"] == 1.0 and cc["cIv"] == 1.0 and cc["cData"] == 1.0
    assert cc["cHist"] == 0.7 and "FORECAST_UNCALIBRATED" in pf.data_flags
    raw = 0.4 * 1.0 + 0.25 * 1.0 + 0.2 * 1.0 + 0.15 * 0.7      # = 0.955
    assert pf.forecast_confidence == pytest.approx(min(raw, 0.95))  # clamped hi


def test_confidence_gap_model_uses_gap_std():
    import statistics
    pf = build_premium_forecast(pack=_pack())
    gap_std = statistics.pstdev([20.0, -35.0, 50.0, 10.0, -15.0])
    expected_c_spot = 1.0 - min(1.0, gap_std / 200.0)
    assert pf.confidence_components["cSpot"] == pytest.approx(expected_c_spot, abs=1e-4)


def test_confidence_iv_proxy_and_missing_data():
    pack = _pack(**{"chain.ivRank": {"value": 42.0, "source": "VIX_PROXY", "sessionsUsed": 5}})
    pack["dataQuality"]["missingComponents"] = ["volumeProfile", "regime"]
    pf = build_premium_forecast(pack=pack, indicative_open=24512.0)
    cc = pf.confidence_components
    assert cc["cIv"] == 0.6 and "IV_RANK_PROXY" in pf.data_flags
    assert cc["cData"] == pytest.approx(1.0 - 0.15 * 2)


def test_confidence_hist_accuracy_input():
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, hist_accuracy=0.9)
    assert pf.confidence_components["cHist"] == 0.9
    assert "FORECAST_UNCALIBRATED" not in pf.data_flags


# ── Fail-closed + determinism ───────────────────────────────────────────────


def test_missing_iv_fails_closed():
    pack = _pack(**{"chain.atmIv": {"ceIv": None, "peIv": None, "atmIv": None}})
    assert build_premium_forecast(pack=pack, indicative_open=24512.0) is None


def test_missing_dte_fails_closed():
    pack = _pack(**{"chain.daysToExpiry": None})
    assert build_premium_forecast(pack=pack, indicative_open=24512.0) is None


def test_deterministic():
    a = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    b = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    assert a.to_dict() == b.to_dict()


def test_driver_attribution_residual_closes():
    """delta+gamma+theta effects + residual == total change (by construction)."""
    pf = build_premium_forecast(pack=_pack(), indicative_open=24512.0, opening_atm=24500.0)
    d = pf.drivers
    total = (d["delta_effect_pts"] + d["gamma_effect_pts"]
             + d["theta_effect_pts"] + d["attribution_residual_pts"])
    assert total == pytest.approx(pf.premium_change_pts, abs=0.05)
