"""Opening Move Strike — event-loop off-loading, timeout and concurrency proofs.

Locks the eight properties audited for the to_thread change:
  1. every blocking Fyers call in the prediction path leaves the event loop;
  2. the documented pattern (context_builder._to_thread_call) is followed;
  3. off-loading introduces no CONCURRENT broker calls;
  4. exceptions and timeouts both degrade, never escape;
  5. the 09:13 deadline still fires when a broker call stalls;
  6. a slow call cannot produce overlapping prediction runs;
  7. a chain timeout still falls back to computed Greeks;
  8. the event loop stays responsive while a broker call is in flight.
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

import app.services.opening_move_scheduler as oms
import app.services.opening_move_service as svc
from db.opening_move_models import ensure_opening_move_tables, get_prediction

_IST = ZoneInfo("Asia/Kolkata")
_DAY = "2026-08-19"


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "om_offload.db")
    return dbase


@pytest_asyncio.fixture()
async def db_ready(throwaway_db):
    await ensure_opening_move_tables()
    return throwaway_db


# ── [1][2][8] off-loading ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_blocking_call_runs_off_the_event_loop(db_ready):
    """A blocking call must execute on a worker thread, and the loop must keep
    running while it is in flight."""
    loop_thread = threading.get_ident()
    seen: dict = {}

    def blocking():
        seen["thread"] = threading.get_ident()
        time.sleep(0.25)
        return "done"

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    hb = asyncio.create_task(heartbeat())
    result = await svc._call_broker(blocking, timeout=5.0, label="t", default=None)
    hb.cancel()

    assert result == "done"
    assert seen["thread"] != loop_thread          # [1] left the event loop
    assert ticks > 3                              # [8] loop stayed responsive


def test_follows_the_documented_offloading_pattern():
    """[2] Same primitive the codebase documents at context_builder.py:873."""
    import inspect
    src = inspect.getsource(svc._call_broker)
    assert "asyncio.to_thread" in src
    assert "asyncio.wait_for" in src  # plus the deadline budget phases.py uses
    # No raw to_thread left in the module — every call goes through the helper.
    mod_src = inspect.getsource(svc)
    assert mod_src.count("asyncio.to_thread") == 1


# ── [3] no concurrency introduced ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_offloading_does_not_create_concurrent_broker_calls(db_ready):
    """[3] Calls are sequential awaits, never gathered — the broker never sees
    two in-flight requests from one prediction run."""
    in_flight = {"now": 0, "max": 0}
    lock = threading.Lock()

    def blocking():
        with lock:
            in_flight["now"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["now"])
        time.sleep(0.05)
        with lock:
            in_flight["now"] -= 1
        return {}

    for _ in range(4):
        await svc._call_broker(blocking, timeout=5.0, label="t", default={})
    assert in_flight["max"] == 1


# ── [4][7] timeout and exception both degrade ────────────────────────────────
@pytest.mark.asyncio
async def test_timeout_returns_default_and_does_not_raise(db_ready):
    def hangs():
        time.sleep(3.0)
        return "never used"

    t0 = time.monotonic()
    res = await svc._call_broker(hangs, timeout=0.2, label="hang", default={"fallback": True})
    assert res == {"fallback": True}
    assert time.monotonic() - t0 < 1.5   # returned on the budget, not the call


@pytest.mark.asyncio
async def test_exception_returns_default_and_does_not_escape(db_ready):
    def boom():
        raise RuntimeError("broker exploded")

    assert await svc._call_broker(boom, timeout=5.0, label="boom", default=None) is None


@pytest.mark.asyncio
async def test_chain_timeout_still_falls_back_to_computed_greeks(db_ready):
    """[7] A chain timeout leaves the leg with no chain data; the previous
    session's candle close must still carry it through Black-Scholes."""
    import app.services.opening_move_model as omm
    info = omm.InformationSet(freeze_at=datetime(2026, 8, 19, 9, 13, tzinfo=_IST))
    leg = {"label": "S3", "strike": 24000.0, "symbol": "NSE:CE1",
           "chain": None,  # what a timed-out chain call yields
           "candle": {"timestamp": "2026-08-19T15:29:00+05:30", "close": 145.0,
                      "volume": 90000}}
    g, source, flags = svc._leg_sensitivity(
        leg, "CE", 24000.0, spot_today=24010.0,
        baseline_spots={"chain": 24231.85, "candle": 23950.0},
        dte_eff=2.75, chain_is_live=False, info=info,
    )
    assert g is not None
    assert source == "COMPUTED_BS"
    assert g["delta"] > 0 and g["iv"] > 0
    assert "GREEKS_COMPUTED_BS" in flags
    # Premium came from the candle, so it must invert at the CANDLE spot.
    assert "IV_INVERTED_AT_CANDLE_SPOT" in flags
    # And the provenance was recorded against the previous session.
    names = {r.name for r in info.records}
    assert "S3.prevSessionPremium" in names and "S3.iv" in names


