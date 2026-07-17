"""2026-07-17 S3 root-cause fix — the orchestrator auto-prep stand-down decision must
keep LIVE exits transmittable while a position is open (capability/arm stay ARMED on a
soft not-ready tick), so a mid-session SL/target/corrective exit is never trapped. A hard
failure still fully stands down (kill switch). Pure decision → exhaustive table test.
"""
from app.services.execution_orchestrator import _standdown_decision


def test_technical_ready_arms():
    assert _standdown_decision(technical_ready=True, has_blocking_failure=False,
                               has_open_position=False) == "ARM"
    # ready wins regardless of the other flags
    assert _standdown_decision(technical_ready=True, has_blocking_failure=True,
                               has_open_position=True) == "ARM"


def test_hard_failure_full_standdown_even_with_open_position():
    # A genuine broker/session failure blocks exits too, correctly — transmit is unsafe.
    assert _standdown_decision(technical_ready=False, has_blocking_failure=True,
                               has_open_position=True) == "STANDDOWN_KILL"
    assert _standdown_decision(technical_ready=False, has_blocking_failure=True,
                               has_open_position=False) == "STANDDOWN_KILL"


def test_soft_not_ready_with_open_position_defers_to_keep_exits_armed():
    # THE root-cause fix: soft not-ready + open position → keep capability/arm ARMED.
    assert _standdown_decision(technical_ready=False, has_blocking_failure=False,
                               has_open_position=True) == "DEFER_OPEN_POSITION"


def test_soft_not_ready_no_position_stands_down():
    assert _standdown_decision(technical_ready=False, has_blocking_failure=False,
                               has_open_position=False) == "STANDDOWN_SOFT"


def test_invariant_soft_open_position_never_full_standdown():
    # The exit-transmittable invariant: with an open position and only a soft condition,
    # the decision must NEVER be a stand-down that disarms exits.
    d = _standdown_decision(technical_ready=False, has_blocking_failure=False,
                            has_open_position=True)
    assert d not in ("STANDDOWN_KILL", "STANDDOWN_SOFT")
