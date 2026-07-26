"""PR-5 (M1) tests — Context Pack builder + IV history (design §4.1, §6.2).

Proves (execution plan PR-5 AC):
  - pack builds from fixtures well under the 60 s budget, with all I/O mocked
    (no network — the async orchestration is exercised with monkeypatched
    fetch functions only);
  - deterministic checksum: same inputs -> same checksum, any field change
    changes it;
  - idempotent same-day rebuild bumps revision only (two saved rows at
    different revisions for the same trading_date/index; `latest` picks the
    higher one) — revision bumping is the caller's decision (PR-6 scheduler),
    not computed internally by the pure builder;
  - missing chain at build time -> status=MISSING, never a crash;
  - a partially-missing input (no prev-day intraday, insufficient ATR
    history) -> status=PARTIAL, never a crash;
  - self-performance / TradeKit-performance are empty-safe (Stage E hasn't
    run yet in a fresh deploy — this is the normal, not degraded, case);
  - IV Rank: cold start (< 60 sessions) substitutes VIX_PROXY; enough
    history uses HISTORY with a hand-computed percentile;
  - aggregate_daily_bars reproduces a hand-computed rollup.
"""
from __future__ import annotations

import json
import time

import pytest
import pytest_asyncio

from app.ai_intel import context_builder as cb


# ── aggregate_daily_bars: hand-computed rollup ──────────────────────────────

def test_aggregate_daily_bars_hand_computed():
    candles = [
        {"date": "2026-07-24T09:15:00", "open": 100, "high": 105, "low": 98, "close": 102, "volume": 10},
        {"date": "2026-07-24T09:18:00", "open": 102, "high": 108, "low": 101, "close": 106, "volume": 20},
        {"date": "2026-07-25T09:15:00", "open": 110, "high": 112, "low": 109, "close": 111, "volume": 15},
    ]
    bars = cb.aggregate_daily_bars(candles)
    assert len(bars) == 2
    d1, d2 = bars
    assert d1["date"] == "2026-07-24"
    assert d1["open"] == 100 and d1["close"] == 106
    assert d1["high"] == 108 and d1["low"] == 98
    assert d1["volume"] == 30
    assert d2["date"] == "2026-07-25"
    assert d2["open"] == 110 and d2["close"] == 111


def test_aggregate_daily_bars_empty():
    assert cb.aggregate_daily_bars([]) == []


def test_aggregate_daily_bars_skips_rows_without_date():
    assert cb.aggregate_daily_bars([{"open": 1, "high": 2, "low": 0, "close": 1}]) == []


# ── IV Rank ───────────────────────────────────────────────────────────────

def test_iv_rank_cold_start_uses_vix_proxy():
    history = [{"atm_iv": 12.0} for _ in range(10)]  # < IV_RANK_MIN_SESSIONS
    result = cb.compute_iv_rank(today_atm_iv=13.0, iv_history=history, vix_percentile_60d=42.0)
    assert result["source"] == "VIX_PROXY"
    assert result["value"] == 42.0
    assert result["sessionsUsed"] == 10


def test_iv_rank_missing_today_iv_uses_vix_proxy_even_with_history():
    history = [{"atm_iv": 12.0} for _ in range(100)]
    result = cb.compute_iv_rank(today_atm_iv=None, iv_history=history, vix_percentile_60d=55.0)
    assert result["source"] == "VIX_PROXY"


def test_iv_rank_enough_history_uses_history_hand_computed():
    # 10 stored values: 10,11,12,...,19. today=15 -> 5 values <= 15 (10..15 wait
    # let's use exactly known values.
    history = [{"atm_iv": v} for v in [10, 11, 12, 13, 14, 15, 16, 17, 18, 19]] * 6  # 60 rows
    result = cb.compute_iv_rank(today_atm_iv=15.0, iv_history=history, vix_percentile_60d=None)
    assert result["source"] == "HISTORY"
    # 6 distinct values <=15 (10,11,12,13,14,15) out of 10 distinct * 6 repeats = 60 total,
    # each value appears 6 times -> 36 values <=15 out of 60 -> 60%
    assert result["value"] == pytest.approx(36 / 60 * 100)
    assert result["sessionsUsed"] == 60


