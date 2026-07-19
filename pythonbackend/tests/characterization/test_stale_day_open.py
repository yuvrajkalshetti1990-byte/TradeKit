"""Task 11 — Stale-day-open regression (Bug #2 guard).

Drives the real _tick_update() with two ticks at 09:15:
  (1) STALE subscription snapshot: vol_traded_today == 0 (prior-session LTP).
      The leg must NOT be marked session-valid → no day-open anchor from stale data.
  (2) REAL market tick: vol_traded_today > 0 → leg becomes session-valid and the
      first-session LTP is captured.
Pins the `ce_ltt >= session_open AND ce_vol > 0` guard (strategy_runner.py ~2046)
so a refactor cannot silently let stale snapshots seed the 09:15 anchor.
"""
from __future__ import annotations
import asyncio
import datetime as _dt
import pytest
import app.strategy.strategy_runner as _sr_mod
from app.strategy.data_engine import build_fyers_symbol
from app.strategy.types import StrikeLabel

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))


def _drive_tick(sr, ce_vol, pe_vol):
    runner = sr._runner
    cfg = runner.config
    runner._market_data_armed = True
    # Session-tick validation is a POST-warmup operation (a real 09:15 tick, warmup long
    # done pre-market). The TickProcessor warmup gate only runs the session-tick / vol>0
    # guard once is_ready_for_market is True, so set it here to exercise that guard (was
    # implicitly relying on the pre-gate behavior where the tick ran unconditionally).
    runner.state.is_ready_for_market = True

    s3 = runner.strikes[StrikeLabel.S3]
    s3.strike_price = 22000.0
    s3.day_open = None
    s3.ce_session_tick_valid = False
    s3.pe_session_tick_valid = False

    scfg = runner._get_strike_config(StrikeLabel.S3)
    scfg.enabled = True

    ce_sym = build_fyers_symbol(cfg.index.value, 22000.0, "CE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
    pe_sym = build_fyers_symbol(cfg.index.value, 22000.0, "PE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)

    # Clock: today 09:15:30 IST so session is open and session_open_ts = today 09:15:00.
    real_today = _dt.datetime.now(IST).date()
    fake_now = _dt.datetime(real_today.year, real_today.month, real_today.day, 9, 15, 30, tzinfo=IST)
    _real_cls = _sr_mod.datetime

    class _Fake(_real_cls):
        @classmethod
        def now(cls, tz=None):
            return fake_now.astimezone(tz) if tz is not None else fake_now

    sr._monkeypatch.setattr(_sr_mod, "datetime", _Fake)
    runner.state.daily.date = fake_now.strftime("%Y-%m-%d")

    session_open_ts = fake_now.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    ltt = session_open_ts + 30
    runner._ltt_cache = {ce_sym: ltt, pe_sym: ltt}
    runner._vol_cache = {ce_sym: ce_vol, pe_sym: pe_vol}

    ltp_map = {ce_sym: 100.0, pe_sym: 100.0}
    asyncio.run(runner._tick_update(ltp_map))
    return s3


def test_stale_snapshot_does_not_validate_leg(runner_for_scenario):
    sr = runner_for_scenario("gap_up_day")
    s3 = _drive_tick(sr, ce_vol=0, pe_vol=0)  # stale snapshot: vol == 0
    assert s3.ce_session_tick_valid is False, "stale (vol=0) CE tick must NOT be session-valid"
    assert s3.pe_session_tick_valid is False, "stale (vol=0) PE tick must NOT be session-valid"


def test_real_tick_validates_leg(runner_for_scenario):
    sr = runner_for_scenario("gap_up_day")
    s3 = _drive_tick(sr, ce_vol=500, pe_vol=500)  # real market trade: vol > 0
    assert s3.ce_session_tick_valid is True, "real (vol>0) CE tick must be session-valid"
    assert s3.pe_session_tick_valid is True, "real (vol>0) PE tick must be session-valid"
    assert s3.ce_first_session_ltp == 100.0, "first-session CE LTP must be captured"
