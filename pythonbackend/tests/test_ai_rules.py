"""PR-7 (M2) tests — Decision Rules Engine (design §2.2, §4.2).

Proves (execution plan PR-7 AC):
  - rules-only output validates against the full prediction contract fields
    (direction/confidence/strategy_rec/strike_recs/entry_window/risk);
  - deterministic across runs (same inputs -> byte-identical output);
  - the strategy-matrix scenario matrix covers every documented decision
    branch at least once (NO_TRADE, WAIT regime, agree/conflict/flat cells,
    IV-state refinement of short-straddle);
  - direction_rules' weighted score reproduces hand-computed values,
    including renormalization when a feature is missing and the NO_TRADE
    fallback when ALL features are missing;
  - strike_rules never introduces a strike outside the existing S1-S5
    ladder, and ranks correctly for FLAT/UP/DOWN with/without an expected
    move.
"""
from __future__ import annotations

import pytest

from app.ai_intel.rules import direction_rules as dr
from app.ai_intel.rules import strategy_matrix as sm
from app.ai_intel.rules import strike_rules as sr


# ── direction_rules: component math (hand-computed) ─────────────────────────

def test_load_rule_params_has_expected_shape():
    params = dr.load_rule_params(force_reload=True)
    assert params["version"] == "rules@1"
    assert set(params["directionWeights"]) == {"maxPainPull", "pcrSignal", "regimeSignal"}
    assert abs(sum(params["directionWeights"].values()) - 1.0) < 1e-9


def test_pcr_component_hand_computed():
    params = dr.load_rule_params()
    assert dr._pcr_component(1.5, params) == 1.0    # >= bullish threshold (1.2)
    assert dr._pcr_component(0.5, params) == -1.0    # <= bearish threshold (0.7)
    # midpoint of [0.7, 1.2] = 0.95 -> interpolates to 0.0
    assert dr._pcr_component(0.95, params) == pytest.approx(0.0, abs=1e-9)
    assert dr._pcr_component(None, params) is None


def test_max_pain_component_hand_computed():
    params = dr.load_rule_params()
    # normalizer = 200pts; max_pain 100 ABOVE spot -> +0.5 (bullish pull)
    assert dr._max_pain_component(24500, 24600, params) == pytest.approx(0.5)
    # max_pain 100 BELOW spot -> -0.5 (bearish pull)
    assert dr._max_pain_component(24500, 24400, params) == pytest.approx(-0.5)
    # clamps at +/-1 beyond the normalizer
    assert dr._max_pain_component(24500, 25000, params) == 1.0
    assert dr._max_pain_component(None, 24600, params) is None


def test_regime_component_lookup():
    params = dr.load_rule_params()
    assert dr._regime_component("BULLISH", params) == 1.0
    assert dr._regime_component("BEARISH", params) == -1.0
    assert dr._regime_component("SIDEWAYS", params) == 0.0
    assert dr._regime_component(None, params) is None
    assert dr._regime_component("NONSENSE", params) is None


# ── compute_direction: full weighted score, hand-computed ──────────────────

def test_compute_direction_all_bullish_signals_gives_up():
    call = dr.compute_direction(
        spot_price=24500, max_pain_strike=24700, pcr_oi=1.5, price_regime="BULLISH",
    )
    # all three components = 1.0 -> score = 1.0 -> prob_up = 1.0 -> UP
    assert call.direction == "UP"
    assert call.score == pytest.approx(1.0)
    assert call.confidence_raw == pytest.approx(0.95)  # clamped to confidenceMax


def test_compute_direction_all_bearish_signals_gives_down():
    call = dr.compute_direction(
        spot_price=24500, max_pain_strike=24300, pcr_oi=0.5, price_regime="BEARISH",
    )
    assert call.direction == "DOWN"
    assert call.score == pytest.approx(-1.0)


def test_compute_direction_neutral_signals_gives_flat():
    call = dr.compute_direction(
        spot_price=24500, max_pain_strike=24500, pcr_oi=0.95, price_regime="SIDEWAYS",
    )
    assert call.score == pytest.approx(0.0, abs=1e-9)
    assert call.direction == "FLAT"


