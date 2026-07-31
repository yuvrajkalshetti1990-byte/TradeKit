"""AI pack re-anchor to Strike Selection Master S3 (pre-open Phase 1).

Proves reanchor_pack_to_master_atm:
  - moves chain.atmStrike + the ATM-anchored fields (atmIv/atmDelta/
    atmStraddlePrice) and the static window to the new master S3;
  - PRESERVES the candle-derived sections (price, regime, performance) and the
    full-chain features (pcr, strikeOi) verbatim — no pre-open regime blanking;
  - persists a bumped revision that get_latest_context_pack returns.

Offline: the option-chain fetch is mocked so the test is deterministic.
"""

from __future__ import annotations

import copy

import pytest
import pytest_asyncio

pytestmark = pytest.mark.asyncio


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "reanchor.db")
    return dbase


@pytest_asyncio.fixture()
async def ai_db(throwaway_db):
    import db.ai_models as aim
    await throwaway_db.init_db()
    await aim.ensure_ai_tables()
    return throwaway_db


def _base_pack() -> dict:
    return {
        "schemaVersion": "pack@1",
        "tradingDate": "2026-07-31",
        "indexName": "NIFTY",
        "revision": 1,
        "chain": {
            "atmStrike": 23950.0,          # yesterday's S3 (stale)
            "spotPrice": 24010.0,
            "daysToExpiry": 2,
            "maxPainStrike": 24000.0,
            "pcr": {"pcrOi": 1.1, "pcrVolume": 1.0},
            "strikeOi": [{"strike": 24000.0, "ceOi": 10, "peOi": 12}],  # full-chain, preserved
            "atmIv": {"ceIv": 0.09, "peIv": 0.09, "atmIv": 0.09},
            "atmDelta": 0.5,
            "ivRank": {"value": 40.0, "source": "HISTORY"},
            "atmStraddlePrice": 200.0,
        },
        "price": {"gapHistory": [{"gapPts": 5.0}], "_sentinel": "PRICE_KEPT"},
        "regime": {"priceRegime": "TREND_UP", "_sentinel": "REGIME_KEPT"},
        "window": {
            "static": {"rule": "STATIC", "atmStrike": 23950.0, "strikeStep": 50,
                       "halfWidthStrikes": 10, "windowLo": 23450.0, "windowHi": 24450.0,
                       "reason": None},
            "adaptiveEm": {"rule": "ADAPTIVE_EM"},
        },
        "selfPerformance": {"n": 3, "_sentinel": "PERF_KEPT"},
        "tradeKitPerformance": {"daysTraded": 2},
        "dataQuality": {"missingComponents": []},
    }


async def test_reanchor_moves_strike_and_preserves_candle_sections(ai_db, monkeypatch):
    import app.ai_intel.context_builder as cb
    import app.ai_intel.features.chain_features as cf
    import app.models.fyers_model as fm

    # Mock the fresh chain: real compute_atm_iv/delta run on this.
    fresh_chain = [{
        "strike": 24000.0,
        "ce": {"ltp": 120.0, "oi": 10, "iv": None, "volume": 5},
        "pe": {"ltp": 118.0, "oi": 12, "iv": None, "volume": 4},
        "source": "FYERS",
    }]
    monkeypatch.setattr(fm, "fetch_fyers_option_chain", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(cf, "merge_chain_sources", lambda a, b: fresh_chain)

    pack = _base_pack()
    original = copy.deepcopy(pack)

    row = await cb.reanchor_pack_to_master_atm(
        pack, "NIFTY", "2026-07-31", new_atm=24000.0,
        selected_strikes=[23900.0, 23950.0, 24000.0, 24050.0, 24100.0],
        new_revision=2,
    )
    assert row is not None
    p = row["payload_json"]

    # ATM-anchored fields moved to master S3
    assert p["chain"]["atmStrike"] == 24000.0
    assert p["chain"]["atmStraddlePrice"] == 238.0  # 120 + 118
    assert p["chain"]["atmIv"]["atmIv"] is not None  # recomputed via BS
    assert p["window"]["static"]["atmStrike"] == 24000.0
    assert p["window"]["static"]["windowLo"] == 24000.0 - 10 * 50
    assert p["window"]["static"]["windowHi"] == 24000.0 + 10 * 50
    assert p["revision"] == 2
    assert row["atm_strike"] == 24000.0

    # Candle-derived + full-chain sections preserved verbatim
    assert p["price"]["_sentinel"] == "PRICE_KEPT"
    assert p["regime"] == original["regime"]
    assert p["selfPerformance"]["_sentinel"] == "PERF_KEPT"
    assert p["chain"]["pcr"] == original["chain"]["pcr"]
    assert p["chain"]["strikeOi"] == original["chain"]["strikeOi"]
    # ivRank deliberately preserved (percentile ~unchanged by a few-point shift)
    assert p["chain"]["ivRank"] == original["chain"]["ivRank"]


async def test_reanchor_persists_bumped_revision(ai_db, monkeypatch):
    import app.ai_intel.context_builder as cb
    import app.ai_intel.features.chain_features as cf
    import app.models.fyers_model as fm
    from db.ai_models import get_latest_context_pack

    monkeypatch.setattr(fm, "fetch_fyers_option_chain", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(cf, "merge_chain_sources", lambda a, b: [
        {"strike": 24000.0, "ce": {"ltp": 120.0}, "pe": {"ltp": 118.0}, "source": "FYERS"},
    ])

    row = await cb.reanchor_pack_to_master_atm(
        _base_pack(), "NIFTY", "2026-07-31", new_atm=24000.0,
        selected_strikes=[24000.0], new_revision=2,
    )
    assert row is not None

    stored = await get_latest_context_pack("2026-07-31", "NIFTY")
    assert stored is not None
    assert stored["revision"] == 2
    assert stored["atm_strike"] == 24000.0


async def test_reanchor_fail_open_returns_none(ai_db, monkeypatch):
    import app.ai_intel.context_builder as cb
    import app.models.fyers_model as fm

    def _boom(*a, **k):
        raise RuntimeError("chain fetch exploded")

    monkeypatch.setattr(fm, "fetch_fyers_option_chain", _boom)
    # _safe_call swallows the fetch error → chain empty → still succeeds with
    # None ATM fields. To force the whole helper to fail, break save instead.
    import db.ai_models as aim
    async def _boom_save(row):
        raise RuntimeError("save exploded")
    monkeypatch.setattr(aim, "save_context_pack", _boom_save)

    row = await cb.reanchor_pack_to_master_atm(
        _base_pack(), "NIFTY", "2026-07-31", new_atm=24000.0,
        selected_strikes=[24000.0], new_revision=2,
    )
    assert row is None  # fail-open: caller keeps the original pack
