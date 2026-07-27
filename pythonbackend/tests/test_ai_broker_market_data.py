"""Broker-first market data: OI from Fyers, daily features from the INDEX.

Two corrections are pinned here.

1. OI VIA THE BROKER. The Fyers wrapper discarded `oi`/`oich`/`prev_oi`, so
   PCR and Max Pain depended on scraping NSE — which blocks datacenter IPs, so
   production silently lost 2 of the 3 direction components while looking
   healthy. The raw Fyers v3 response does carry them (verified live
   2026-07-27); the wrapper now preserves them and NSE is a fallback only.

2. DAILY FEATURES FROM THE UNDERLYING, NOT THE OPTION. prevDay / gaps / ATR /
   volume profile / daily regime were derived from the ATM straddle's own
   premium history. That is the wrong instrument: theta decay contaminates the
   range, a weekly contract cannot supply 15 daily bars (production had
   exactly ONE, so ATR and regime were permanently None), an option "gap" is a
   decay artifact, and — decisively — Stage E grades the prediction against
   NSE:NIFTY50-INDEX, so the features must describe the index.
"""
from __future__ import annotations

import pytest

from app.ai_intel import context_builder as cb
from app.ai_intel.features import chain_features as cf


# ── 1. Broker chain now carries OI ─────────────────────────────────────────

def _fyers_response_with_oi():
    """Shape emitted by fetch_fyers_option_chain AFTER the wrapper fix — key
    names deliberately match NSE's so both sources share one normalizer."""
    return {"data": [
        {"strikePrice": 23800.0,
         "CE": {"lastPrice": 177.0, "totalTradedVolume": 80994160,
                "openInterest": 4040920, "changeinOpenInterest": -3201580,
                "impliedVolatility": None},
         "PE": {"lastPrice": 17.15, "totalTradedVolume": 218192650,
                "openInterest": 13567580, "changeinOpenInterest": 5471180,
                "impliedVolatility": None}},
        {"strikePrice": 23900.0,
         "CE": {"lastPrice": 100.0, "totalTradedVolume": 100,
                "openInterest": 1000000, "changeinOpenInterest": 0,
                "impliedVolatility": None},
         "PE": {"lastPrice": 40.0, "totalTradedVolume": 200,
                "openInterest": 2000000, "changeinOpenInterest": 0,
                "impliedVolatility": None}},
    ]}


def test_fyers_normalizer_now_carries_open_interest():
    rows = cf.normalize_fyers_chain(_fyers_response_with_oi())
    assert rows[0]["ce"]["oi"] == 4040920
    assert rows[0]["pe"]["oi"] == 13567580
    assert rows[0]["ce"]["oi_chg"] == -3201580


def test_pcr_is_computable_from_broker_data_alone():
    """The whole point: no NSE, still a real PCR."""
    rows = cf.normalize_fyers_chain(_fyers_response_with_oi())
    pcr = cf.compute_pcr(rows)
    assert pcr.pcr_oi is not None
    assert pcr.pcr_oi == pytest.approx((13567580 + 2000000) / (4040920 + 1000000))
    assert pcr.strikes_with_oi == 2


def test_max_pain_is_computable_from_broker_data_alone():
    rows = cf.normalize_fyers_chain(_fyers_response_with_oi())
    assert cf.compute_max_pain(rows) is not None


def test_missing_oi_still_degrades_to_none_never_zero():
    """A fabricated 0 would silently skew PCR/Max Pain."""
    resp = {"data": [{"strikePrice": 100.0, "CE": {"lastPrice": 1.0}, "PE": {"lastPrice": 1.0}}]}
    rows = cf.normalize_fyers_chain(resp)
    assert rows[0]["ce"]["oi"] is None
    assert cf.compute_pcr(rows).pcr_oi is None


# ── merge is now BROKER-PRIMARY ────────────────────────────────────────────

def test_empty_nse_no_longer_destroys_the_broker_chain():
    """Regression for the production failure mode: NSE returns nothing (IP
    blocked), and the merge must be a no-op rather than dropping OI rows."""
    fyers = cf.normalize_fyers_chain(_fyers_response_with_oi())
    merged = cf.merge_chain_sources(fyers, [])
    assert len(merged) == 2
    assert merged[0]["ce"]["oi"] == 4040920
    assert cf.compute_pcr(merged).pcr_oi is not None