def test_iv_rank_ignores_none_values_in_history():
    history = [{"atm_iv": None}] * 5 + [{"atm_iv": 10.0}] * 60
    result = cb.compute_iv_rank(today_atm_iv=10.0, iv_history=history, vix_percentile_60d=None)
    assert result["sessionsUsed"] == 60


# ── VIX percentile (60d) ─────────────────────────────────────────────────────

def test_vix_percentile_hand_computed():
    # 5 values: 10,12,14,16,18. today=15 -> 3 values <=15 (10,12,14) -> 60%
    history = [{"vix_close": v} for v in [10, 12, 14, 16, 18]]
    assert cb.compute_vix_percentile_60d(15.0, history) == pytest.approx(3 / 5 * 100)


def test_vix_percentile_none_when_today_vix_missing():
    history = [{"vix_close": 12.0}]
    assert cb.compute_vix_percentile_60d(None, history) is None


def test_vix_percentile_none_when_no_history():
    assert cb.compute_vix_percentile_60d(15.0, []) is None


# ── self-performance (empty-safe) ────────────────────────────────────────────

def test_self_performance_empty_is_empty_safe():
    result = cb.compute_self_performance([])
    assert result == {"n": 0, "hitRate": None, "brierAvg": None, "recentMisses": []}


def test_self_performance_hand_computed():
    outcomes = [
        {"direction_hit": 1, "brier": 0.1, "trading_date": "D1"},
        {"direction_hit": 0, "brier": 0.9, "trading_date": "D2", "phase": 1, "direction": "UP", "actual_day_direction": "DOWN"},
        {"direction_hit": 1, "brier": 0.2, "trading_date": "D3"},
    ]
    result = cb.compute_self_performance(outcomes)
    assert result["n"] == 3
    assert result["hitRate"] == pytest.approx(2 / 3)
    assert result["brierAvg"] == pytest.approx((0.1 + 0.9 + 0.2) / 3)
    assert len(result["recentMisses"]) == 1
    assert result["recentMisses"][0]["tradingDate"] == "D2"


def test_self_performance_caps_recent_misses():
    outcomes = [{"direction_hit": 0, "brier": 0.5, "trading_date": f"D{i}"} for i in range(10)]
    result = cb.compute_self_performance(outcomes, max_misses=3)
    assert len(result["recentMisses"]) == 3


# ── TradeKit performance (empty-safe) ────────────────────────────────────────

def test_tradekit_performance_empty_is_empty_safe():
    result = cb.compute_tradekit_performance([])
    assert result == {"daysTraded": 0, "totalRealizedPnl": None, "totalTrades": 0,
                       "winDays": 0, "avgDailyPnl": None}


def test_tradekit_performance_hand_computed():
    rows = [
        {"realized_pnl": 1000.0, "short_trades": 2, "long_trades": 1},
        {"realized_pnl": -300.0, "short_trades": 1, "long_trades": 0},
        {"realized_pnl": 500.0, "short_trades": 0, "long_trades": 2},
    ]
    result = cb.compute_tradekit_performance(rows)
    assert result["daysTraded"] == 3
    assert result["totalRealizedPnl"] == pytest.approx(1200.0)
    assert result["totalTrades"] == 6
    assert result["winDays"] == 2
    assert result["avgDailyPnl"] == pytest.approx(400.0)


# ── build_context_pack: fixture bundle ───────────────────────────────────────

def _leg(oi=None, oi_chg=None, volume=None, iv=None, ltp=None):
    return {"oi": oi, "oi_chg": oi_chg, "volume": volume, "iv": iv, "ltp": ltp}


