"""Task 7 — Rehydration characterization: CLEAN_START vs CRASH_RECOVERY.

After replay_session() fires + persists trades to the temp DB, a fresh
StrategyRunner is built on the SAME DB and its _sync_strike_state_from_db()
P&L/banked seeding is run under each startup classification.

NOTE: _sync_strike_state_from_db() does a LOCAL `from datetime import datetime`
and derives "today" from real now(), so to make the persisted scenario-dated
trades count as "today's" we patch the stdlib datetime module (picked up by the
method's local import) for the duration of the seeding call. Harness-only.
"""
from __future__ import annotations
import asyncio
import datetime as _dt
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]


def _rehydrate(sr, mode: str) -> dict:
    from app.strategy.config import StrategyConfig
    from app.strategy.strategy_runner import StrategyRunner

    scenario_date = _dt.date.fromisoformat(str(sr._scenario.get("date", "2026-05-11"))[:10])
    fake_now = _dt.datetime(scenario_date.year, scenario_date.month, scenario_date.day, 15, 30, 0,
                            tzinfo=_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
    _real = _dt.datetime

    class _FakeDatetime(_real):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return fake_now.astimezone(tz) if tz is not None else fake_now

    # Patch the stdlib datetime module so the method's local
    # `from datetime import datetime` picks up the fake.
    sr._monkeypatch.setattr(_dt, "datetime", _FakeDatetime)
    try:
        cfg = StrategyConfig(index=sr._runner.config.index)
        fresh = StrategyRunner(cfg)
        fresh.startup_classification = mode
        asyncio.run(fresh._sync_strike_state_from_db())
        return {
            "per_strike_banked": {lbl.value: s.banked for lbl, s in fresh.strikes.items()},
            "account_realized": fresh.state.account.realized_pnl,
            "daily_realized": fresh.state.daily.realized_pnl,
        }
    finally:
        sr._monkeypatch.setattr(_dt, "datetime", _real)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_rehydration_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    snap = {
        "clean_start": _rehydrate(sr, "CLEAN_START"),
        "crash_recovery": _rehydrate(sr, "CRASH_RECOVERY"),
    }
    assert_or_capture(f"rehydration_{scenario}", snap)
