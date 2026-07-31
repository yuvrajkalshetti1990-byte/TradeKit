"""PR-6 (M1) tests — AI scheduler (frozen-clock), design §7/§9.

Proves (execution plan PR-6 AC):
  - frozen-clock: each event fires exactly once per date, including a
    simulated restart mid-day (reconstruction from ai_run_log prevents a
    double-fire);
  - the kill switch (ai_settings.masterEnabled) suppresses ALL jobs within
    one tick;
  - the 17:30 refinement fires only when the 15:45 build actually needed it
    (PARTIAL/MISSING/ERROR/SKIPPED_NO_INPUTS), and is skipped when the 15:45
    build was already FULL/OK;
  - `_next_trading_date` reproduces a hand-verified weekend skip;
  - `auto_schedule.py` is never touched (design §11-F / §7.1) — checked at
    the repo level, not by a test, but recorded here for traceability.

Uses a REAL (throwaway) DB rather than mocking every internal call: with an
empty `strike_selection_master` and no `ai_predictions` rows, `_fire_post_close`
naturally takes its fast, real, side-effect-free "SKIPPED_NO_INPUTS" /
"no_unscored_predictions" path — no network, no fetch — which is exactly the
right depth for testing the SCHEDULER's own timing/idempotency logic without
re-mocking evaluator/context_builder internals that already have their own
test suites.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.ai_intel import scheduler as sch

_IST = ZoneInfo("Asia/Kolkata")


def _dt(hour: int, minute: int, day: int = 27) -> datetime:
    return datetime(2026, 7, day, hour, minute, tzinfo=_IST)  # a verified Monday market day


@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais

    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr6_sched.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})
    return dbase


@pytest.fixture(autouse=True)
def _reset_scheduler_state():
    """The scheduler keeps module-level singleton state — reset it before and
    after every test so tests never leak into each other."""
    sch._state = sch._AiSchedulerState()
    yield
    sch._state = sch._AiSchedulerState()


@pytest.fixture(autouse=True)
def _never_hit_real_nse(monkeypatch):
    """PR-9's cookie pre-warm (09:05+) calls the REAL get_nse_cookies() —
    every test in this module must never perform a real network call, so
    this is mocked globally rather than per-test."""
    async def _fake_get_nse_cookies():
        return "fake=cookie"
    import app.models.market_model as mm
    monkeypatch.setattr(mm, "get_nse_cookies", _fake_get_nse_cookies)


# ── kill switch ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_kill_switch_suppresses_everything_within_one_tick(ai_db, monkeypatch):
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": False})

    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
    monkeypatch.setattr(sch, "_fire_post_close", _spy)

    result = await sch.run_tick(now=_dt(15, 46))
    assert result["reason"] == "ai_master_disabled"
    assert called is False


# ── frozen-clock: fires exactly once per date ───────────────────────────────

@pytest.mark.asyncio
async def test_post_close_does_not_fire_before_1545(ai_db):
    result = await sch.run_tick(now=_dt(15, 44))
    # PR-9's morning gates (cookie_prewarm, phase1_skipped_late) also fire on
    # this SAME tick since fresh test state has never crossed 09:05/09:14
    # before — irrelevant to what this test checks (post_close specifically).
    assert "post_close" not in result["actions"]["NIFTY"]


@pytest.mark.asyncio
async def test_post_close_fires_exactly_once_across_repeated_ticks(ai_db):
    r1 = await sch.run_tick(now=_dt(15, 45))
    assert "post_close" in r1["actions"]["NIFTY"]

    r2 = await sch.run_tick(now=_dt(15, 46))
    assert "post_close" not in r2["actions"]["NIFTY"]  # already fired this date

    r3 = await sch.run_tick(now=_dt(16, 30))
    assert "post_close" not in r3["actions"]["NIFTY"]


@pytest.mark.asyncio
async def test_post_close_result_recorded_in_run_log(ai_db):
    await sch.run_tick(now=_dt(15, 45))
    from db.ai_models import get_run_log
    rows = await get_run_log("2026-07-27", "NIFTY")
    jobs = {r["job"] for r in rows}
    assert sch.JOB_POST_CLOSE in jobs
    # empty DB -> no strike_selection_master row -> the honest degraded status
    post_close_row = next(r for r in rows if r["job"] == sch.JOB_POST_CLOSE)
    assert post_close_row["status"] == "SKIPPED_NO_INPUTS"


# ── restart mid-day: reconstruction prevents double-fire ────────────────────

@pytest.mark.asyncio
async def test_restart_mid_day_does_not_refire_post_close(ai_db, monkeypatch):
    await sch.run_tick(now=_dt(15, 45))  # fires once, writes ai_run_log

    # Simulate a process restart: fresh in-memory state, nothing "fired" yet.
    sch._state = sch._AiSchedulerState()

    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
    monkeypatch.setattr(sch, "_fire_post_close", _spy)

    result = await sch.run_tick(now=_dt(16, 0))  # still same trading date, later time
    assert "post_close" not in result["actions"]["NIFTY"]  # reconstructed from ai_run_log -> already done
    assert called is False


@pytest.mark.asyncio
async def test_reconstruct_fired_reads_ai_run_log_directly(tmp_path, monkeypatch):
    import db.ai_models as aim
    import db.database as dbase
    from app.services import ai_settings as ais

    # monkeypatch (not a bare assignment) guarantees DB_PATH/settings path are
    # restored after this test even on failure — a prior version of this test
    # assigned dbase.DB_PATH directly inside a tempfile.TemporaryDirectory()
    # block, which left DB_PATH pointing at a since-deleted directory for the
    # rest of the pytest session once the `with` block exited, breaking every
    # later test that touched the real get_db_connection() (found via a full
    # regression diff — this comment documents why monkeypatch is mandatory
    # here, not optional tidiness).
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "recon.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "s.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    await aim.write_run_log({"run_date": "2026-07-27", "job": "POST_CLOSE",
                             "index_name": "NIFTY", "status": "OK"})

    sch._state = sch._AiSchedulerState()
    await sch._reconstruct_fired("NIFTY", "2026-07-27")
    assert "post_close:NIFTY" in sch._state.fired
    assert "post_close_refinement:NIFTY" not in sch._state.fired


# ── 17:30 refinement: conditional on the 15:45 result ───────────────────────

@pytest.mark.asyncio
async def test_refinement_fires_when_post_close_was_degraded(ai_db, monkeypatch):
    async def _fake_run_phase0(index, now, revision):
        return "PARTIAL", None
    monkeypatch.setattr(sch, "_run_phase0", _fake_run_phase0)

    await sch.run_tick(now=_dt(15, 45))
    assert sch._state.last_post_close_result["NIFTY"] == "PARTIAL"

    r2 = await sch.run_tick(now=_dt(17, 30))
    assert r2["actions"]["NIFTY"] == ["post_close_refinement"]


@pytest.mark.asyncio
async def test_refinement_skipped_when_post_close_was_full(ai_db, monkeypatch):
    """The 17:30 SLOT still fires each day exactly once (mirroring
    auto_schedule.py's own convention — `actions` records that the slot was
    EVALUATED, not that a rebuild happened; see e.g. `_fire_select`, which
    can also internally no-op after being marked fired). What must NOT
    happen is a second Phase-0 rebuild — verified via a call-count spy on
    `_run_phase0`, not on the `actions` list."""
    calls = {"n": 0}

    async def _fake_run_phase0(index, now, revision):
        calls["n"] += 1
        return "FULL", None
    monkeypatch.setattr(sch, "_run_phase0", _fake_run_phase0)

    await sch.run_tick(now=_dt(15, 45))
    assert sch._state.last_post_close_result["NIFTY"] == "FULL"
    assert calls["n"] == 1

    await sch.run_tick(now=_dt(17, 30))
    assert calls["n"] == 1  # refinement slot evaluated internally, but no rebuild triggered


@pytest.mark.asyncio
async def test_refinement_fires_exactly_once(ai_db, monkeypatch):
    async def _fake_run_phase0(index, now, revision):
        return "MISSING", None
    monkeypatch.setattr(sch, "_run_phase0", _fake_run_phase0)

    await sch.run_tick(now=_dt(15, 45))
    r2 = await sch.run_tick(now=_dt(17, 30))
    assert r2["actions"]["NIFTY"] == ["post_close_refinement"]
    r3 = await sch.run_tick(now=_dt(18, 0))
    assert r3["actions"]["NIFTY"] == []  # already fired


@pytest.mark.asyncio
async def test_refinement_never_fires_before_post_close_has_run(ai_db):
    # Jump straight to 17:30 without ever crossing 15:45 in between calls —
    # run_tick still processes both gates in the SAME tick, so post_close
    # fires first, and refinement's own gate (`post_close_key in fired`)
    # only ever blocks a genuinely-missing precondition, not this ordering.
    result = await sch.run_tick(now=_dt(17, 30))
    assert "post_close" in result["actions"]["NIFTY"]


# ── not a market day ─────────────────────────────────────────────────────────
#
# NOTE: app.models.market_session.is_market_day had a live bug, found while
# writing these tests — it read `compute_session_state(...).get("state")`,
# but that function's actual key is `"sessionState"` (see
# app/models/market_session.py:167 vs :135). The lookup was always None, so
# `is_market_day` never returned False — every day, weekends and holidays
# included, was treated as a market day. This also affected the REAL trading
# scheduler (auto_schedule.py's `_is_market_day` delegates to the same
# function), not just this AI scheduler. Fixed separately (out of scope for
# this AI Intel PR — a shared, non-AI file) in its own branch/PR. The tests
# below still mock `sch._is_market_day` directly regardless of the fix — that
# keeps THIS scheduler's own gating logic tested independent of the calendar
# implementation, the same convention tests/test_auto_schedule.py already
# uses.

@pytest.mark.asyncio
async def test_non_market_day_no_actions(ai_db, monkeypatch):
    monkeypatch.setattr(sch, "_is_market_day", lambda idx, now: False)
    result = await sch.run_tick(now=_dt(15, 45))
    assert result["actions"]["NIFTY"] == []


# ── _next_trading_date ───────────────────────────────────────────────────────

def test_next_trading_date_skips_weekend(monkeypatch):
    # Simulate a real weekend-aware calendar (see the module-level NOTE above
    # on why the REAL is_market_day can't be relied on for this today).
    market_days = {"2026-08-03"}  # only Monday is a market day in this fixture

    def _fake_is_market_day(index, now):
        return now.strftime("%Y-%m-%d") in market_days or now.strftime("%Y-%m-%d") == "2026-07-31"
    monkeypatch.setattr(sch, "_is_market_day", _fake_is_market_day)

    friday = datetime(2026, 7, 31, 15, 45, tzinfo=_IST)
    assert sch._next_trading_date("NIFTY", friday) == "2026-08-03"


def test_next_trading_date_plain_weekday():
    monday = _dt(15, 45)  # 2026-07-27, Monday
    assert sch._next_trading_date("NIFTY", monday) == "2026-07-28"  # Tuesday


# ── multi-index iteration (design §8.1-B: ai_settings.indices) ──────────────

@pytest.mark.asyncio
async def test_multiple_configured_indices_each_get_own_fired_state(ai_db, monkeypatch):
    from app.services import ai_settings as ais
    ais.save_settings({"indices": ["NIFTY", "BANKNIFTY"]})

    calls = []

    async def _spy(index, now, today):
        calls.append(index)
    monkeypatch.setattr(sch, "_fire_post_close", _spy)

    result = await sch.run_tick(now=_dt(15, 45))
    assert set(calls) == {"NIFTY", "BANKNIFTY"}
    assert "post_close" in result["actions"]["NIFTY"]
    assert "post_close" in result["actions"]["BANKNIFTY"]


# ── PR-9: Phase 1 scheduler slots (09:05 / 09:08:15 / 09:15:30) ─────────────

def _dt_sec(hour: int, minute: int, second: int, day: int = 27) -> datetime:
    return datetime(2026, 7, day, hour, minute, second, tzinfo=_IST)


@pytest.mark.asyncio
async def test_cookie_prewarm_fires_once_at_0905(ai_db, monkeypatch):
    calls = 0

    async def _spy():
        nonlocal calls
        calls += 1
        return "cookie"
    import app.models.market_model as mm
    monkeypatch.setattr(mm, "get_nse_cookies", _spy)

    r1 = await sch.run_tick(now=_dt_sec(9, 5, 0))
    assert "cookie_prewarm" in r1["actions"]["NIFTY"]
    assert calls == 1

    r2 = await sch.run_tick(now=_dt_sec(9, 6, 0))
    assert "cookie_prewarm" not in r2["actions"]["NIFTY"]
    assert calls == 1  # not re-fired


@pytest.mark.asyncio
async def test_cookie_prewarm_does_not_fire_before_0905(ai_db):
    result = await sch.run_tick(now=_dt_sec(9, 4, 59))
    assert "cookie_prewarm" not in result["actions"]["NIFTY"]


@pytest.mark.asyncio
async def test_phase1_fires_exactly_once_at_0910(ai_db, monkeypatch):
    calls = []

    async def _spy(index, today, **kw):
        calls.append(index)
        return {"status": "SKIPPED_NO_PACK", "prediction_id": None, "degraded": None,
                "late_open_mode": None}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    r1 = await sch.run_tick(now=_dt_sec(9, 10, 0))  # PHASE1_FIRE_TIME_IST
    assert "phase1" in r1["actions"]["NIFTY"]
    assert calls == ["NIFTY"]

    r2 = await sch.run_tick(now=_dt_sec(9, 11, 0))
    assert "phase1" not in r2["actions"]["NIFTY"]
    assert calls == ["NIFTY"]  # not re-fired


@pytest.mark.asyncio
async def test_phase1_does_not_fire_before_0910(ai_db, monkeypatch):
    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return {"status": "READY", "prediction_id": 1, "degraded": False, "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    result = await sch.run_tick(now=_dt_sec(9, 9, 59))
    assert "phase1" not in result["actions"]["NIFTY"]
    assert called is False


@pytest.mark.asyncio
async def test_phase1_missed_window_skipped_late_and_logged(ai_db, monkeypatch):
    """design §9 missed-window policy: 'Phase 1 fires only if now <= 09:14
    (else skipped, logged SKIPPED_LATE)'."""
    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return {"status": "READY", "prediction_id": 1, "degraded": False, "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    result = await sch.run_tick(now=_dt_sec(9, 14, 1))  # 1s past the cutoff
    assert "phase1_skipped_late" in result["actions"]["NIFTY"]
    assert called is False

    from db.ai_models import get_run_log
    rows = await get_run_log("2026-07-27", "NIFTY")
    skipped = [r for r in rows if r["job"] == sch.JOB_PRE_OPEN]
    assert skipped and skipped[0]["status"] == "SKIPPED_LATE"


@pytest.mark.asyncio
async def test_phase1_exactly_at_late_cutoff_still_fires(ai_db, monkeypatch):
    """09:14:00 exactly is still within the window (design: 'now <= 09:14')."""
    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return {"status": "READY", "prediction_id": 1, "degraded": False, "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    result = await sch.run_tick(now=_dt_sec(9, 14, 0))
    assert "phase1" in result["actions"]["NIFTY"]
    assert called is True


@pytest.mark.asyncio
async def test_late_open_rearm_fires_only_when_armed(ai_db, monkeypatch):
    async def _phase1_normal(index, today, **kw):
        return {"status": "READY", "prediction_id": 1, "degraded": False, "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _phase1_normal)

    await sch.run_tick(now=_dt_sec(9, 10, 0))  # not late_open_mode
    result = await sch.run_tick(now=_dt_sec(9, 15, 30))
    assert "phase1_rearm" not in result["actions"]["NIFTY"]


@pytest.mark.asyncio
async def test_late_open_rearm_fires_when_armed(ai_db, monkeypatch):
    calls = []

    async def _phase1_late_open(index, today, run_seq=1, trigger_type="SCHEDULED",
                                 job_name="PRE_OPEN", **kw):
        calls.append((run_seq, job_name))
        late = run_seq == 1
        return {"status": "READY", "prediction_id": 1, "degraded": False,
                "late_open_mode": late}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _phase1_late_open)

    r1 = await sch.run_tick(now=_dt_sec(9, 10, 0))
    assert sch._state.phase1_late_open.get("NIFTY") is True

    r2 = await sch.run_tick(now=_dt_sec(9, 15, 30))
    assert "phase1_rearm" in r2["actions"]["NIFTY"]
    assert (2, sch.JOB_PRE_OPEN_REARM) in calls

    r3 = await sch.run_tick(now=_dt_sec(9, 16, 0))
    assert "phase1_rearm" not in r3["actions"]["NIFTY"]  # not re-fired


@pytest.mark.asyncio
async def test_late_open_rearm_reconstructed_from_prediction_row_after_restart(ai_db, monkeypatch):
    """Restart-safety for the re-arm decision specifically: ai_run_log has no
    late_open_mode column, so reconstruction reads it from the actual
    run_seq=1 prediction row (ai_predictions.late_open_mode) instead."""
    import db.ai_models as aim

    pid = await aim.insert_prediction({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "trigger_type": "SCHEDULED", "direction": "UP",
        "late_open_mode": 1,
    })
    await aim.mark_prediction_ready(pid)
    await aim.write_run_log({"run_date": "2026-07-27", "job": sch.JOB_PRE_OPEN,
                             "index_name": "NIFTY", "status": "READY"})

    # Simulate a restart: fresh in-memory state (phase1_late_open lost).
    sch._state = sch._AiSchedulerState()

    calls = []

    async def _spy(index, today, run_seq=1, trigger_type="SCHEDULED",
                   job_name="PRE_OPEN", **kw):
        calls.append(run_seq)
        return {"status": "READY", "prediction_id": 99, "degraded": False,
                "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    result = await sch.run_tick(now=_dt_sec(9, 15, 30))
    assert "phase1_rearm" in result["actions"]["NIFTY"]
    assert calls == [2]


@pytest.mark.asyncio
async def test_late_open_rearm_not_reconstructed_if_rearm_already_ran(ai_db, monkeypatch):
    """If a run_seq=2 prediction already exists, the re-arm already happened
    — restart reconstruction must not re-fire it."""
    import db.ai_models as aim

    p1 = await aim.insert_prediction({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "trigger_type": "SCHEDULED", "direction": "UP",
        "late_open_mode": 1,
    })
    await aim.mark_prediction_ready(p1)
    p2 = await aim.insert_prediction({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1,
        "run_seq": 2, "trigger_type": "LATE_OPEN_REARM", "direction": "UP",
    })
    await aim.mark_prediction_ready(p2)
    await aim.write_run_log({"run_date": "2026-07-27", "job": sch.JOB_PRE_OPEN_REARM,
                             "index_name": "NIFTY", "status": "READY"})

    sch._state = sch._AiSchedulerState()

    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return {"status": "READY", "prediction_id": 1, "degraded": False, "late_open_mode": False}
    from app.ai_intel import phases
    monkeypatch.setattr(phases, "run_phase1", _spy)

    result = await sch.run_tick(now=_dt_sec(9, 16, 0))
    assert "phase1_rearm" not in result["actions"]["NIFTY"]
    assert called is False