def _full_chain():
    return [
        {"strike": 24450.0, "ce": _leg(200000, 10000, 12000, 13.0, 145.0),
         "pe": _leg(300000, -5000, 9000, 13.3, 68.0), "source": "MERGED"},
        {"strike": 24500.0, "ce": _leg(400000, 30000, 25000, 12.9, 112.0),
         "pe": _leg(420000, 4000, 21000, 13.0, 89.0), "source": "MERGED"},
        {"strike": 24550.0, "ce": _leg(250000, -3000, 14000, 12.7, 84.0),
         "pe": _leg(180000, 20000, 11000, 13.2, 110.0), "source": "MERGED"},
    ]


def _daily_ohlc(n=20):
    days = []
    close = 24400.0
    for i in range(n):
        o = close
        c = close + 10
        h = c + 5
        l = o - 5
        days.append({"date": f"2026-06-{(i % 28) + 1:02d}", "open": o, "high": h, "low": l, "close": c, "volume": 1000})
        close = c
    days[-1]["date"] = "2026-07-27"  # today
    return days


def _intraday_candles():
    return [
        {"date": "2026-07-26T09:15:00", "open": 24380, "high": 24420, "low": 24375, "close": 24410, "volume": 1000},
        {"date": "2026-07-26T09:18:00", "open": 24410, "high": 24440, "low": 24405, "close": 24430, "volume": 1500},
        {"date": "2026-07-26T09:21:00", "open": 24430, "high": 24450, "low": 24420, "close": 24440, "volume": 1200},
    ]


def _base_inputs(**overrides) -> cb.ContextBuildInputs:
    base = dict(
        trading_date="2026-07-27", index_name="NIFTY", revision=1,
        spot_price=24523.0, atm_strike=24500.0, strike_step=50.0,
        days_to_expiry=5, is_expiry_day=False,
        chain=_full_chain(), previous_day_oi_by_strike=None,
        atm_straddle_price=201.0, today_vix=13.5,
        iv_history=[], daily_ohlc=_daily_ohlc(),
        prev_day_intraday_candles=_intraday_candles(),
        straddle_candles_for_regime=_daily_ohlc(n=40),
        combined_ltp=201.0, combined_open=195.0, ce_gain=4.0, pe_gain=1.0,
        selected_strikes=[24400.0, 24450.0, 24500.0, 24550.0, 24600.0],
        self_performance_outcomes=[], daily_pnl_rows=[],
    )
    base.update(overrides)
    return cb.ContextBuildInputs(**base)


def test_build_context_pack_full_status_and_schema():
    result = cb.build_context_pack(_base_inputs())
    assert result["status"] == "FULL"
    assert result["schema_version"] == "pack@1"
    assert result["window_rule"] == "STATIC"
    payload = result["payload_json"]
    assert set(payload.keys()) == {
        "schemaVersion", "tradingDate", "indexName", "revision", "chain",
        "price", "regime", "window", "selfPerformance", "tradeKitPerformance",
        "dataQuality",
    }
    assert payload["dataQuality"]["missingComponents"] == []
    assert payload["chain"]["maxPainStrike"] is not None
    assert payload["regime"] is not None


def test_build_context_pack_persists_atm_straddle_price():
    """PR-9 addition: the ATM CE+PE combined LTP used to build the shadow
    adaptive-EM window must be persisted, not just consumed transiently —
    Phase 1's strike ranking needs to read it back from the pack."""
    result = cb.build_context_pack(_base_inputs(atm_straddle_price=201.0))
    assert result["payload_json"]["chain"]["atmStraddlePrice"] == 201.0


def test_build_context_pack_atm_straddle_price_none_when_unavailable():
    result = cb.build_context_pack(_base_inputs(atm_straddle_price=None))
    assert result["payload_json"]["chain"]["atmStraddlePrice"] is None


def test_build_context_pack_deterministic_checksum():
    r1 = cb.build_context_pack(_base_inputs())
    r2 = cb.build_context_pack(_base_inputs())
    assert r1["checksum"] == r2["checksum"]


def test_build_context_pack_checksum_changes_with_content():
    r1 = cb.build_context_pack(_base_inputs())
    r2 = cb.build_context_pack(_base_inputs(spot_price=24999.0))
    assert r1["checksum"] != r2["checksum"]


