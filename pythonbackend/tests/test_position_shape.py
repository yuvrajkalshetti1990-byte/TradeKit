"""C6 Phase 2 — position-shape classifier.

Pure, offline, no DB and no broker. Covers the full precedence ladder for
{STR, CE_ONLY, PE_ONLY} x {SHORT, LONG}, every fail-closed path, and the
invariant that expected quantity is NEVER re-derived from config.
"""
from __future__ import annotations

import pytest

from app.strategy.position_shape import (
    BLOCKING_SHAPE_VERDICTS,
    SHAPE_CLEAN,
    SHAPE_MISSING_LEG,
    SHAPE_QTY_MISMATCH,
    SHAPE_UNEXPECTED_LEG,
    SHAPE_UNKNOWN,
    SHAPE_WRONG_SHAPE,
    ExpectedPosition,
    classify_position,
    classify_shape,
    expected_legs,
    normalize_option_type,
)

# SHORT holds negative net qty, LONG positive. 6 lots x 65 = 390.
SHORT, LONG = -390, 390


def _v(expected, observed, **kw):
    return classify_shape(expected, observed, **kw).verdict


# ── shape → leg mapping ─────────────────────────────────────────────────────

@pytest.mark.parametrize("mode,legs", [
    ("STR", ["CE", "PE"]), ("CE", ["CE"]), ("PE", ["PE"]),
    ("BOTH", ["CE", "PE"]), ("CE_ONLY", ["CE"]), ("PE_ONLY", ["PE"]),
    ("str", ["CE", "PE"]), (" ce_only ", ["CE"]),
])
def test_expected_legs_mapping(mode, legs):
    assert sorted(expected_legs(mode, SHORT)) == legs


@pytest.mark.parametrize("junk", ["", "XX", "STRADDLE_CE", None, "CALL", 7])
def test_expected_legs_rejects_junk(junk):
    assert expected_legs(junk, SHORT) == {}


def test_normalize_accepts_enum_like():
    class _OT:
        value = "CE"
    assert normalize_option_type(_OT()) == "CE"
    assert normalize_option_type("BOTH") == "STR"


# ── CLEAN, both directions, all three shapes ────────────────────────────────

@pytest.mark.parametrize("side_qty", [SHORT, LONG], ids=["SHORT", "LONG"])
@pytest.mark.parametrize("mode", ["STR", "CE_ONLY", "PE_ONLY"])
def test_clean_all_shapes_both_sides(mode, side_qty):
    exp = expected_legs(mode, side_qty)
    assert _v(exp, dict(exp)) == SHAPE_CLEAN


def test_ce_only_clean_is_the_case_the_old_chain_called_broker_flat():
    """The canonical C6 defect: a CE_ONLY short holds no PE leg by design.

    The retired Fyers block read `not ce_pos or not pe_pos` as "Broker flat" and wiped
    engine state for a position that was still open."""
    assert _v(expected_legs("CE_ONLY", SHORT), {"CE": SHORT}) == SHAPE_CLEAN
    assert _v(expected_legs("PE_ONLY", SHORT), {"PE": SHORT}) == SHAPE_CLEAN


# ── the precedence ladder ───────────────────────────────────────────────────

@pytest.mark.parametrize("side_qty", [SHORT, LONG], ids=["SHORT", "LONG"])
def test_missing_expected_leg(side_qty):
    assert _v({"CE": side_qty, "PE": side_qty}, {"CE": side_qty}) == SHAPE_MISSING_LEG
    assert _v({"CE": side_qty, "PE": side_qty}, {"PE": side_qty}) == SHAPE_MISSING_LEG
    assert _v({"CE": side_qty}, {}) == SHAPE_MISSING_LEG


@pytest.mark.parametrize("side_qty", [SHORT, LONG], ids=["SHORT", "LONG"])
def test_unexpected_leg(side_qty):
    assert _v({"CE": side_qty}, {"CE": side_qty, "PE": side_qty}) == SHAPE_UNEXPECTED_LEG
    assert _v({"PE": side_qty}, {"CE": side_qty, "PE": side_qty}) == SHAPE_UNEXPECTED_LEG


