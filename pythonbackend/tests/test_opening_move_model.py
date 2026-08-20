"""Opening Move Strike — pure-model tests (zero I/O)."""
from __future__ import annotations

import json
import math

import pytest

from app.services import opening_move_model as m

P = dict(m.DEFAULT_PARAMS)


def _score(**over):
    base = dict(
        delta=0.52, gamma=0.002, vega_per_pct=8.0, theta_per_day=-12.0,
        premium_open_est=145.0, spread_pts=0.9, oi_score=1.0, vol_score=1.0,
        iv_pct=12.6, atm_iv_pct=12.4, mu_fav=6.4, sigma=18.7, params=P,
    )
    base.update(over)
    return m.score_candidate(**base)


# ── sigma ────────────────────────────────────────────────────────────────────
def test_sigma_scales_with_spot_and_iv():
    s = m.sigma_1m_pts(24000, 12.0, P)
    assert s == pytest.approx(24000 * 0.12 / math.sqrt(94500) * 2.0)
    assert m.sigma_1m_pts(24000, 24.0, P) == pytest.approx(2 * s)
    assert m.sigma_1m_pts(48000, 12.0, P) == pytest.approx(2 * s)


# ── expected move ────────────────────────────────────────────────────────────
def test_gap_agreeing_adds_and_opposing_subtracts():
    base = m.expected_move_1m("UP", 0.68, 18.7, 0.0, None, 24000, P)["muFavPts"]
    up_gap = m.expected_move_1m("UP", 0.68, 18.7, 40.0, None, 24000, P)["muFavPts"]
    dn_gap = m.expected_move_1m("UP", 0.68, 18.7, -40.0, None, 24000, P)["muFavPts"]
    assert up_gap > base > dn_gap
    # gap term capped at gapCapFrac*sigma
    huge = m.expected_move_1m("UP", 0.68, 18.7, 5000.0, None, 24000, P)["muFavPts"]
    assert huge == pytest.approx(base + P["gapCapFrac"] * 18.7)


def test_level_ahead_dampens_and_levels_missing_flagged():
    no_lvl = m.expected_move_1m("UP", 0.68, 18.7, None, None, 24000, P)
    assert "LEVELS_UNAVAILABLE" in no_lvl["flags"]
    ahead = m.expected_move_1m("UP", 0.68, 18.7, None, {"resistance": 24005.0}, 24000, P)
    assert ahead["muFavPts"] == pytest.approx(no_lvl["muFavPts"] * P["levelDampener"])
    assert "LEVEL_DAMPENED" in ahead["flags"]
    behind = m.expected_move_1m("UP", 0.68, 18.7, None, {"support": 23900.0}, 24000, P)
    assert behind["muFavPts"] == pytest.approx(no_lvl["muFavPts"])


def test_non_numeric_provenance_keys_are_never_treated_as_prices():
    """The levels dict also carries an asOf stamp; only support/resistance are
    prices and everything else must be ignored, not coerced."""
    res = m.expected_move_1m("UP", 0.68, 18.7, None,
                             {"support": 23900.0, "resistance": 24005.0,
                              "prevClose": 23950.0, "asOf": "2026-08-19T15:30:00+05:30"},
                             24000, P)
    assert "LEVEL_DAMPENED" in res["flags"]
    assert isinstance(res["muFavPts"], float)


# ── probabilities ────────────────────────────────────────────────────────────
def test_p15_never_exceeds_p10_and_bounds():
    c = _score()
    assert 0.0 <= c["p15"] <= c["p10"] <= 1.0


def test_probability_monotone_in_mu():
    lo = _score(mu_fav=2.0)
    hi = _score(mu_fav=12.0)
    assert hi["p10"] >= lo["p10"]
    assert hi["p15"] >= lo["p15"]


def test_excursion_root_matches_premium_curve():
    d, g = 0.52, 0.002
    for target in (10.0, 15.0):
        y = m._spot_excursion_for_target(target, d, g)
        assert d * y + 0.5 * g * y * y == pytest.approx(target, abs=1e-9)


def test_gamma_zero_guard_and_tiny_delta_guard():
    y = m._spot_excursion_for_target(10.0, 0.5, 0.0)
    assert y == pytest.approx(20.0)
    c = _score(delta=0.01, gamma=0.0)
    assert "DELTA_TOO_SMALL" in c["flags"]
    assert c["p10"] <= 0.01


