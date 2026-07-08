"""Track C — Day Open reliability serialization correctness.

`openReliable` is governed by CONFIRMATION (`day_open_confirmed`), NOT by mere
presence. UPDATED 2026-06-17: VALUE VISIBILITY is DECOUPLED from reliability —
the Open/Change VALUES are shown whenever a `day_open` exists (from any source),
so the column never collapses to "—" after a restart with only a provisional/
uncorroborated anchor. `openReliable` still reflects confirmation honestly.

These tests LOCK IN that:
  * a value is SHOWN even when unconfirmed (openReliable=false, value present);
  * "—" appears only when NO day_open value exists;
  * the displayed regime / T.TYPE are unchanged for an unconfirmed-but-present
    open (the day_open VALUE feeding regime/T.TYPE stays presence-based).
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.routes.strategy_routes as sr  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402

_IST = ZoneInfo("Asia/Kolkata")


def _make_strike(*, day_open, confirmed, source, ce=120.0, pe=110.0, ltp=230.0):
    s = StrikeState(StrikeLabel.S3)  # custom __init__(self, label)
    s.strike_price = 24050.0
    s.close = ltp
    s.ce_close = ce
    s.pe_close = pe
    s.day_open = day_open
    s.ce_day_open = day_open / 2 if day_open else None
    s.pe_day_open = day_open / 2 if day_open else None
    s.day_open_source = source
    s.day_open_confirmed = confirmed
    return s


def _fake_runner(strikes: dict):
    state = SimpleNamespace(
        engine_running=True,
        is_warming_up=False,
        is_ready_for_market=True,
        bar_index=42,
        current_time=datetime(2026, 6, 17, 14, 15, tzinfo=_IST),
        last_data_received_at=datetime(2026, 6, 17, 14, 15, tzinfo=_IST),
        shutdown_reason=None,
    )
    config = SimpleNamespace(logic=SimpleNamespace(chop_threshold=61.8))
    return SimpleNamespace(state=state, strikes=strikes, config=config)


async def _snapshot_live(monkeypatch, strike: StrikeState) -> dict:
    runner = _fake_runner({StrikeLabel.S3: strike})
    monkeypatch.setattr(sr, "get_runner", lambda idx: runner)
    import app.services.snapshot_service as _snap_mod
    monkeypatch.setattr(_snap_mod, "get_runner", lambda idx: runner)  # Phase 8: snapshot assembly consumes it here
    monkeypatch.setattr(sr, "is_market_open", lambda: False)  # skip fyers spot calls
    resp = await sr.get_table_snapshot(index="NIFTY")
    return resp["data"]["strikes"][0]


# ── Live path (StrikeState) ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unconfirmed_nonnull_day_open_shown_but_unreliable(monkeypatch):
    """A non-null but unconfirmed day_open is SHOWN (value + change), flagged unreliable.
    The value must NOT be hidden just because openReliable=false (restart regression fix)."""
    s = _make_strike(day_open=448.0, confirmed=False, source="BROKER_OPTION_OPEN_0915_PROVISIONAL")
    row = await _snapshot_live(monkeypatch, s)
    assert row["openReliable"] is False
    assert row["open"] == 448.0                          # VALUE shown, not hidden
    assert row["change"] == round(s.close - 448.0, 2)    # change shown
    assert row["dayOpenConfirmed"] is False
    assert row["dayOpenSource"] == "BROKER_OPTION_OPEN_0915_PROVISIONAL"


@pytest.mark.asyncio
async def test_restart_broker_only_open_visible_unreliable(monkeypatch):
    """Restart after 09:15 with ONLY a provisional broker open: Open visible, reliable=false."""
    s = _make_strike(day_open=420.85, confirmed=False, source="BROKER_OPTION_OPEN_0915_PROVISIONAL")
    row = await _snapshot_live(monkeypatch, s)
    assert row["open"] == 420.85
    assert row["openReliable"] is False
    assert row["dayOpenSource"] == "BROKER_OPTION_OPEN_0915_PROVISIONAL"


@pytest.mark.asyncio
async def test_confirmed_live_tick_open_visible_reliable(monkeypatch):
    """Confirmed live 09:15 tick: Open visible, reliable=true."""
    s = _make_strike(day_open=333.35, confirmed=True, source="LIVE_TICK_0915_CONFIRMED")
    row = await _snapshot_live(monkeypatch, s)
    assert row["open"] == 333.35
    assert row["openReliable"] is True
    assert row["dayOpenSource"] == "LIVE_TICK_0915_CONFIRMED"


@pytest.mark.asyncio
async def test_no_day_open_source_shows_dash(monkeypatch):
    """No day_open from any source → Open is None (UI renders '—')."""
    s = _make_strike(day_open=None, confirmed=False, source=None)
    row = await _snapshot_live(monkeypatch, s)
    assert row["open"] is None
    assert row["change"] is None
    assert row["openReliable"] is False


@pytest.mark.asyncio
async def test_confirmed_rest_0915_candle_reliable(monkeypatch):
    """Confirmed finalized/REST 09:15 candle is reliable; value+change exposed."""
    s = _make_strike(day_open=448.0, confirmed=True, source="REST_CANDLE_0915")
    row = await _snapshot_live(monkeypatch, s)
    assert row["openReliable"] is True
    assert row["open"] == 448.0
    assert row["change"] == round(s.close - 448.0, 2)


@pytest.mark.asyncio
async def test_broker_open_fallback_behavior_unchanged(monkeypatch):
    """LOCK: broker-open (confirmed=True today) stays reliable — not flipped.

    Confirms the approved scope: anchor confirmation behavior unchanged, so the
    restart fallback that prevents 'Day Open — all day' is intact.
    """
    s = _make_strike(day_open=420.85, confirmed=True, source="BROKER_OPTION_OPEN_0915")
    row = await _snapshot_live(monkeypatch, s)
    assert row["openReliable"] is True
    assert row["dayOpenSource"] == "BROKER_OPTION_OPEN_0915"


@pytest.mark.asyncio
async def test_regime_and_ttype_unchanged_for_unconfirmed_open(monkeypatch):
    """No trading-display regression: regime/T.TYPE for an unconfirmed-but-present
    open must match the same strike marked confirmed (value feeds them, not flag)."""
    common = dict(day_open=448.0, source="REST_CANDLE_0915")
    row_unconf = await _snapshot_live(monkeypatch, _make_strike(confirmed=False, **common))
    row_conf = await _snapshot_live(monkeypatch, _make_strike(confirmed=True, **common))
    assert row_unconf["regime"] == row_conf["regime"]
    assert row_unconf["tType"] == row_conf["tType"]
    assert row_unconf["lead"] == row_conf["lead"]


# ── Offline last_session path (DB-serialized dict) ───────────────────────────

async def _snapshot_offline(monkeypatch, data_row: dict) -> dict:
    import db.models as dbm
    monkeypatch.setattr(sr, "get_runner", lambda idx: None)
    import app.services.snapshot_service as _snap_mod
    monkeypatch.setattr(_snap_mod, "get_runner", lambda idx: None)  # Phase 8: snapshot assembly consumes it here

    async def _load_last(*a, **k):
        return ("2026-06-16", [{"strike_price": 24050.0, "data": data_row}])

    async def _load_md(*a, **k):
        return None

    monkeypatch.setattr(dbm, "load_last_session_snapshot", _load_last)
    monkeypatch.setattr(dbm, "load_market_data", _load_md)
    resp = await sr.get_table_snapshot(index="NIFTY")
    return resp["data"]["strikes"][0]


def _offline_data(*, day_open, confirmed, source):
    return {
        "dayOpen": day_open,
        "ceDayOpen": day_open / 2,
        "peDayOpen": day_open / 2,
        "ceClose": 120.0,
        "peClose": 110.0,
        "close": 230.0,
        "dayOpenSource": source,
        "dayOpenConfirmed": confirmed,
        "dayOpenMismatch": False,
        "indicators": {},
    }


@pytest.mark.asyncio
async def test_offline_unconfirmed_shown_but_unreliable(monkeypatch):
    """Offline last-session path: unconfirmed broker open is SHOWN, flagged unreliable."""
    row = await _snapshot_offline(
        monkeypatch, _offline_data(day_open=448.0, confirmed=False, source="BROKER_OPTION_OPEN_0915_PROVISIONAL"))
    assert row["openReliable"] is False
    assert row["open"] == 448.0                          # VALUE shown, not hidden
    assert row["change"] == round(230.0 - 448.0, 2)      # close=230.0 in _offline_data
    assert row["dayOpenSource"] == "BROKER_OPTION_OPEN_0915_PROVISIONAL"


@pytest.mark.asyncio
async def test_offline_confirmed_reliable(monkeypatch):
    row = await _snapshot_offline(
        monkeypatch, _offline_data(day_open=448.0, confirmed=True, source="REST_CANDLE_0915"))
    assert row["openReliable"] is True
    assert row["open"] == 448.0