@pytest.mark.parametrize("side_qty", [SHORT, LONG], ids=["SHORT", "LONG"])
def test_wrong_position_shape(side_qty):
    # holds the opposite leg entirely
    assert _v({"CE": side_qty}, {"PE": side_qty}) == SHAPE_WRONG_SHAPE
    assert _v({"PE": side_qty}, {"CE": side_qty}) == SHAPE_WRONG_SHAPE


def test_precedence_wrong_shape_beats_missing_and_unexpected_and_qty():
    """All three lower rules are simultaneously true; rule 2 must win."""
    assert _v({"CE": SHORT}, {"PE": -325}) == SHAPE_WRONG_SHAPE


def test_precedence_missing_beats_qty():
    assert _v({"CE": SHORT, "PE": SHORT}, {"CE": -325}) == SHAPE_MISSING_LEG


@pytest.mark.parametrize("side_qty", [SHORT, LONG], ids=["SHORT", "LONG"])
def test_quantity_mismatch(side_qty):
    half = side_qty // 2
    assert _v({"CE": side_qty}, {"CE": half}) == SHAPE_QTY_MISMATCH
    # partial exit on one leg of a straddle
    assert _v({"CE": side_qty, "PE": side_qty},
              {"CE": side_qty, "PE": half}) == SHAPE_QTY_MISMATCH


def test_sign_is_not_our_authority():
    """Direction disagreement belongs to POSITION_SIGN_MISMATCH. Duplicating it here
    would create two authorities for one fact."""
    assert _v({"CE": SHORT}, {"CE": LONG}) == SHAPE_CLEAN


def test_zero_qty_broker_leg_is_absent_not_a_quantity_delta():
    assert _v({"CE": SHORT, "PE": SHORT}, {"CE": SHORT, "PE": 0}) == SHAPE_MISSING_LEG


# ── fail-closed ─────────────────────────────────────────────────────────────

def test_unknown_when_quantity_could_not_be_established():
    """No live_orders rows for a leg → None → UNKNOWN. It must NEVER be back-filled
    from config: per-strike lots are mutable mid-session."""
    assert _v({"CE": None}, {"CE": SHORT}) == SHAPE_UNKNOWN
    assert _v({"CE": SHORT, "PE": None}, {"CE": SHORT, "PE": SHORT}) == SHAPE_UNKNOWN


def test_unknown_when_shape_unrecognised():
    assert _v(expected_legs("XX", SHORT), {}) == SHAPE_UNKNOWN
    assert _v({}, {"CE": SHORT}) == SHAPE_UNKNOWN


def test_unknown_when_position_book_not_fetched():
    """An unfetched book must never read as 'broker flat' — that conflation is exactly
    what made the retired Fyers chain destructive."""
    assert _v({"CE": SHORT}, {"CE": SHORT}, observed_known=False) == SHAPE_UNKNOWN
    assert _v({"CE": SHORT}, {}, observed_known=False) == SHAPE_UNKNOWN


def test_unknown_on_unrecognised_leg_name():
    assert _v({"XX": SHORT}, {"XX": SHORT}) == SHAPE_UNKNOWN


def test_every_non_clean_verdict_is_blocking():
    for v in (SHAPE_MISSING_LEG, SHAPE_UNEXPECTED_LEG, SHAPE_WRONG_SHAPE,
              SHAPE_QTY_MISMATCH, SHAPE_UNKNOWN):
        assert v in BLOCKING_SHAPE_VERDICTS
    assert SHAPE_CLEAN not in BLOCKING_SHAPE_VERDICTS


# ── ExpectedPosition binding ────────────────────────────────────────────────

def test_classify_position_carries_identity():
    pos = ExpectedPosition(trade_id="T1", strike_label="S3", strategy_side="SHORT",
                           option_type="CE", legs={"CE": SHORT},
                           symbols={"CE": "NIFTY25000CE"})
    v = classify_position(pos, {})
    assert v.verdict == SHAPE_MISSING_LEG
    assert v.trade_id == "T1" and v.strategy_side == "SHORT"
    assert v.is_blocking


def test_verdict_detail_is_operator_actionable():
    v = classify_shape({"CE": SHORT, "PE": SHORT}, {"CE": SHORT})
    assert "PE" in v.detail
    v2 = classify_shape({"CE": SHORT}, {"CE": -325})
    assert "390" in v2.detail and "325" in v2.detail


def test_module_selfcheck():
    from app.strategy.position_shape import demo
    demo()