def test_nse_fills_only_gaps_and_never_overwrites_the_broker():
    fyers = cf.normalize_fyers_chain(_fyers_response_with_oi())
    nse = cf.normalize_nse_chain({"data": [{
        "strikePrice": 23800.0,
        "CE": {"openInterest": 999, "lastPrice": 999.0, "impliedVolatility": 13.5},
        "PE": {"openInterest": 999, "lastPrice": 999.0, "impliedVolatility": 12.5},
    }]})
    merged = cf.merge_chain_sources(fyers, nse)
    row = next(r for r in merged if r["strike"] == 23800.0)
    assert row["ce"]["oi"] == 4040920      # broker value preserved
    assert row["ce"]["ltp"] == 177.0       # broker value preserved
    assert row["ce"]["iv"] == 13.5         # NSE filled the gap Fyers has no field for
    assert row["source"] == "MERGED"


def test_strike_only_in_nse_is_still_included():
    fyers = cf.normalize_fyers_chain(_fyers_response_with_oi())
    nse = cf.normalize_nse_chain({"data": [{
        "strikePrice": 24500.0,
        "CE": {"openInterest": 5, "lastPrice": 1.0},
        "PE": {"openInterest": 6, "lastPrice": 2.0},
    }]})
    merged = cf.merge_chain_sources(fyers, nse)
    assert any(r["strike"] == 24500.0 and r["source"] == "NSE" for r in merged)


# ── 2. Daily series comes from the INDEX ───────────────────────────────────

def test_index_symbol_mapping_is_explicit_and_nifty_only():
    assert cb.index_history_symbol("NIFTY") == "NSE:NIFTY50-INDEX"
    assert cb.index_history_symbol("nifty") == "NSE:NIFTY50-INDEX"
    # Unverified symbols are deliberately absent — a wrong guess would produce
    # a plausible-but-wrong daily series rather than an honest degrade.
    assert cb.index_history_symbol("BANKNIFTY") is None
    assert cb.index_history_symbol("") is None


def test_daily_bar_normalizer_strips_the_time_component():
    """Fyers returns an ISO timestamp; the feature layer compares `date`
    against YYYY-MM-DD trading_date strings, so the time must be dropped or
    every comparison silently fails."""
    out = cb._normalize_daily_bars([
        {"date": "2026-07-27T05:30:00+05:30", "open": 1.0, "high": 2.0,
         "low": 0.5, "close": 1.5, "volume": 100},
    ])
    assert out[0]["date"] == "2026-07-27"
    assert out[0]["high"] == 2.0


def test_daily_bar_normalizer_skips_undated_rows():
    assert cb._normalize_daily_bars([{"open": 1.0}]) == []


def test_index_daily_series_satisfies_atr_and_regime_minimums():
    """The concrete failure being fixed: an option-derived series yielded ONE
    daily bar, so ATR(14) (needs 15) and the daily regime (needs 14) could
    never be computed. A 90-day index pull comfortably clears both."""
    from app.ai_intel.features.price_features import compute_atr_context
    bars = cb._normalize_daily_bars([
        {"date": f"2026-05-{d:02d}T05:30:00+05:30", "open": 100.0 + d, "high": 105.0 + d,
         "low": 95.0 + d, "close": 100.0 + d, "volume": 1000}
        for d in range(1, 31)
    ])
    assert len(bars) == 30
    assert compute_atr_context(bars) is not None   # would be None with 1 bar


def test_lookback_window_is_wide_enough_for_atr_plus_gap_history():
    # ATR needs 15 sessions, gap history keeps 20 -> ~20 sessions minimum.
    # 90 calendar days is ~62 sessions, leaving slack for holidays.
    assert cb.DAILY_HISTORY_LOOKBACK_DAYS >= 40
    assert cb.DAILY_RESOLUTION == "D"


def test_full_chain_strikecount_is_wide_enough_for_max_pain():
    """Max Pain is a full-chain argmin; the wrapper default of 5 would
    mis-locate the minimum. 50/side was verified live to give 101 strikes."""
    assert cb.FULL_CHAIN_STRIKECOUNT >= 25
