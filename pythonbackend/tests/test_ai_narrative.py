"""Rules-only narrative/evidence generator ("LLM optional" architecture).

The rules engine already produces a complete recommendation with zero LLM
involvement; these tests pin the one thing that changed here — the
degraded-path explanation cites real pack numbers instead of a bare one-line
placeholder — and the contract that makes that safe: never fabricate a
number that isn't actually present in rules_output/pack_summary.
"""
from __future__ import annotations

from app.ai_intel.llm import narrative as nar


def _rules_output(**overrides):
    base = {
        "direction": "UP",
        "confidence_raw": 0.62,
        "direction_score": 0.24,
        "direction_components": {"maxPainPull": 0.4, "pcrSignal": None, "regimeSignal": -0.1},
        "direction_reason": None,
        "iv_state": "LOW",
        "strategy_rec": "long-straddle",
        "strategy_reason": "IV rank low, expect expansion",
        "strikes_json": [],
        "entry_window": "09:15-09:25, or after first 3-min close confirms direction",
        "risk_json": {"invalidationLevel": 24380.5},
    }
    base.update(overrides)
    return base


def _pack_summary(**overrides):
    base = {
        "chain": {
            "spotPrice": 24500.0,
            "maxPainStrike": 24400.0,
            "pcr": {"pcrOi": 1.12},
            "ivRank": {"value": 18.0},
        },
        "regime": {"priceRegime": "TRENDING_UP", "indicatorRegime": "BULLISH"},
    }
    base.update(overrides)
    return base


# ── reasoning: literal lead phrase preserved (existing test contract) ──────

def test_lead_phrase_matches_existing_assertions():
    text = nar.build_rules_only_reasoning(_rules_output(), _pack_summary())
    assert "Rules-only recommendation" in text
    assert "direction=UP" in text and "posture=long-straddle" in text


def test_reasoning_never_claims_ai_authorship():
    text = nar.build_rules_only_reasoning(_rules_output(), _pack_summary())
    assert "LLM review unavailable this run" in text


# ── reasoning: cites real numbers rather than a bare placeholder ──────────

def test_reasoning_cites_pack_numbers_when_available():
    text = nar.build_rules_only_reasoning(_rules_output(), _pack_summary())
    assert "24,500" in text          # spot
    assert "24,400" in text          # max pain
    assert "1.12" in text            # PCR(OI)
    assert "18" in text              # IV rank
    assert "TRENDING_UP" in text and "BULLISH" in text


def test_reasoning_cites_direction_drivers_with_sign():
    text = nar.build_rules_only_reasoning(_rules_output(), _pack_summary())
    assert "Max Pain pull +0.40" in text
    assert "regime -0.10" in text
    # pcrSignal was None in direction_components -> must not appear as a driver
    drivers_clause = text.split("Drivers:")[1].split(".")[0]
    assert "PCR" not in drivers_clause


def test_reasoning_includes_entry_window_and_invalidation():
    text = nar.build_rules_only_reasoning(_rules_output(), _pack_summary())
    assert "Entry window: 09:15-09:25" in text
    assert "Invalidation near 24,380.5" in text


# ── reasoning: never fabricates a number that isn't there ─────────────────

def test_reasoning_omits_missing_pack_fields_without_placeholders():
    text = nar.build_rules_only_reasoning(_rules_output(), pack_summary=None)
    assert "None" not in text
    assert "Pack:" not in text  # no facts were available at all


def test_reasoning_handles_empty_pack_summary_dict():
    text = nar.build_rules_only_reasoning(_rules_output(), {})
    assert "None" not in text


def test_reasoning_no_trade_no_feature_signal():
    rules = _rules_output(direction="NO_TRADE", confidence_raw=None,
                           direction_components={"maxPainPull": None, "pcrSignal": None, "regimeSignal": None},
                           direction_reason="NO_FEATURE_SIGNAL_AVAILABLE",
                           strategy_rec="stay-out", strategy_reason=None,
                           entry_window="NONE", risk_json={"invalidationLevel": None})
    text = nar.build_rules_only_reasoning(rules, {})
    assert "No direction signal was available" in text
    assert "Entry window:" not in text     # NONE window must not be printed
    assert "Confidence" not in text
    assert "Invalidation" not in text


def test_reasoning_never_crashes_on_minimal_rules_output():
    # Only the two required-by-.get fields present — everything else absent.
    text = nar.build_rules_only_reasoning({"direction": "FLAT"}, None)
    assert "direction=FLAT" in text
    assert "posture=stay-out" in text


# ── evidence: deterministic chips, no placeholders ─────────────────────────