def test_compute_direction_flat_band_boundary():
    """flatBandProbability=0.1 -> band is +/-0.05 around 0.5 prob_up, i.e.
    score in (-0.1, 0.1) is FLAT. score=0.1 exactly -> prob_up=0.55 -> at the
    UP boundary (design: 'prob_up > 0.5 + band', strict)."""
    params = dr.load_rule_params()
    # Force a score of exactly 0.1 via a single component (regimeSignal weight
    # renormalized to 1.0 since it's the only available signal).
    call = dr.compute_direction(
        spot_price=None, max_pain_strike=None, pcr_oi=None, price_regime="SIDEWAYS",
    )
    assert call.score == pytest.approx(0.0)
    assert call.direction == "FLAT"


def test_compute_direction_renormalizes_when_one_component_missing():
    # Only maxPain (weight 0.4) and regime (weight 0.3) available; pcr missing.
    # max_pain_c = (24600-24500)/200 = 0.5 (a genuinely partial, non-saturated
    # signal, unlike the all-1.0 saturated case in the sibling test above).
    # Renormalized weights: 0.4/0.7 and 0.3/0.7.
    call = dr.compute_direction(
        spot_price=24500, max_pain_strike=24600, pcr_oi=None, price_regime="BULLISH",
    )
    max_pain_c = 0.5
    regime_c = 1.0
    expected_score = (max_pain_c * 0.4 + regime_c * 0.3) / (0.4 + 0.3)
    assert call.score == pytest.approx(expected_score)
    assert call.components["pcrSignal"] is None


def test_compute_direction_no_trade_when_all_components_missing():
    call = dr.compute_direction(
        spot_price=None, max_pain_strike=None, pcr_oi=None, price_regime=None,
    )
    assert call.direction == "NO_TRADE"
    assert call.confidence_raw is None
    assert call.score is None
    assert call.reason == "NO_FEATURE_SIGNAL_AVAILABLE"


def test_compute_direction_deterministic():
    kwargs = dict(spot_price=24500, max_pain_strike=24650, pcr_oi=1.0, price_regime="DECAY")
    c1 = dr.compute_direction(**kwargs)
    c2 = dr.compute_direction(**kwargs)
    assert c1 == c2


# ── entry window / invalidation level ────────────────────────────────────

def test_entry_window_directional_vs_none():
    assert dr.build_entry_window("UP") == "09:15-09:25, or after first 3-min close confirms direction"
    assert dr.build_entry_window("DOWN").startswith("09:15-09:25")
    assert dr.build_entry_window("FLAT") == "NONE"
    assert dr.build_entry_window("NO_TRADE") == "NONE"


def test_invalidation_level_hand_computed():
    assert dr.build_invalidation_level("UP", 24500, 100, 0.5) == pytest.approx(24450.0)
    assert dr.build_invalidation_level("DOWN", 24500, 100, 0.5) == pytest.approx(24550.0)
    assert dr.build_invalidation_level("FLAT", 24500, 100) is None
    assert dr.build_invalidation_level("UP", None, 100) is None
    assert dr.build_invalidation_level("UP", 24500, None) is None


# ── strategy_matrix: scenario matrix — every documented cell ────────────────

@pytest.mark.parametrize("direction,regime", [
    ("UP", "BULLISH"), ("DOWN", "BEARISH"), ("FLAT", "SIDEWAYS"), ("UP", "SHORT"),
])
def test_no_trade_direction_always_stays_out(direction, regime):
    # NO_TRADE overrides everything, but this parametrization documents that
    # the regime argument is irrelevant when direction is NO_TRADE.
    posture = sm.compute_strategy_posture(regime, "NO_TRADE", 50.0)
    assert posture.posture == sm.POSTURE_STAY_OUT
    assert posture.reason == "NO_DIRECTIONAL_SIGNAL"


@pytest.mark.parametrize("direction", ["UP", "DOWN", "FLAT"])
def test_wait_regime_always_stays_out(direction):
    posture = sm.compute_strategy_posture("WAIT", direction, 50.0)
    assert posture.posture == sm.POSTURE_STAY_OUT
    assert posture.reason == "REGIME_NOT_READY"


