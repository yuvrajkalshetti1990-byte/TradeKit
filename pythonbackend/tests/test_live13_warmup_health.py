"""LIVE-13 warmup-health observability (Issues 1+2 root: engine not warmed before
09:15 → late Day Open → blank IND/T.MODE/T.TYPE).

warmup_warning() must surface a non-silent warning when, on a trading day past the
warmup deadline, the engine is NOT running — and must NEVER start the engine (a running
PAPER engine auto-places paper trades; warmup auto-start stays owned by auto_schedule).
Offline; no engine start; no broker call.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import app.services.live_preparation as lp

_IST = ZoneInfo("Asia/Kolkata")


def _dt(h: int, m: int) -> datetime:
    # 2026-06-29 is a Monday (a normal trading weekday).
    return datetime(2026, 6, 29, h, m, tzinfo=_IST)


class _Runner:
    def __init__(self, running: bool):
        self.state = type("S", (), {"engine_running": running})()


def test_warn_when_engine_not_running_past_deadline(monkeypatch):
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: True)
    monkeypatch.setattr(lp, "_get_runner", lambda i: None)          # no runner → not running
    w = lp.warmup_warning("NIFTY", now=_dt(9, 13))
    assert w is not None and "Day Open" in w and "IND/T.MODE/T.TYPE" in w


def test_no_warn_when_engine_running(monkeypatch):
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: True)
    monkeypatch.setattr(lp, "_get_runner", lambda i: _Runner(True))
    assert lp.warmup_warning("NIFTY", now=_dt(9, 13)) is None


def test_no_warn_before_deadline(monkeypatch):
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: True)
    monkeypatch.setattr(lp, "_get_runner", lambda i: None)
    assert lp.warmup_warning("NIFTY", now=_dt(9, 5)) is None        # 09:05 < 09:12 deadline


def test_no_warn_after_market_close(monkeypatch):
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: True)
    monkeypatch.setattr(lp, "_get_runner", lambda i: None)
    assert lp.warmup_warning("NIFTY", now=_dt(16, 0)) is None


def test_no_warn_on_non_market_day(monkeypatch):
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: False)
    monkeypatch.setattr(lp, "_get_runner", lambda i: None)
    assert lp.warmup_warning("NIFTY", now=_dt(9, 13)) is None


def test_never_raises_on_error(monkeypatch):
    # Any internal error → None (never breaks the orchestrator tick).
    def _boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(lp, "_get_runner", _boom)
    monkeypatch.setattr("app.services.auto_schedule._is_market_day", lambda i, n: True)
    assert lp.warmup_warning("NIFTY", now=_dt(9, 13)) is None