def test_build_context_pack_completes_fast():
    t0 = time.monotonic()
    cb.build_context_pack(_base_inputs())
    assert time.monotonic() - t0 < 5.0  # generous local-CPU budget; design targets < 60s incl. I/O


def test_build_context_pack_missing_chain_is_status_missing_not_crash():
    result = cb.build_context_pack(_base_inputs(chain=[]))
    assert result["status"] == "MISSING"
    assert result["payload_json"]["dataQuality"]["missingComponents"] == ["chain"]
    assert result["payload_json"]["chain"]["maxPainStrike"] is None


def test_build_context_pack_partial_status_on_missing_prev_day_and_short_atr_history():
    result = cb.build_context_pack(_base_inputs(
        prev_day_intraday_candles=[], daily_ohlc=_daily_ohlc(n=5),
    ))
    assert result["status"] == "PARTIAL"
    missing = result["payload_json"]["dataQuality"]["missingComponents"]
    assert "prevDayPrice" in missing
    assert "atrContext" in missing


def test_build_context_pack_self_and_tradekit_performance_empty_safe():
    result = cb.build_context_pack(_base_inputs())
    payload = result["payload_json"]
    assert payload["selfPerformance"]["n"] == 0
    assert payload["tradeKitPerformance"]["daysTraded"] == 0


def test_build_context_pack_size_budget_warning_does_not_crash(caplog):
    huge_chain = [
        {"strike": float(20000 + i), "ce": _leg(1000, 10, 100, 12.0, 50.0),
         "pe": _leg(1000, 10, 100, 12.0, 50.0), "source": "MERGED"}
        for i in range(2000)
    ]
    with caplog.at_level("WARNING"):
        result = cb.build_context_pack(_base_inputs(chain=huge_chain))
    assert result["status"] in ("FULL", "PARTIAL")
    assert any("AI_PACK_SIZE_BUDGET" in r.message for r in caplog.records)


# ── fetch_and_build_context_pack: async orchestration, mocked I/O ──────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr5.db")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    return dbase


def _mock_fyers_chain(spot_price, count=5):
    return {
        "underlyingValue": spot_price, "strikePrices": [24500],
        "expiryDates": ["31-Jul-2026"],
        "data": [{"strikePrice": 24500, "expiryDate": "31-Jul-2026",
                   "CE": {"lastPrice": 112.0, "openPrice": 108.0, "totalTradedVolume": 25000, "impliedVolatility": 12.9, "symbol": "X"},
                   "PE": {"lastPrice": 89.0, "openPrice": 90.0, "totalTradedVolume": 21000, "impliedVolatility": 13.0, "symbol": "Y"}}],
    }


async def _mock_nse_chain():
    return {"data": [{"strikePrice": 24500, "expiryDate": "31-Jul-2026",
                       "CE": {"openInterest": 400000, "changeinOpenInterest": 30000, "totalTradedVolume": 25000, "impliedVolatility": 12.9, "lastPrice": 112.0},
                       "PE": {"openInterest": 420000, "changeinOpenInterest": 4000, "totalTradedVolume": 21000, "impliedVolatility": 13.0, "lastPrice": 89.0}}]}


async def _mock_symbol_history(symbol, resolution="1", range_from=None, range_to=None):
    return [
        {"date": "2026-07-27T09:15:00+05:30", "open": 100, "high": 105, "low": 98, "close": 103, "volume": 1000},
        {"date": "2026-07-27T09:18:00+05:30", "open": 103, "high": 108, "low": 101, "close": 106, "volume": 1500},
    ]


async def _mock_vix_quote(index_name):
    return {"lastPrice": 13.2}