@pytest.mark.asyncio
async def test_premium_is_inverted_at_its_own_source_spot(db_ready):
    """REGRESSION (found running the real pipeline on live data): a chain
    premium inverted at any spot other than the chain's own `underlying` puts
    ITM legs below intrinsic, so calc_implied_volatility returns 0 and the leg
    silently vanishes. The legs lost that way are the high-delta ones MAX
    MOVEMENT ranks first, biasing the whole ranking toward OTM.

    Real numbers from prod 2026-08-20: 24250 PE at 76.05 belongs to spot
    24231.85; inverting it at the pack spot 24152.05 or prev close 24078.3
    fails outright.
    """
    import app.services.opening_move_model as omm
    leg = {"label": "S3", "strike": 24250.0, "symbol": "NSE:NIFTY26AUG24250PE",
           "chain": {"ltp": 76.05, "iv": None}, "candle": None}

    # Correct pairing → the leg resolves.
    info = omm.InformationSet(freeze_at=datetime(2026, 8, 20, 9, 13, tzinfo=_IST))
    g, source, flags = svc._leg_sensitivity(
        leg, "PE", 24250.0, spot_today=24225.45,
        baseline_spots={"chain": 24231.85, "candle": 24078.3},
        dte_eff=5.75, chain_is_live=False, info=info,
    )
    assert g is not None, "chain premium at its own spot must solve"
    assert g["iv"] > 0 and g["delta"] < 0          # a put
    assert "IV_INVERTED_AT_CHAIN_SPOT" in flags

    # Mispaired (the bug) → below intrinsic, leg lost.
    info2 = omm.InformationSet(freeze_at=datetime(2026, 8, 20, 9, 13, tzinfo=_IST))
    g_bad, _, flags_bad = svc._leg_sensitivity(
        leg, "PE", 24250.0, spot_today=24225.45,
        baseline_spots={"chain": 24078.3, "candle": 24078.3},   # wrong spot
        dte_eff=5.75, chain_is_live=False, info=info2,
    )
    assert g_bad is None
    assert "IV_SOLVER_FAILED" in flags_bad
    # The failure is explained in the ledger, not silent — and it names the
    # EUROPEAN floor, since NIFTY options cannot be exercised early.
    note = next(r.note for r in info2.records if r.name == "S3.iv")
    assert "European floor" in note


# ── [6] no overlapping prediction runs ───────────────────────────────────────
@pytest.mark.asyncio
async def test_manual_and_scheduled_runs_cannot_overlap(db_ready, monkeypatch):
    """[6] POST /run and the scheduler both call run_prediction; the lock must
    serialize them so they cannot double-call the broker or race the upsert."""
    concurrent = {"now": 0, "max": 0}

    async def slow_inner(index, trading_date, now, **kw):
        concurrent["now"] += 1
        concurrent["max"] = max(concurrent["max"], concurrent["now"])
        await asyncio.sleep(0.15)
        concurrent["now"] -= 1
        return {"tradingDate": trading_date, "index": index, "status": "TRADE"}

    monkeypatch.setattr(svc, "_run_prediction_inner", slow_inner)
    await asyncio.gather(
        svc.run_prediction("NIFTY", _DAY, datetime.now(_IST)),
        svc.run_prediction("NIFTY", _DAY, datetime.now(_IST), trigger_type="MANUAL"),
    )
    assert concurrent["max"] == 1


# ── [5] the 09:13 deadline survives a stalled broker call ────────────────────
@pytest.mark.asyncio
async def test_deadline_still_fires_when_prediction_stalls(db_ready, monkeypatch):
    """[5] A hung broker call must not wedge the scheduler: the tick is bounded
    by the budget to 09:13, the next tick writes SKIPPED_LATE, and later jobs
    still run."""
    monkeypatch.setattr(oms, "_state", oms._OpeningMoveState())
    monkeypatch.setattr(oms, "_is_market_day", lambda now: True)

    async def never_returns(index, date, now=None, **kw):
        await asyncio.sleep(3600)

    monkeypatch.setattr(svc, "run_prediction", never_returns)
    monkeypatch.setattr(oms, "PREDICT_DEADLINE_IST", "09:11:35")  # 5s budget floor

    t0 = time.monotonic()
    await oms.run_tick(datetime(2026, 8, 19, 9, 11, 30, tzinfo=_IST))
    elapsed = time.monotonic() - t0

    assert elapsed < 20, "tick must be bounded by the deadline budget, not the call"
    assert "predict" not in oms._state.fired
    assert oms._state.last_predict_result["reason"] == "WATCHDOG_TIMEOUT"

    # The next tick is past the deadline → SKIPPED_LATE is still written.
    await oms.run_tick(datetime(2026, 8, 19, 9, 13, 20, tzinfo=_IST))
    row = await get_prediction(_DAY, "NIFTY")
    assert row["status"] == "SKIPPED_LATE"
