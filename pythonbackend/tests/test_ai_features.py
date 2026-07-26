"""PR-4 (M1) tests — chain / price / regime feature layers.

Proves (design §4.1, review focus "numerical correctness; Pine-parity
respect"):
  - chain normalizers correctly parse the real Fyers/NSE response shapes
    (fixtures under tests/fixtures/ai/), and merge_chain_sources takes ltp/
    volume/iv from Fyers but OI only from NSE (the documented data-source
    finding in chain_features.py's module docstring);
  - compute_max_pain and compute_pcr reproduce HAND-COMPUTED values on a
    small fixture (arithmetic shown in the test docstring);
  - compute_strike_oi's ΔOI-vs-prior-pack is None on cold start (no prior
    pack) and correct once a prior snapshot is supplied;
  - compute_atm_iv / compute_strike_delta correctly WIRE the ATM row into the
    existing calc_implied_volatility / calc_delta (this suite does not
    re-derive Black-Scholes — those functions are read-only reuse, already
    the system of record; it proves this module calls them with the right
    strike/spot/price/days-to-expiry, not that the BS math itself is right);
  - gap history reproduces hand-computed gap/fill values on a tiny 5-day
    fixture;
  - ATR context reproduces a hand-computed Wilder ATR on a constant-TR
    fixture;
  - volume profile (POC/VAH/VAL) reproduces a hand-computed value area on a
    small fixture;
  - regime_features wiring produces the SAME classification the existing
    regime_engine classifiers would for an equivalent IndicatorSnapshot
    (a wiring-equivalence test — not re-deriving Pine parity truth, which is
    regime_engine's own, already-owned correctness);
  - no network calls anywhere in this suite (fixtures only).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.ai_intel.features import chain_features as cf
from app.ai_intel.features import price_features as pf
from app.ai_intel.features import regime_features as rf
from app.models.indicator_model import calc_delta, calc_implied_volatility

FIXTURES = Path(__file__).parent / "fixtures" / "ai"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ── normalizers ───────────────────────────────────────────────────────────────

def test_normalize_fyers_chain_shape_and_values():
    raw = _load("chain_fyers_raw.json")
    rows = cf.normalize_fyers_chain(raw)
    assert [r["strike"] for r in rows] == [24450.0, 24500.0, 24550.0]

    atm = next(r for r in rows if r["strike"] == 24500.0)
    assert atm["ce"]["ltp"] == 112.6
    assert atm["ce"]["volume"] == 25000
    assert atm["ce"]["iv"] == 12.9
    # Fyers never carries OI — the documented data-source gap.
    assert atm["ce"]["oi"] is None
    assert atm["ce"]["oi_chg"] is None
    assert atm["pe"]["ltp"] == 88.9


def test_normalize_fyers_chain_handles_none_and_missing_data():
    assert cf.normalize_fyers_chain(None) == []
    assert cf.normalize_fyers_chain({}) == []


def test_normalize_nse_chain_shape_and_values():
    raw = _load("chain_nse_raw.json")
    rows = cf.normalize_nse_chain(raw)
    assert [r["strike"] for r in rows] == [24450.0, 24500.0, 24550.0, 24600.0]

    atm = next(r for r in rows if r["strike"] == 24500.0)
    assert atm["ce"]["oi"] == 480000
    assert atm["ce"]["oi_chg"] == 32000
    assert atm["pe"]["oi"] == 460000
    assert atm["pe"]["oi_chg"] == 5000


def test_merge_chain_sources_prefers_fyers_ltp_nse_oi():
    fyers_rows = cf.normalize_fyers_chain(_load("chain_fyers_raw.json"))
    nse_rows = cf.normalize_nse_chain(_load("chain_nse_raw.json"))
    merged = cf.merge_chain_sources(fyers_rows, nse_rows)

    assert [r["strike"] for r in merged] == [24450.0, 24500.0, 24550.0, 24600.0]
    atm = next(r for r in merged if r["strike"] == 24500.0)
    assert atm["ce"]["ltp"] == 112.6      # Fyers value (live, low-latency)
    assert atm["ce"]["oi"] == 480000      # NSE value (only OI source)
    assert atm["source"] == "MERGED"

    # 24600 exists only in NSE — kept, Fyers-only fields stay None.
    nse_only = next(r for r in merged if r["strike"] == 24600.0)
    assert nse_only["ce"]["oi"] == 700000
    assert nse_only["source"] == "NSE"


# ── Max Pain + PCR: hand-computed fixture ────────────────────────────────────
#
# Strikes 100/150/200/250 (step 50). CE_OI=[5,10,15,300], PE_OI=[5,10,15,10].
# pain(K) = sum_S CE_OI(S)*max(K-S,0) + PE_OI(S)*max(S-K,0):
#   pain(100) = PE(150)*50 + PE(200)*100 + PE(250)*150
#             = 10*50 + 15*100 + 10*150 = 500+1500+1500 = 3500
#   pain(150) = CE(100)*50 + PE(200)*50 + PE(250)*100
#             = 5*50 + 15*50 + 10*100 = 250+750+1000 = 2000
#   pain(200) = CE(100)*100 + CE(150)*50 + PE(250)*50
#             = 5*100 + 10*50 + 10*50 = 500+500+500 = 1500   <- minimum
#   pain(250) = CE(100)*150 + CE(150)*100 + CE(200)*50
#             = 5*150 + 10*100 + 15*50 = 750+1000+750 = 2500
# Max Pain = 200 — deliberately NOT the ATM strike (150), so this fixture
# actually exercises the argmin (a symmetric OI table would trivially land
# on ATM regardless of a formula bug).

def _leg(oi: float, oi_chg: float | None = None, volume: float | None = None,
         iv: float | None = None, ltp: float | None = None) -> dict:
    return {"oi": oi, "oi_chg": oi_chg, "volume": volume, "iv": iv, "ltp": ltp}


MAXPAIN_CHAIN = [
    {"strike": 100.0, "ce": _leg(5), "pe": _leg(5), "source": "NSE"},
    {"strike": 150.0, "ce": _leg(10), "pe": _leg(10), "source": "NSE"},
    {"strike": 200.0, "ce": _leg(15), "pe": _leg(15), "source": "NSE"},
    {"strike": 250.0, "ce": _leg(300), "pe": _leg(10), "source": "NSE"},
]


def test_max_pain_matches_hand_computed_value():
    assert cf.compute_max_pain(MAXPAIN_CHAIN) == 200.0


def test_max_pain_none_when_no_oi_anywhere():
    chain = [{"strike": 100.0, "ce": _leg(None), "pe": _leg(None), "source": "NSE"}]
    assert cf.compute_max_pain(chain) is None


def test_max_pain_empty_chain():
    assert cf.compute_max_pain([]) is None


def test_pcr_matches_hand_computed_value():
    # sum(PE_OI)=5+10+15+10=40; sum(CE_OI)=5+10+15+300=330
    result = cf.compute_pcr(MAXPAIN_CHAIN)
    assert result.pcr_oi == pytest.approx(40 / 330)
    assert result.strikes_with_oi == 4


def test_pcr_by_volume():
    chain = [
        {"strike": 100.0, "ce": _leg(None, volume=1000), "pe": _leg(None, volume=2000), "source": "NSE"},
        {"strike": 150.0, "ce": _leg(None, volume=500), "pe": _leg(None, volume=1000), "source": "NSE"},
    ]
    result = cf.compute_pcr(chain)
    # pcr_volume = (2000+1000) / (1000+500) = 3000/1500 = 2.0
    assert result.pcr_volume == pytest.approx(2.0)
    assert result.pcr_oi is None  # no OI anywhere in this fixture


def test_pcr_no_data_returns_none():
    result = cf.compute_pcr([])
    assert result.pcr_oi is None and result.pcr_volume is None
    assert result.strikes_with_oi == 0


# ── per-strike OI + ΔOI vs prior pack ────────────────────────────────────────

def test_strike_oi_cold_start_has_no_pack_delta():
    out = cf.compute_strike_oi(MAXPAIN_CHAIN, previous_day_oi_by_strike=None)
    assert len(out) == 4
    row = next(r for r in out if r.strike == 200.0)
    assert row.ce_oi == 15
    assert row.ce_oi_chg_vs_prev_pack is None
    assert row.pe_oi_chg_vs_prev_pack is None


def test_strike_oi_delta_vs_prev_pack():
    prev = {200.0: {"ceOi": 12, "peOi": 20}}
    out = cf.compute_strike_oi(MAXPAIN_CHAIN, previous_day_oi_by_strike=prev)
    row = next(r for r in out if r.strike == 200.0)
    assert row.ce_oi_chg_vs_prev_pack == 15 - 12
    assert row.pe_oi_chg_vs_prev_pack == 15 - 20

    other = next(r for r in out if r.strike == 100.0)  # no prior row for 100
    assert other.ce_oi_chg_vs_prev_pack is None


# ── ATM IV / delta: wiring-equivalence against the real reused functions ────

def test_compute_atm_iv_wires_correct_strike_and_matches_direct_call():
    chain = [
        {"strike": 24450.0, "ce": _leg(None, ltp=145.2), "pe": _leg(None, ltp=68.4), "source": "FYERS"},
        {"strike": 24500.0, "ce": _leg(None, ltp=112.6), "pe": _leg(None, ltp=88.9), "source": "FYERS"},
    ]
    result = cf.compute_atm_iv(chain, spot_price=24523.0, atm_strike=24500.0, days_to_expiry=5)

    expected_ce_iv = calc_implied_volatility(24523.0, 24500.0, 112.6, 5, "CE")
    expected_pe_iv = calc_implied_volatility(24523.0, 24500.0, 88.9, 5, "PE")
    assert result.ce_iv == pytest.approx(expected_ce_iv)
    assert result.pe_iv == pytest.approx(expected_pe_iv)
    assert result.atm_iv == pytest.approx((expected_ce_iv + expected_pe_iv) / 2)


def test_compute_atm_iv_missing_strike_returns_all_none():
    result = cf.compute_atm_iv([], spot_price=24500.0, atm_strike=24500.0, days_to_expiry=5)
    assert result.ce_iv is None and result.pe_iv is None and result.atm_iv is None


def test_compute_strike_delta_matches_direct_call_and_parity():
    ce = cf.compute_strike_delta(24523.0, 24500.0, 13.0, 5, "CE")
    expected_ce = calc_delta(24523.0, 24500.0, 13.0, 5)
    assert ce == pytest.approx(expected_ce)

    pe = cf.compute_strike_delta(24523.0, 24500.0, 13.0, 5, "PE")
    assert pe == pytest.approx(expected_ce - 1)  # put-call parity


# ── price_features: gap history (hand-computed, 5 days) ────────────────────
#
# Days (oldest->newest): each dict is {date, open, high, low, close}.
#   D1: O=100 H=105 L=98  C=104
#   D2: O=106 H=108 L=105 C=107    gap = 106-104=+2  -> UP,  filled? low(105)<=104? no -> NOT filled
#   D3: O=104 H=109 L=103 C=108    gap = 104-107=-3  -> UP,  filled? high(109)>=107? yes -> filled
#   D4: O=112 H=115 L=111 C=113    gap = 112-108=+4  -> UP,  filled? low(111)<=108? no -> NOT filled
#   D5: O=110 H=114 L=105 C=118    gap = 110-113=-3  -> UP,  filled? high(114)>=113? yes -> filled
DAILY_OHLC = [
    {"date": "D1", "open": 100, "high": 105, "low": 98, "close": 104},
    {"date": "D2", "open": 106, "high": 108, "low": 105, "close": 107},
    {"date": "D3", "open": 104, "high": 109, "low": 103, "close": 108},
    {"date": "D4", "open": 112, "high": 115, "low": 111, "close": 113},
    {"date": "D5", "open": 110, "high": 114, "low": 105, "close": 118},
]


def test_gap_history_matches_hand_computed_values():
    records = pf.compute_gap_history(DAILY_OHLC, lookback=20)
    assert len(records) == 4  # D1 excluded (no prior close)

    d2, d3, d4, d5 = records
    assert d2.gap_pts == 2 and d2.day_direction == "UP" and d2.gap_filled is False
    assert d3.gap_pts == -3 and d3.day_direction == "UP" and d3.gap_filled is True
    assert d4.gap_pts == 4 and d4.day_direction == "UP" and d4.gap_filled is False
    assert d5.gap_pts == -3 and d5.day_direction == "UP" and d5.gap_filled is True
    assert d2.gap_pct == pytest.approx(2 / 104 * 100)


def test_gap_history_respects_lookback():
    records = pf.compute_gap_history(DAILY_OHLC, lookback=2)
    assert len(records) == 2
    assert [r.date for r in records] == ["D4", "D5"]


def test_gap_history_empty_on_single_day():
    assert pf.compute_gap_history([DAILY_OHLC[0]]) == []


# ── ATR context: constant-TR fixture (hand-computed = 10.0) ─────────────────

def _make_constant_tr_days(n: int, tr: float = 10.0) -> list[dict]:
    """Each day's high-low = tr, open = prior close (so TR == high-low exactly,
    no gap contribution) -> Wilder ATR converges to exactly `tr`."""
    days = []
    close = 100.0
    for i in range(n):
        o = close
        h = o + tr
        l = o
        c = o + tr / 2
        days.append({"date": f"D{i}", "open": o, "high": h, "low": l, "close": c})
        close = c
    return days


def test_atr_context_constant_true_range():
    days = _make_constant_tr_days(20, tr=10.0)
    result = pf.compute_atr_context(days, period=14)
    assert result is not None
    assert result.atr == pytest.approx(10.0, abs=1e-9)
    assert result.period == 14


def test_atr_context_none_when_insufficient_days():
    days = _make_constant_tr_days(10, tr=10.0)
    assert pf.compute_atr_context(days, period=14) is None


def test_gap_in_atr_multiples():
    assert pf.gap_in_atr_multiples(25.0, 10.0) == pytest.approx(2.5)
    assert pf.gap_in_atr_multiples(25.0, None) is None
    assert pf.gap_in_atr_multiples(25.0, 0.0) is None


# ── prev-day price context (OHLC + VWAP at close) ───────────────────────────

def test_prev_day_price_context_ohlc_and_vwap():
    candles = [
        {"open": 100, "high": 102, "low": 99, "close": 101, "volume": 1000},
        {"open": 101, "high": 103, "low": 100, "close": 102, "volume": 2000},
        {"open": 102, "high": 104, "low": 101, "close": 103, "volume": 1500},
    ]
    ctx = pf.compute_prev_day_price_context(candles)
    assert ctx.open == 100 and ctx.high == 104 and ctx.low == 99 and ctx.close == 103
    # Hand-computed cumulative VWAP at close (typical price = (high+low+close)/3):
    #   tp1=(102+99+101)/3=100.667 pv1=100.667*1000=100666.7
    #   tp2=(103+100+102)/3=101.667 pv2=101.667*2000=203333.3
    #   tp3=(104+101+103)/3=102.667 pv3=102.667*1500=154000.0
    #   vwap_close = (100666.7+203333.3+154000.0)/(1000+2000+1500) = 458000/4500
    total_pv = (102 + 99 + 101) / 3 * 1000 + (103 + 100 + 102) / 3 * 2000 + (104 + 101 + 103) / 3 * 1500
    total_v = 1000 + 2000 + 1500
    assert ctx.vwap_at_close == pytest.approx(total_pv / total_v)


def test_prev_day_price_context_empty():
    assert pf.compute_prev_day_price_context([]) is None


# ── volume profile: hand-computed value area ────────────────────────────────
#
# Bars with typical price bucketed at price_step=1 (already integral):
#   price 100: volume 100
#   price 101: volume 500   <- POC (highest volume)
#   price 102: volume 300
#   price 103: volume 50
# total = 950; target @70% = 665.
# Expand from POC(101, vol500): neighbors are 100(vol100) and 102(vol300).
#   102 >= 100 -> include 102 first: running=500+300=800 >= 665 -> stop.
# Value area = [101,102] since only one expansion step was needed.
# VAH=102, VAL=101, valueAreaVolumePct = 800/950*100 = 84.21...

def _bar(typical: float, volume: float) -> dict:
    return {"high": typical, "low": typical, "close": typical, "volume": volume}


VOLUME_PROFILE_BARS = [
    _bar(100, 100), _bar(101, 500), _bar(102, 300), _bar(103, 50),
]


def test_volume_profile_matches_hand_computed_value_area():
    vp = pf.compute_volume_profile(VOLUME_PROFILE_BARS, price_step=1)
    assert vp.poc == 101
    assert vp.val == 101
    assert vp.vah == 102
    assert vp.total_volume == 950
    assert vp.value_area_volume_pct == pytest.approx(800 / 950 * 100, abs=0.01)


def test_volume_profile_none_on_empty_or_bad_step():
    assert pf.compute_volume_profile([], price_step=1) is None
    assert pf.compute_volume_profile(VOLUME_PROFILE_BARS, price_step=0) is None


# ── regime_features: wiring-equivalence, not Pine-parity re-derivation ──────

def _synthetic_straddle_series(n: int = 40) -> list[dict]:
    """A monotonically rising synthetic straddle series — enough bars to seed
    RSI/ADX/CHOP (INDICATOR_LENGTH=14) via the REAL compute_all_indicators.
    This test does not assert exact RSI/ADX values (that correctness belongs
    to app.strategy.indicators' own test suite) — only that this module's
    wiring into regime_engine matches calling regime_engine directly."""
    candles = []
    price = 100.0
    for i in range(n):
        o = price
        c = price + 1.0
        h = c + 0.5
        l = o - 0.5
        candles.append({"open": o, "high": h, "low": l, "close": c, "volume": 1000 + i})
        price = c
    return candles


def test_regime_features_matches_direct_classifier_calls():
    candles = _synthetic_straddle_series()
    combined_ltp, combined_open, ce_gain, pe_gain = 150.0, 145.0, 3.0, 1.0

    result = rf.compute_regime_features(candles, combined_ltp, combined_open, ce_gain, pe_gain)
    assert result is not None

    # Recompute the snapshot independently via the SAME underlying pure
    # functions and assert this module's classification threads it correctly.
    from app.strategy.indicators import compute_all_indicators, get_latest_snapshot
    from app.strategy.regime_engine import (
        classify_ind_reg, classify_indicator_regime, classify_price_regime,
        classify_trade_type,
    )

    series = compute_all_indicators(candles)
    snapshot = get_latest_snapshot(series)
    assert result.indicator_snapshot.rsi == snapshot.rsi
    assert result.price_regime == classify_price_regime(combined_ltp, combined_open, ce_gain, pe_gain)
    assert result.indicator_regime == classify_indicator_regime(snapshot)
    assert result.trade_type == classify_trade_type(
        classify_indicator_regime(snapshot), snapshot.chop, combined_ltp,
        combined_open, ce_gain, pe_gain, rf.DEFAULT_CHOP_THRESHOLD,
    )
    assert result.ind_reg_label == classify_ind_reg(snapshot)


def test_regime_features_none_on_insufficient_bars():
    short_series = _synthetic_straddle_series(n=5)  # < INDICATOR_LENGTH
    assert rf.compute_regime_features(short_series, 100, 100, 0, 0) is None


def test_regime_features_none_on_empty():
    assert rf.compute_regime_features([], 100, 100, 0, 0) is None


def test_regime_features_to_dict_shape():
    candles = _synthetic_straddle_series()
    result = rf.compute_regime_features(candles, 150.0, 145.0, 3.0, 1.0)
    d = result.to_dict()
    assert set(d.keys()) == {"indicators", "priceRegime", "indicatorRegime", "tradeType", "indRegLabel"}
