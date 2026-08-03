"""Straddle-report scheduler retry semantics.

REGRESSION ORIGIN (2026-08-03, production-observed): Fyers `history` returned
{'s': 'no_data'} for every symbol from ~09:15 until 10:42 — 554 errors in the
09:00 hour alone — while `quotes` kept working. The 09:20 scheduler hook fired
into that window, wrote nothing, and the day produced no report at all, even
though the API was healthy from 10:42 for the next five hours.

The cause was not the outage. It was that `_maybe_fire_straddle_report` added the
day's key to `_state.fired` BEFORE attempting, and `generate_and_persist` swallows
per-index failures and returns {written, skipped} rather than raising — so a total
failure was indistinguishable from success and nothing ever retried.

`_maybe_fire_straddle_report` had ZERO test coverage at the time, which is why the
eager-mark was never questioned. These tests encode the contract directly:

    a run that writes nothing MUST remain retryable
    a run that writes something MUST NOT run again that day
    retries MUST stop at the cutoff

Offline: `generate_and_persist` / `enrich_with_outcome` are monkeypatched, so no
broker call, no DB, no network.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.services import auto_schedule as sch

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def _clean_scheduler_state():
    """Each test starts with an empty fired-set (module-level singleton)."""
    sch._state.fired.clear()
    sch._state.date = None
    yield
    sch._state.fired.clear()
    sch._state.date = None


def _at(h: int, m: int) -> datetime:
    return datetime(2026, 8, 3, h, m, tzinfo=IST)


def _stub_generate(monkeypatch, results: list[dict]):
    """Queue of summaries returned by successive generate_and_persist calls.
    Returns the call-count list so a test can assert how many times it ran."""
    calls: list[str] = []

    async def _fake(target):
        calls.append(str(target))
        return results[min(len(calls) - 1, len(results) - 1)]

    monkeypatch.setattr(
        "app.services.straddle_report_service.generate_and_persist", _fake, raising=False
    )
    return calls


def _stub_enrich(monkeypatch, result: dict):
    async def _fake(target):
        return result
    monkeypatch.setattr(
        "app.services.straddle_report_service.enrich_with_outcome", _fake, raising=False
    )


NOTHING_WRITTEN = {"date": "2026-08-03", "written": [], "skipped": ["NIFTY", "BANKNIFTY"]}
WROTE_ALL = {"date": "2026-08-03", "written": ["NIFTY", "BANKNIFTY"], "skipped": []}


# ── the exact production failure ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_no_data_at_0920_retries_and_succeeds_when_fyers_recovers(monkeypatch):
    """THE 2026-08-03 SCENARIO. 09:20 writes nothing; a later tick must retry and
    win. Before the fix the second call never happened and the day stayed empty."""
    calls = _stub_generate(monkeypatch, [NOTHING_WRITTEN, WROTE_ALL])
    _stub_enrich(monkeypatch, {"enriched": False, "reason": "no_report"})

    await sch._maybe_fire_straddle_report(_at(9, 20), "2026-08-03")
    assert len(calls) == 1
    assert "straddle_report:2026-08-03" not in sch._state.fired, (
        "a run that wrote nothing must stay retryable"
    )

    # 10:42 IST — Fyers recovered in production at exactly this time.
    await sch._maybe_fire_straddle_report(_at(10, 42), "2026-08-03")
    assert len(calls) == 2
    assert "straddle_report:2026-08-03" in sch._state.fired


@pytest.mark.asyncio
async def test_success_is_not_repeated(monkeypatch):
    """Once written, the day is done — no re-fetch on every subsequent tick."""
    calls = _stub_generate(monkeypatch, [WROTE_ALL])
    _stub_enrich(monkeypatch, {"enriched": True})

    await sch._maybe_fire_straddle_report(_at(9, 20), "2026-08-03")
    await sch._maybe_fire_straddle_report(_at(9, 21), "2026-08-03")
    await sch._maybe_fire_straddle_report(_at(14, 0), "2026-08-03")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_retries_stop_at_cutoff(monkeypatch):
    """A genuinely dataless day must stop retrying at the cutoff, not loop all
    night against Fyers."""
    calls = _stub_generate(monkeypatch, [NOTHING_WRITTEN])
    _stub_enrich(monkeypatch, {"enriched": False, "reason": "no_report"})

    await sch._maybe_fire_straddle_report(_at(15, 29), "2026-08-03")
    assert len(calls) == 1, "still inside the window"

    await sch._maybe_fire_straddle_report(_at(15, 31), "2026-08-03")
    assert len(calls) == 1, "past STRADDLE_RETRY_CUTOFF_IST — must not attempt again"


@pytest.mark.asyncio
async def test_not_fired_before_scheduled_time(monkeypatch):
    calls = _stub_generate(monkeypatch, [WROTE_ALL])
    _stub_enrich(monkeypatch, {"enriched": True})
    await sch._maybe_fire_straddle_report(_at(9, 19), "2026-08-03")
    assert calls == []


@pytest.mark.asyncio
async def test_exception_also_stays_retryable(monkeypatch):
    """An exception is at least as retryable as a skip. The old code burned the
    day here too — the key was already set before the try block."""
    calls: list[str] = []

    async def _boom(target):
        calls.append(str(target))
        raise RuntimeError("fyers timeout")

    monkeypatch.setattr(
        "app.services.straddle_report_service.generate_and_persist", _boom, raising=False
    )
    _stub_enrich(monkeypatch, {"enriched": False, "reason": "no_report"})

    await sch._maybe_fire_straddle_report(_at(9, 20), "2026-08-03")
    assert len(calls) == 1
    assert "straddle_report:2026-08-03" not in sch._state.fired
    # and it does not escape into the tick loop
    await sch._maybe_fire_straddle_report(_at(9, 25), "2026-08-03")
    assert len(calls) == 2


# ── enrichment shares the same contract ─────────────────────────────────────

@pytest.mark.asyncio
async def test_enrich_retries_until_the_report_exists(monkeypatch):
    """Enrichment at 15:45 can legitimately run before the report row exists (the
    report may still have been retrying). It must retry rather than consume the
    day, so the two jobs self-order without a hard dependency."""
    _stub_generate(monkeypatch, [WROTE_ALL])
    state = {"enriched": False, "reason": "no_report"}

    calls: list[str] = []

    async def _fake(target):
        calls.append(str(target))
        return dict(state)

    monkeypatch.setattr(
        "app.services.straddle_report_service.enrich_with_outcome", _fake, raising=False
    )

    await sch._maybe_fire_straddle_report(_at(15, 45), "2026-08-03")
    assert len(calls) == 1
    assert "straddle_enrich:2026-08-03" not in sch._state.fired

    state["enriched"] = True
    await sch._maybe_fire_straddle_report(_at(16, 0), "2026-08-03")
    assert len(calls) == 2
    assert "straddle_enrich:2026-08-03" in sch._state.fired