@pytest.mark.asyncio
async def test_fetch_and_build_context_pack_mocked_io_end_to_end(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import app.models.market_model as mm
    monkeypatch.setattr(fm, "fetch_fyers_option_chain", _mock_fyers_chain)
    monkeypatch.setattr(fm, "fetch_symbol_history", _mock_symbol_history)
    monkeypatch.setattr(mm, "fetch_nifty_chain", _mock_nse_chain)
    monkeypatch.setattr(mm, "fetch_market_index_data", _mock_vix_quote)

    t0 = time.monotonic()
    result = await cb.fetch_and_build_context_pack(
        index_name="NIFTY", trading_date="2026-07-27", spot_price=24523.0,
        atm_strike=24500.0, days_to_expiry=5, is_expiry_day=False,
        expiry_yy=26, expiry_mm=7, expiry_dd=31,
        selected_strikes=[24400, 24450, 24500, 24550, 24600],
        combined_ltp=201.0, combined_open=195.0, ce_gain=4.0, pe_gain=1.0,
        revision=1,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 60.0  # AC: "< 60 s budget (measured with mocked I/O)"
    assert result["status"] in ("FULL", "PARTIAL")
    assert result["id"] is not None

    from db.ai_models import get_latest_context_pack
    saved = await get_latest_context_pack("2026-07-27", "NIFTY")
    assert saved is not None
    assert saved["revision"] == 1
    assert json.loads(saved["payload_json"])["indexName"] == "NIFTY"


@pytest.mark.asyncio
async def test_fetch_and_build_context_pack_idempotent_rebuild_bumps_revision(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import app.models.market_model as mm
    monkeypatch.setattr(fm, "fetch_fyers_option_chain", _mock_fyers_chain)
    monkeypatch.setattr(fm, "fetch_symbol_history", _mock_symbol_history)
    monkeypatch.setattr(mm, "fetch_nifty_chain", _mock_nse_chain)
    monkeypatch.setattr(mm, "fetch_market_index_data", _mock_vix_quote)

    kwargs = dict(
        index_name="NIFTY", trading_date="2026-07-27", spot_price=24523.0,
        atm_strike=24500.0, days_to_expiry=5, is_expiry_day=False,
        expiry_yy=26, expiry_mm=7, expiry_dd=31,
        selected_strikes=[24400, 24450, 24500, 24550, 24600],
        combined_ltp=201.0, combined_open=195.0, ce_gain=4.0, pe_gain=1.0,
    )
    await cb.fetch_and_build_context_pack(revision=1, **kwargs)
    await cb.fetch_and_build_context_pack(revision=2, **kwargs)

    from db.ai_models import get_latest_context_pack
    latest = await get_latest_context_pack("2026-07-27", "NIFTY")
    assert latest["revision"] == 2  # "latest" always resolves to the higher revision

    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute(
            "SELECT revision FROM ai_context_packs WHERE trading_date=? AND index_name=? ORDER BY revision",
            ("2026-07-27", "NIFTY"),
        ) as cur:
            revisions = [r[0] for r in await cur.fetchall()]
    assert revisions == [1, 2]  # both rows persisted — rebuild bumps, never overwrites silently


@pytest.mark.asyncio
async def test_fetch_and_build_context_pack_degrades_on_total_fetch_failure(ai_db, monkeypatch):
    """Every fetch fails -> pack still builds (status MISSING), never raises."""
    import app.models.fyers_model as fm
    import app.models.market_model as mm

    def _boom(*a, **kw):
        raise RuntimeError("network down")

    async def _aboom(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(fm, "fetch_fyers_option_chain", _boom)
    monkeypatch.setattr(fm, "fetch_symbol_history", _aboom)
    monkeypatch.setattr(mm, "fetch_nifty_chain", _aboom)
    monkeypatch.setattr(mm, "fetch_market_index_data", _aboom)

    result = await cb.fetch_and_build_context_pack(
        index_name="NIFTY", trading_date="2026-07-27", spot_price=24523.0,
        atm_strike=24500.0, days_to_expiry=5, is_expiry_day=False,
        expiry_yy=26, expiry_mm=7, expiry_dd=31,
        selected_strikes=[24400, 24450, 24500, 24550, 24600],
        combined_ltp=201.0, combined_open=195.0, ce_gain=4.0, pe_gain=1.0,
        revision=1,
    )
    assert result["status"] == "MISSING"
    assert result["id"] is not None  # still persisted — a MISSING pack is a valid row
