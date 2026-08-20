"""Opening Move Strike — the 09:13 information boundary.

The prediction may consume only (a) today's pre-market NIFTY state and (b) the
PREVIOUS session's option data. Post-open information is validation-only. These
tests make that boundary mechanical rather than conventional.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import app.services.opening_move_model as omm
import app.services.opening_move_service as svc

_IST = ZoneInfo("Asia/Kolkata")
_FREEZE = datetime(2026, 8, 20, 9, 13, 0, tzinfo=_IST)


def _info() -> omm.InformationSet:
    return omm.InformationSet(freeze_at=_FREEZE)


# ── the ledger ───────────────────────────────────────────────────────────────
def test_pre_freeze_input_is_accepted_and_stamped():
    info = _info()
    v = info.record("preOpenNifty", 24012.5, source="NSE_PREOPEN",
                    category=omm.CAT_PREMARKET_TODAY,
                    as_of=datetime(2026, 8, 20, 9, 9, tzinfo=_IST))
    assert v == 24012.5
    rec = info.records[0]
    assert rec.accepted and rec.as_of is not None
    assert info.violations == []


def test_post_freeze_input_is_refused():
    """A value observed after 09:13 must not reach the prediction — this is the
    whole point of the boundary."""
    info = _info()
    v = info.record("liveOptionLtp", 152.0, source="FYERS_QUOTE",
                    category=omm.CAT_PREMARKET_TODAY,
                    as_of=datetime(2026, 8, 20, 9, 16, tzinfo=_IST))
    assert v is None                       # caller sees it as unavailable
    assert info.violations == ["liveOptionLtp"]
    assert info.records[0].accepted is False
    assert "POST_FREEZE_REJECTED" in info.records[0].note


def test_unstamped_input_is_accepted_but_flagged_not_silently_trusted():
    info = _info()
    assert info.record("oi", 123400, source="CHAIN", category=omm.CAT_PREV_SESSION) == 123400
    assert info.unstamped == ["oi"]
    assert info.records[0].to_dict()["stamped"] is False


def test_payload_carries_every_input_with_source_and_as_of():
    info = _info()
    info.record("prevClose", 23950.0, source="FYERS_QUOTE.prev_close_price",
                category=omm.CAT_PREV_SESSION,
                as_of=datetime(2026, 8, 19, 15, 30, tzinfo=_IST))
    info.record("aiDirection", "UP", source="AI_PHASE1",
                category=omm.CAT_PREMARKET_TODAY,
                as_of=datetime(2026, 8, 20, 9, 10, tzinfo=_IST))
    p = info.to_payload()
    assert p["freezeAt"] == _FREEZE.isoformat()
    assert {i["name"] for i in p["inputs"]} == {"prevClose", "aiDirection"}
    for i in p["inputs"]:
        assert i["source"] and i["asOf"] and i["category"]
    assert p["sourcesUsed"] == ["FYERS_QUOTE.prev_close_price", "AI_PHASE1"]


# ── the freeze instant ───────────────────────────────────────────────────────
def test_freeze_is_the_run_time_when_running_before_0913():
    now = datetime(2026, 8, 20, 9, 11, 30, tzinfo=_IST)
    assert svc._freeze_instant("2026-08-20", now) == now


def test_late_manual_run_still_freezes_at_0913():
    """A manual re-run at 09:40 must not gain information the scheduled run
    could never have had."""
    now = datetime(2026, 8, 20, 9, 40, tzinfo=_IST)
    assert svc._freeze_instant("2026-08-20", now) == _FREEZE


# ── chain freshness verification ─────────────────────────────────────────────
P = dict(omm.DEFAULT_PARAMS)


def _baseline(pairs):
    return {"legs": {f"S{i}": {"chain": {"ltp": c}, "candle": {"close": k}}
                     for i, (c, k) in enumerate(pairs, start=1)}}


def test_chain_matching_prev_close_is_proven_stale():
    v = svc.verify_chain_freshness(_baseline([(145.0, 145.0), (98.0, 98.0)]), P)
    assert v["verdict"] == "STALE_CONFIRMED"
    assert v["compared"] == 2 and v["matched"] == 2


def test_chain_differing_is_not_promoted_to_proven_live():
    v = svc.verify_chain_freshness(_baseline([(151.0, 145.0), (94.0, 98.0)]), P)
    assert v["verdict"] == "DIFFERS_FROM_PREV_CLOSE"
    assert "NOT proven" in v["reason"]


def test_chain_freshness_unknown_without_comparable_data():
    assert svc.verify_chain_freshness({"legs": {}}, P)["verdict"] == "UNKNOWN"


def test_live_chain_path_is_off_by_default():
    """Fyers documents that Greeks/IV may not refresh while closed, so the
    optional live path must stay disabled until evidence justifies it."""
    assert omm.DEFAULT_PARAMS["useLiveChainGreeks"] is False


# ── descriptive option geometry ──────────────────────────────────────────────
@pytest.mark.parametrize("side,strike,spot,intrinsic", [
    ("CE", 24000, 24100, 100.0),
    ("CE", 24200, 24100, 0.0),
    ("PE", 24200, 24100, 100.0),
    ("PE", 24000, 24100, 0.0),
])
def test_intrinsic_and_extrinsic(side, strike, spot, intrinsic):
    assert omm.intrinsic_value(side, strike, spot) == intrinsic
    assert omm.extrinsic_value(side, strike, spot, intrinsic + 25.0) == 25.0
    assert omm.extrinsic_value(side, strike, spot, None) is None


def test_moneyness_uses_the_ladder_atm_never_spot_rounding():
    # ATM is authoritative from the ladder (Architecture Law #6).
    assert omm.classify_moneyness("CE", 24050, 24012, atm_strike=24050) == "ATM"
    assert omm.classify_moneyness("CE", 24000, 24012, atm_strike=24050) == "ITM"
    assert omm.classify_moneyness("CE", 24200, 24012, atm_strike=24050) == "OTM"
    assert omm.classify_moneyness("PE", 24200, 24012, atm_strike=24050) == "ITM"
    assert omm.classify_moneyness("PE", 24000, 24012, atm_strike=24050) == "OTM"


# ── European implied volatility ──────────────────────────────────────────────
def test_deep_itm_european_put_is_solvable_not_rejected():
    """REGRESSION: prod 2026-08-20 S5 = 24400 PE at 154.00, spot 24231.85.

    The shared calc_implied_volatility guards on the AMERICAN intrinsic
    (K - S = 168.15) and returns 0, silently deleting the highest-delta leg in
    the ladder — exactly the candidate MAX MOVEMENT ranks first. NIFTY options
    are European: the real floor is K.e^(-rT) - S = 141.26, leaving 12.74 pts
    of genuine time value and a valid IV near 4.76%.
    """
    iv = omm.implied_vol(24231.85, 24400.0, 154.0, 5.75, "PE")
    assert iv is not None, "a valid European put price must solve"
    assert 4.0 < iv < 6.0, f"expected IV near 4.76%, got {iv}"

    # The shared helper is the thing we are deliberately not using.
    from app.models.indicator_model import calc_implied_volatility
    assert calc_implied_volatility(24231.85, 24400.0, 154.0, 5.75, "PE") == 0


def test_european_floor_is_the_discounted_strike_for_puts():
    t = 5.75 / 365
    floor = omm.european_price_floor("PE", 24231.85, 24400.0, t)
    assert 141.0 < floor < 141.5                      # not the 168.15 American value
    assert floor < max(24400.0 - 24231.85, 0)


def test_price_at_or_below_the_floor_returns_none():
    assert omm.implied_vol(24231.85, 24400.0, 141.0, 5.75, "PE") is None
    assert omm.implied_vol(24231.85, 24400.0, 0.0, 5.75, "PE") is None
    assert omm.implied_vol(None, 24400.0, 154.0, 5.75, "PE") is None
    assert omm.implied_vol(24231.85, 24400.0, 154.0, 0, "PE") is None


def test_round_trip_call_and_put():
    """Invert a BS price and get its own vol back, both sides."""
    from app.ai_intel.forecast.greeks import bs_call_price, bs_put_price
    t = 5.75 / 365
    for side, pricer in (("CE", bs_call_price), ("PE", bs_put_price)):
        for sigma in (0.05, 0.12, 0.30):
            px = pricer(24225.0, 24300.0, t, sigma, 0.07)
            iv = omm.implied_vol(24225.0, 24300.0, px, 5.75, side)
            assert iv == pytest.approx(sigma * 100, abs=0.05), (side, sigma, iv)