def test_evidence_includes_available_pack_and_component_metrics():
    ev = nar.build_rules_only_evidence(_rules_output(), _pack_summary())
    metrics = {e["metric"]: e["claimedValue"] for e in ev}
    assert metrics["spotPrice"] == 24500.0
    assert metrics["maxPainStrike"] == 24400.0
    assert metrics["pcrOi"] == 1.12
    assert metrics["ivRank"] == 18.0
    assert metrics["priceRegime"] == "TRENDING_UP"
    assert metrics["maxPainPull"] == 0.4
    assert metrics["regimeSignal"] == -0.1
    assert "pcrSignal" not in metrics  # was None -> must not appear as a fabricated 0


def test_evidence_shape_matches_the_llm_path_and_frontend_contract():
    """schemas.LlmEvidenceClaim and AiTodayCard.tsx both key on `metric` +
    `claimedValue` — a rules-only chip using a different key would render
    blank in the UI instead of erroring, so this is pinned explicitly."""
    ev = nar.build_rules_only_evidence(_rules_output(), _pack_summary())
    assert ev
    for entry in ev:
        assert set(entry.keys()) == {"metric", "claimedValue", "note"}


def test_evidence_is_empty_list_never_none_when_nothing_available():
    ev = nar.build_rules_only_evidence({"direction": "NO_TRADE"}, {})
    assert ev == []


def test_evidence_never_includes_a_none_claimed_value():
    ev = nar.build_rules_only_evidence(_rules_output(), {})
    assert all(e["claimedValue"] is not None for e in ev)


# ── Factors checklist: independent of degraded, sign -> verdict, agree logic ─

def test_factors_labels_and_display_values():
    factors = nar.build_direction_factors(_rules_output(), _pack_summary())
    by_label = {f["label"]: f for f in factors}
    assert by_label["Max Pain"]["displayValue"] == "24,400"
    assert by_label["Regime"]["displayValue"] == "TRENDING_UP"
    assert by_label["IV Rank"]["displayValue"] == "18"
    # pcrSignal was None in the fixture -> PCR factor must not appear at all
    assert "PCR" not in by_label


def test_factors_verdict_from_component_sign():
    factors = nar.build_direction_factors(_rules_output(), _pack_summary())
    by_label = {f["label"]: f for f in factors}
    assert by_label["Max Pain"]["verdict"] == "BULLISH"   # +0.4
    assert by_label["Regime"]["verdict"] == "BEARISH"     # -0.1


def test_factors_agree_flags_direction_matching_component_sign():
    # direction=UP: the BULLISH (+) factor agrees, the BEARISH (-) one conflicts.
    factors = nar.build_direction_factors(_rules_output(direction="UP"), _pack_summary())
    by_label = {f["label"]: f for f in factors}
    assert by_label["Max Pain"]["agree"] is True
    assert by_label["Regime"]["agree"] is False


def test_factors_agree_flips_for_down_direction():
    factors = nar.build_direction_factors(_rules_output(direction="DOWN"), _pack_summary())
    by_label = {f["label"]: f for f in factors}
    assert by_label["Max Pain"]["agree"] is False
    assert by_label["Regime"]["agree"] is True


def test_factors_never_show_agreement_for_flat_or_no_trade():
    """No committed lean -> nothing to agree/disagree with, even though the
    components themselves are still signed."""
    for direction in ("FLAT", "NO_TRADE"):
        factors = nar.build_direction_factors(_rules_output(direction=direction), _pack_summary())
        assert all(f["agree"] is None for f in factors)


def test_factors_neutral_component_never_claims_agreement():
    rules = _rules_output(direction_components={"maxPainPull": 0.0, "pcrSignal": None, "regimeSignal": None})
    factors = nar.build_direction_factors(rules, _pack_summary())
    assert factors[0]["verdict"] == "NEUTRAL"
    assert factors[0]["agree"] is None


def test_factors_iv_rank_is_informational_only_never_agrees():
    factors = nar.build_direction_factors(_rules_output(iv_state="HIGH"), _pack_summary())
    iv = next(f for f in factors if f["label"] == "IV Rank")
    assert iv["verdict"] == "HIGH"
    assert iv["agree"] is None


def test_factors_omit_iv_rank_when_unknown_never_fabricate():
    factors = nar.build_direction_factors(_rules_output(iv_state="UNKNOWN"), _pack_summary())
    assert not any(f["label"] == "IV Rank" for f in factors)


def test_factors_computed_even_when_not_degraded():
    """Factors are rules facts, not an LLM-absence fallback — they must not
    be gated on degraded/reasoning at all."""
    rules = _rules_output()
    assert "degraded" not in rules  # the function never even looks at that key
    factors = nar.build_direction_factors(rules, _pack_summary())
    assert factors


def test_factors_empty_list_never_none_with_no_pack():
    factors = nar.build_direction_factors({"direction": "NO_TRADE"}, None)
    assert factors == []


def test_factors_never_crash_on_minimal_rules_output():
    factors = nar.build_direction_factors({"direction": "FLAT"}, {})
    assert factors == []