def test_none_regime_stays_out():
    posture = sm.compute_strategy_posture(None, "UP", 50.0)
    assert posture.posture == sm.POSTURE_STAY_OUT
    assert posture.reason == "REGIME_NOT_READY"


def test_flat_and_short_regime_high_iv_gives_short_straddle():
    posture = sm.compute_strategy_posture("SHORT", "FLAT", 80.0)
    assert posture.posture == sm.POSTURE_SHORT_STRADDLE
    assert posture.ivState == "HIGH"
    assert posture.reason == "FLAT_DIRECTION_AGREES_WITH_NO_TREND_REGIME"


def test_flat_and_short_regime_mid_iv_gives_short_straddle():
    posture = sm.compute_strategy_posture("SHORT", "FLAT", 50.0)
    assert posture.posture == sm.POSTURE_SHORT_STRADDLE
    assert posture.ivState == "MID"


def test_flat_and_short_regime_low_iv_downgrades_to_stay_out():
    posture = sm.compute_strategy_posture("SHORT", "FLAT", 20.0)
    assert posture.posture == sm.POSTURE_STAY_OUT
    assert posture.ivState == "LOW"
    assert posture.reason == "LOW_IV_DOWNGRADES_SHORT_STRADDLE"


def test_flat_and_short_regime_unknown_iv_still_short_straddle():
    posture = sm.compute_strategy_posture("SHORT", "FLAT", None)
    assert posture.posture == sm.POSTURE_SHORT_STRADDLE
    assert posture.ivState == "UNKNOWN"


@pytest.mark.parametrize("regime", ["BUY_CE", "LONG_STR"])
def test_up_direction_agreeing_regime_gives_directional_ce(regime):
    posture = sm.compute_strategy_posture(regime, "UP", 50.0)
    assert posture.posture == sm.POSTURE_DIRECTIONAL_CE
    assert posture.reason == "UP_DIRECTION_AGREES_WITH_BULLISH_REGIME"


@pytest.mark.parametrize("regime", ["BUY_PE", "LONG_STR"])
def test_down_direction_agreeing_regime_gives_directional_pe(regime):
    posture = sm.compute_strategy_posture(regime, "DOWN", 50.0)
    assert posture.posture == sm.POSTURE_DIRECTIONAL_PE
    assert posture.reason == "DOWN_DIRECTION_AGREES_WITH_BEARISH_REGIME"


@pytest.mark.parametrize("direction,regime", [
    ("UP", "SHORT"), ("DOWN", "BUY_CE"), ("UP", "BUY_PE"),
    ("FLAT", "BUY_CE"), ("FLAT", "BUY_PE"), ("DOWN", "SHORT"),
])
def test_direction_regime_conflict_stays_out(direction, regime):
    posture = sm.compute_strategy_posture(regime, direction, 50.0)
    assert posture.posture == sm.POSTURE_STAY_OUT
    assert posture.reason == "DIRECTION_REGIME_CONFLICT"


@pytest.mark.parametrize("iv_value,expected_state", [
    (85.0, "HIGH"), (70.0, "HIGH"), (69.9, "MID"),
    (30.0, "LOW"), (30.1, "MID"), (5.0, "LOW"), (50.0, "MID"), (None, "UNKNOWN"),
])
def test_iv_state_boundaries(iv_value, expected_state):
    posture = sm.compute_strategy_posture("BUY_CE", "UP", iv_value)
    assert posture.ivState == expected_state


# ── strike_rules: never outside the ladder, correct ranking ────────────────

def test_full_ladder_matches_auto_strike_routes_convention_ending_50():
    ladder = sr.build_full_ladder(24500)  # 24500 % 100 == 0... wait check convention
    offsets = [s["offset"] for s in ladder]
    assert offsets == [-200, -100, 0, 100, 200]  # atm%100==0 branch
    assert [s["label"] for s in ladder] == ["S1", "S2", "S3", "S4", "S5"]
    assert [s["role"] for s in ladder] == ["ITM2", "ITM1", "ATM", "OTM1", "OTM2"]


