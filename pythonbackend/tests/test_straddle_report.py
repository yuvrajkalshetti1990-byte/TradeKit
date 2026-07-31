"""Daily Market-Open Straddle Report — service math + persistence tests.

Proves (against a throwaway DB, never production):
  - the straddle P&L math (entry, 1-min, 3-min) and gap/ATM are computed correctly;
  - NIFTY rows carry the AI factor snapshot; non-NIFTY rows leave AI fields None
    (the AI engine runs NIFTY-only — never fabricate factors);
  - the report table round-trips and upsert is idempotent per (date, index);
  - enrich_with_outcome merges direction_hit into the stored NIFTY row.

Advisory-only: nothing here places an order or touches the runner. All Fyers +
AI-table reads are mocked, so the test is deterministic and offline.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
import pytest_asyncio

pytestmark = pytest.mark.asyncio


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "straddle.db")
    return dbase


@pytest_asyncio.fixture()
async def report_db(throwaway_db):
    import db.straddle_report_models as srm
    await throwaway_db.init_db()
    await srm.ensure_straddle_report_tables()
    return throwaway_db


# ── Deterministic Fyers / AI mocks ──────────────────────────────────────────
_CE = "NSE:NIFTY2680724000CE"
_PE = "NSE:NIFTY2680724000PE"


async def _fake_history(symbol, resolution="1", range_from=None, range_to=None):
    """Daily-close ('D') and today-1min ('1') candle fixtures keyed by symbol.
    Any *-INDEX or *-EQ (F&O-stock) symbol is treated as the spot underlying
    (same fixture for all — the lot_size, not the spot, is what differs)."""
    is_spot = "-INDEX" in symbol or symbol.endswith("-EQ")
    if resolution == "D":
        if is_spot:
            prev = 23990.0
        else:
            prev = {_CE: 130.0, _PE: 140.0}.get(symbol)
        return [{"date": "d", "open": prev, "high": prev, "low": prev,
                 "close": prev, "volume": 0}] if prev is not None else []
    # resolution == "1": today's 1-min candles
    if is_spot:
        return [{"date": "t", "open": 24010.0, "high": 24010.0, "low": 24010.0,
                 "close": 24010.0, "volume": 0}]
    if symbol == _CE:
        closes = [120.0, 121.0, 118.0]
        return [{"date": "t", "open": 125.0, "high": 130.0, "low": 118.0,
                 "close": c, "volume": 0} for c in closes]
    if symbol == _PE:
        closes = [122.0, 123.0, 119.0]
        return [{"date": "t", "open": 128.0, "high": 130.0, "low": 119.0,
                 "close": c, "volume": 0} for c in closes]
    return []


async def _fake_resolve(spot_symbol, atm_strike):
    return _CE, _PE


_FAKE_FACTORS = [
    {"label": "PCR", "verdict": "BULLISH", "displayValue": "1.24", "agree": True},
    {"label": "Max Pain", "verdict": "BEARISH", "displayValue": "24050", "agree": False},
    {"label": "Regime", "verdict": "BULLISH", "displayValue": "TREND_UP", "agree": True},
    {"label": "IV Rank", "verdict": "LOW", "displayValue": "18", "agree": None},
]


async def _fake_prediction(index_name, phase, trading_date=None):
    if index_name != "NIFTY" or phase != 2:
        return None
    return {
        "id": 4242,
        "direction": "UP",
        "confidence_calibrated": 0.61,
        "strategy_rec": "SELL_STRADDLE",
        "factors_json": json.dumps(_FAKE_FACTORS),
        "premium_forecast_json": json.dumps({"premiumOutlook": "CONTRACTION"}),
    }


def _patch_service(monkeypatch):
    import app.services.straddle_report_service as svc
    monkeypatch.setattr(svc, "fetch_symbol_history", _fake_history)
    monkeypatch.setattr(svc, "_resolve_option_symbols", _fake_resolve)
    monkeypatch.setattr(svc, "get_latest_prediction", _fake_prediction)
    return svc


# ── P&L math + AI snapshot ──────────────────────────────────────────────────
async def test_nifty_math_and_ai_snapshot(report_db, monkeypatch):
    svc = _patch_service(monkeypatch)
    payload = await svc.build_report_for_index("NIFTY", date(2026, 8, 7))

    # entry = 125 + 128 = 253; exit_1m = 120 + 122 = 242; pnl_1m = 11 * 65 = 715
    assert payload["entryTotal"] == 253.0
    assert payload["pnl1m"] == 715.0
    # exit_3m = 118 + 119 = 237; pnl_3m = 16 * 65 = 1040
    assert payload["pnl3m"] == 1040.0
    # gap = 24010 - 23990 = 20; ATM = round(24010/50)*50 = 24000
    assert payload["gapPts"] == 20.0
    assert payload["atmStrike"] == 24000
    # AI snapshot present for NIFTY
    assert payload["aiDirection"] == "UP"
    assert payload["aiConfidence"] == 0.61
    assert payload["aiStrategyRec"] == "SELL_STRADDLE"
    assert payload["aiPremiumOutlook"] == "CONTRACTION"
    assert len(payload["aiFactors"]) == 4
    assert payload["aiPredictionId"] == 4242


async def test_non_nifty_has_no_ai_fields(report_db, monkeypatch):
    svc = _patch_service(monkeypatch)
    payload = await svc.build_report_for_index("BANKNIFTY", date(2026, 8, 7))
    # Straddle actuals still computed (lot=15 for BANKNIFTY)
    assert payload["entryTotal"] == 253.0
    assert payload["pnl1m"] == 11.0 * 15
    # AI never runs for BANKNIFTY — fields are None, never fabricated
    assert payload["aiDirection"] is None
    assert payload["aiConfidence"] is None
    assert payload["aiFactors"] is None
    assert payload["aiPredictionId"] is None


async def test_bajfinance_fno_stock_uses_its_lot_and_no_ai(report_db, monkeypatch):
    svc = _patch_service(monkeypatch)
    payload = await svc.build_report_for_index("BAJFINANCE", date(2026, 8, 7))
    # F&O stock: actuals computed with BAJFINANCE lot_size=1250, step=10
    assert payload is not None
    assert payload["indexName"] == "BAJFINANCE"
    assert payload["lotSize"] == 1250
    assert payload["entryTotal"] == 253.0          # 125 + 128
    assert payload["pnl1m"] == 11.0 * 1250          # (253 - 242) * 1250
    # AI runs NIFTY-only — a stock never carries factors
    assert payload["aiDirection"] is None
    assert payload["aiFactors"] is None


# ── Persistence round-trip + idempotency ────────────────────────────────────
async def test_generate_persists_and_upsert_idempotent(report_db, monkeypatch):
    import db.straddle_report_models as srm
    svc = _patch_service(monkeypatch)

    summary = await svc.generate_and_persist(date(2026, 8, 7))
    assert set(summary["written"]) == {"NIFTY", "BANKNIFTY", "SENSEX", "BAJFINANCE"}

    rows = await srm.get_straddle_reports("NIFTY", limit=10)
    assert len(rows) == 1
    assert rows[0]["tradingDate"] == "2026-08-07"
    assert rows[0]["pnl1m"] == 715.0

    # Re-run same day → overwrites, never duplicates
    await svc.generate_and_persist(date(2026, 8, 7))
    rows2 = await srm.get_straddle_reports("NIFTY", limit=10)
    assert len(rows2) == 1


async def test_enrich_merges_outcome(report_db, monkeypatch):
    import app.services.straddle_report_service as svc
    import db.straddle_report_models as srm
    _patch_service(monkeypatch)

    await svc.generate_and_persist(date(2026, 8, 7))

    async def _fake_outcome(pred_id):
        assert pred_id == 4242
        return {"direction_hit": 1, "actual_open_move_pct": 0.42}

    monkeypatch.setattr(svc, "get_prediction_outcome", _fake_outcome)
    result = await svc.enrich_with_outcome(date(2026, 8, 7))
    assert result["enriched"] is True

    row = await srm.get_straddle_report("2026-08-07", "NIFTY")
    assert row["directionHit"] == 1
    assert row["actualOpenMovePct"] == 0.42
    # Enrichment must not clobber the straddle actuals
    assert row["pnl1m"] == 715.0