# ── rankings ─────────────────────────────────────────────────────────────────
def test_rankings_are_independent():
    # High-delta candidate wins MAX MOVEMENT; low-adverse tight-spread one wins RISK-ADJUSTED.
    a = _score(delta=0.80, gamma=0.001, spread_pts=6.0, oi_score=0.2, vol_score=0.2)
    b = _score(delta=0.50, gamma=0.003, spread_pts=0.5, oi_score=1.0, vol_score=1.0)
    a["label"], b["label"] = "S1", "S3"
    max_w, risk_w = m.rank_candidates([a, b])
    assert max_w == "S1"
    assert risk_w == "S3"
    assert a["rankMax"] == 1 and b["rankRisk"] == 1


def test_rank_empty_and_nonviable():
    assert m.rank_candidates([]) == (None, None)
    c = _score()
    c["viable"] = False
    c["label"] = "S2"
    assert m.rank_candidates([c]) == (None, None)
    assert c["rankMax"] is None


# ── NO TRADE guards ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("direction,conf,avail,expected", [
    (None, None, {}, "NO_DIRECTION"),
    ("FLAT", 0.9, {}, "DIRECTION_FLAT"),
    ("NO_TRADE", 0.9, {}, "DIRECTION_FLAT"),
    ("UP", 0.40, {}, "LOW_CONFIDENCE"),
    ("UP", None, {}, "LOW_CONFIDENCE"),
    ("UP", 0.70, {"strikes": False}, "NO_STRIKES"),
    ("UP", 0.70, {"strikes": True, "spotRef": False}, "NO_SPOT_REFERENCE"),
    ("UP", 0.70, {"strikes": True, "spotRef": True, "optionBaseline": False}, "NO_OPTION_BASELINE"),
    ("UP", 0.70, {"strikes": True, "spotRef": True, "optionBaseline": True}, None),
])
def test_no_trade_guard_order(direction, conf, avail, expected):
    assert m.no_trade_reason(direction, conf, avail, P) == expected


def test_missing_live_preopen_greeks_is_not_a_no_trade_condition():
    """Fyers does not refresh IV/Greeks/OI-change while the market is closed.
    A previous-session baseline is a COMPLETE information set for this
    prediction — absence of live pre-open Greeks must never block it."""
    avail = {"strikes": True, "spotRef": True, "optionBaseline": True}
    assert m.no_trade_reason("UP", 0.70, avail, P) is None
    # Only the total absence of any previous-session option data blocks.
    avail["optionBaseline"] = False
    assert m.no_trade_reason("UP", 0.70, avail, P) == "NO_OPTION_BASELINE"


# ── spread / liquidity flags ─────────────────────────────────────────────────
def test_spread_estimated_when_missing():
    c = _score(spread_pts=None)
    assert "SPREAD_ESTIMATED" in c["flags"]
    assert c["spreadPts"] == pytest.approx(max(0.05 * 145.0, 0.5))
    c2 = _score(oi_score=None, vol_score=None)
    assert "OI_UNAVAILABLE" in c2["flags"] and "VOLUME_UNAVAILABLE" in c2["flags"]


def test_rel_iv_penalty():
    plain = _score(iv_pct=12.4)
    pen = _score(iv_pct=12.4 * 1.2)
    assert "REL_IV_PENALIZED" in pen["flags"]
    assert pen["scoreRisk"] < plain["scoreRisk"]


# ── params overlay ───────────────────────────────────────────────────────────
def test_load_params_file_overlay(tmp_path, monkeypatch):
    f = tmp_path / "opening_move_params.json"
    f.write_text(json.dumps({"driftFrac": 0.9}))
    monkeypatch.setattr(m, "_params_path", lambda: f)
    m._cached_params = None
    p = m.load_params(force_reload=True)
    assert p["driftFrac"] == 0.9
    assert p["openVolMultiplier"] == 2.0  # defaults preserved
    m._cached_params = None


# ── outcomes ─────────────────────────────────────────────────────────────────
def test_compute_outcomes_known_series():
    # open 100; +12 at t=30 (mfe 12, tt10=30); dip to 97 at t=45 (mae -3);
    # ends minute at 105; +16 at t=200 within 3m horizon.
    series = [(0, 100.0), (30, 112.0), (45, 97.0), (59, 105.0),
              (120, 108.0), (200, 116.0), (290, 110.0)]
    out = {o["horizonS"]: o for o in m.compute_outcomes(series)}
    o1 = out[60]
    assert o1["openPremium"] == 100.0
    assert o1["mfePts"] == 12.0 and o1["maePts"] == -3.0
    assert o1["hit10"] is True and o1["tt10S"] == 30
    assert o1["hit15"] is False and o1["tt15S"] is None
    assert o1["movePts"] == 5.0 and o1["samples"] == 4
    o3 = out[180]
    assert o3["hit15"] is False
    o5 = out[300]
    assert o5["hit15"] is True and o5["tt15S"] == 200
    assert m.compute_outcomes([]) == []