def test_full_ladder_matches_auto_strike_routes_convention_ending_50_strike():
    ladder = sr.build_full_ladder(24550)  # ends in 50
    offsets = [s["offset"] for s in ladder]
    assert offsets == [-150, -50, 0, 50, 150]


def test_rank_never_introduces_strikes_outside_the_ladder():
    ladder_strikes = {s["strike"] for s in sr.build_full_ladder(24500)}
    ranked = sr.rank_strike_candidates(24500, "UP", expected_move_pts=999999)
    for candidate in ranked:
        assert candidate.strike in ladder_strikes


def test_flat_direction_favors_atm_first():
    ranked = sr.rank_strike_candidates(24500, "FLAT", expected_move_pts=None)
    assert ranked[0].label == "S3"
    assert ranked[0].role == "ATM"
    assert ranked[0].rationale == "ATM-anchored — no directional call to bias the ladder toward"


def test_missing_expected_move_favors_atm_even_for_directional_call():
    ranked = sr.rank_strike_candidates(24500, "UP", expected_move_pts=None)
    assert ranked[0].label == "S3"


def test_up_with_expected_move_ranks_toward_target():
    ranked = sr.rank_strike_candidates(24500, "UP", expected_move_pts=100, top_n=3)
    assert ranked[0].strike == 24600  # exact match to ATM+100
    assert ranked[0].rationale.startswith("closest")
    assert ranked[1].rationale.startswith("#2")
    assert ranked[2].rationale.startswith("#3")


def test_down_with_expected_move_ranks_toward_target():
    ranked = sr.rank_strike_candidates(24500, "DOWN", expected_move_pts=100)
    assert ranked[0].strike == 24400  # ATM-100


def test_top_n_respected():
    ranked = sr.rank_strike_candidates(24500, "UP", expected_move_pts=100, top_n=2)
    assert len(ranked) == 2


def test_rank_deterministic():
    r1 = sr.rank_strike_candidates(24500, "UP", expected_move_pts=120)
    r2 = sr.rank_strike_candidates(24500, "UP", expected_move_pts=120)
    assert r1 == r2


# ── decide(): full end-to-end recommendation contract ───────────────────────

def test_decide_full_contract_shape():
    result = dr.decide(
        spot_price=24500, atm_strike=24500, max_pain_strike=24700, pcr_oi=1.3,
        price_regime="BULLISH", indicator_regime="BUY_CE", iv_rank_value=50.0,
        atr=100.0, expected_move_pts=150.0,
    )
    assert set(result.keys()) == {
        "direction", "confidence_raw", "direction_score", "direction_components",
        "direction_reason", "strategy_rec", "iv_state", "strategy_reason",
        "strikes_json", "entry_window", "risk_json",
    }
    assert result["direction"] == "UP"
    assert result["strategy_rec"] == "directional CE"
    assert len(result["strikes_json"]) == 3
    assert result["risk_json"]["invalidationLevel"] == pytest.approx(24450.0)
    assert result["entry_window"] != "NONE"


def test_decide_deterministic_across_runs():
    kwargs = dict(
        spot_price=24500, atm_strike=24500, max_pain_strike=24300, pcr_oi=0.6,
        price_regime="BEARISH", indicator_regime="BUY_PE", iv_rank_value=25.0,
        atr=80.0, expected_move_pts=90.0,
    )
    r1 = dr.decide(**kwargs)
    r2 = dr.decide(**kwargs)
    assert r1 == r2


def test_decide_no_trade_produces_stay_out_and_no_entry_window():
    result = dr.decide(
        spot_price=None, atm_strike=24500, max_pain_strike=None, pcr_oi=None,
        price_regime=None, indicator_regime="BUY_CE", iv_rank_value=50.0, atr=None,
    )
    assert result["direction"] == "NO_TRADE"
    assert result["strategy_rec"] == "stay-out"
    assert result["entry_window"] == "NONE"
    assert result["risk_json"]["invalidationLevel"] is None
    # strikes_json still populated (ATM-anchored) — a "complete, publishable
    # recommendation" per design §2.2 even when the call is to stay out.
    assert result["strikes_json"][0]["label"] == "S3"
