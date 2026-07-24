"""Project A2 — independent LONG/SHORT decision evaluation (verify-and-pin).

These regression tests PIN the existing (frozen) behavior that SHORT and LONG
entry decisions are evaluated independently, with the per-strike mutex
(lSig / lSigLong) as the ONLY cross-side coupling. They document the Project A
independence guarantee at the pure decision seam (`entry_engine`), so a future
change that accidentally couples the two sides (beyond the mutex) fails here.

Pure functions only — no runner, no engine, no runtime/execution/dispatch. A2
introduces no concurrent dispatch and no ordering change; this is verification.
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.strategy.entry_engine import can_enter_short, can_enter_long  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 7, 27, 9, 20, tzinfo=IST)


def _short(**over):
    """SHORT decision kwargs for a strike that is flat on BOTH sides."""
    k = dict(
        sell_cond=True, lSig=0, lSigLong=0, cnt_short=0, short_en=True,
        strike_en=True, max_short_trades=0, restrict_scope=True, scope_allowed=True,
        in_session=True, can_short_start=True, day_enabled=True, ignore_logic=False,
        forced_entry_used=False,
    )
    k.update(over)
    return can_enter_short(**k)


def _long(**over):
    """LONG decision kwargs for a strike that is flat on BOTH sides."""
    k = dict(
        close=110.0, ema=100.0, vwma=100.0, vwap=100.0, adx=25.0, adx_threshold=20.0,
        t_type="Buy CE", regime="TREND", lSig=0, lSigLong=0, cnt_long=0, long_en=True,
        strike_en=True, max_long_trades=0, restrict_scope=True, scope_allowed=True,
        use_strict_long=False, in_session=True, can_long_start=True, current_time=NOW,
        day_enabled=True, ignore_logic=False, forced_entry_used=False,
    )
    k.update(over)
    return can_enter_long(**k)


def test_short_entry_takes_no_long_config_and_couples_only_via_mutex():
    """SHORT eligibility has NO long-config parameters (start/ignore/days/thresholds
    are absent from its signature). Its only cross-side input is lSigLong — the
    per-strike mutex. Prove: flat strike allows; long active on the SAME strike
    (lSigLong != 0) blocks; long active elsewhere (this strike's lSigLong == 0)
    allows — i.e. cross-strike independence."""
    assert _short() == (True, "short_entry_allowed")
    assert _short(lSigLong=2) == (False, "long_active_blocks_short")
    assert _short(lSigLong=0) == (True, "short_entry_allowed")


def test_long_entry_takes_no_short_config_and_couples_only_via_mutex():
    """Symmetric to the SHORT case: LONG couples to SHORT only through lSig."""
    assert _long() == (True, "long_entry_allowed")
    assert _long(lSig=-1) == (False, "short_active_blocks_long")
    assert _long(lSig=0) == (True, "long_entry_allowed")


def test_per_side_gates_are_independent():
    """Each side's own gates (day, session start, counters, ignore_logic) affect
    ONLY that side. Disabling SHORT's day gate blocks SHORT while an otherwise-
    identical LONG decision is unaffected; SHORT ignore-logic first-entry bypasses
    the sell signal for SHORT only."""
    # SHORT day gate is short-only.
    assert _short(day_enabled=False) == (False, "day_disabled")
    assert _long(day_enabled=True) == (True, "long_entry_allowed")
    # SHORT ignore_logic first entry bypasses the sell signal (forced), per side.
    assert _short(sell_cond=False, ignore_logic=True) == (True, "short_entry_ignore_logic")
    # Once the one-shot forced flag is consumed, SHORT falls back to needing a signal.
    assert _short(sell_cond=False, ignore_logic=True, forced_entry_used=True) == (
        False, "no_sell_signal"
    )


def test_max_trades_counters_are_per_side():
    """cnt_short/max_short_trades gate SHORT only; cnt_long/max_long_trades gate
    LONG only — the counters never cross sides."""
    assert _short(cnt_short=1, max_short_trades=1)[0] is False
    assert _long(cnt_long=1, max_long_trades=1)[0] is False
    # A SHORT at its short-max does not affect a LONG that is under its long-max.
    assert _long(cnt_long=0, max_long_trades=1) == (True, "long_entry_allowed")
