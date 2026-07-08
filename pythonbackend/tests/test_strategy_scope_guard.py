"""
P0 — Generic strategy-scope entry guard tests.

Proves the label-agnostic scope gate blocks any out-of-scope strategy entry for
BOTH directions, across the pure decision function AND the final _execute_entry
gate (which every entry path funnels through). No real DB / engine / broker.

Pass condition: SHORT=S3 only → S1/S2/S4/S5 SHORT cannot create a trade.
"""

from __future__ import annotations

import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.strategy import strategy_runner as sr
from app.strategy.strategy_runner import is_label_allowed_for_direction
from app.strategy.types import StrikeLabel

IST = ZoneInfo("Asia/Kolkata")


def _scope(**flags):
    base = dict(s1=False, s2=False, s3=False, s4=False, s5=False)
    base.update(flags)
    return types.SimpleNamespace(
        **base,
        is_in_scope=lambda lbl, _b=base: _b.get(lbl.lower(), False),
    )


def _config(short_scope, long_scope, short_restrict=True, long_restrict=True):
    return types.SimpleNamespace(
        index=types.SimpleNamespace(value="NIFTY"),
        short=types.SimpleNamespace(scope=short_scope, restrict_scope=short_restrict),
        long=types.SimpleNamespace(scope=long_scope, restrict_scope=long_restrict),
    )


# ── Pure decision matrix ─────────────────────────────────────────────────────
def test_short_scope_s3_only_blocks_others():
    cfg = _config(_scope(s3=True), _scope(s2=True, s4=True))
    allowed = {lbl: is_label_allowed_for_direction(lbl, False, cfg)[0]
               for lbl in ("S1", "S2", "S3", "S4", "S5")}
    assert allowed == {"S1": False, "S2": False, "S3": True, "S4": False, "S5": False}


def test_long_scope_s2_s4_only():
    cfg = _config(_scope(s3=True), _scope(s2=True, s4=True))
    allowed = {lbl: is_label_allowed_for_direction(lbl, True, cfg)[0]
               for lbl in ("S1", "S2", "S3", "S4", "S5")}
    assert allowed == {"S1": False, "S2": True, "S3": False, "S4": True, "S5": False}


def test_short_guard_does_not_read_long_scope_and_vice_versa():
    # SHORT=S3 only, LONG=S2/S4 only. Cross-checks must not leak.
    cfg = _config(_scope(s3=True), _scope(s2=True, s4=True))
    # S2 is in LONG scope but NOT short → SHORT S2 blocked
    assert is_label_allowed_for_direction("S2", False, cfg)[0] is False
    # S3 is in SHORT scope but NOT long → LONG S3 blocked
    assert is_label_allowed_for_direction("S3", True, cfg)[0] is False


def test_configured_scope_string():
    cfg = _config(_scope(s3=True), _scope(s2=True, s4=True))
    assert is_label_allowed_for_direction("S4", False, cfg)[1] == "S3"
    assert is_label_allowed_for_direction("S1", True, cfg)[1] == "S2,S4"


def test_restrict_scope_false_is_unrestricted():
    cfg = _config(_scope(s3=True), _scope(s2=True), short_restrict=False)
    allowed, scope = is_label_allowed_for_direction("S5", False, cfg)
    assert allowed is True and scope == "UNRESTRICTED"


# ── Integration: _execute_entry blocks out-of-scope before adapter/DB ─────────
class _RecordingAdapter:
    def __init__(self):
        self.calls = 0

    async def open_strategy_trade(self, **kw):
        self.calls += 1
        return types.SimpleNamespace(accepted=True, error_code=None, message=None)


def _mock_runner(monkeypatch, short_scope, label):
    # Cleanup PR 2: since Phase 7 the entry path consumes is_trading_session
    # from entry_coordinator's namespace — the old sr patch was a dead no-op
    # (the test passed only because it supplies fixed in-session timestamps).
    import app.strategy.entry_coordinator as _ec_mod
    monkeypatch.setattr(_ec_mod, "is_trading_session", lambda _t: True)
    adapter = _RecordingAdapter()
    strike = types.SimpleNamespace(
        close=120.0, ce_close=60.0, pe_close=60.0, ce_day_open=55.0, pe_day_open=55.0,
        day_open=110.0, indicators=types.SimpleNamespace(chop=50.0),
        lSig=0, lSigLong=0, ep=None, epLong=None, et=None, trig=None, hh=None,
        is_long=False, sl_safe=False, ll=None, cnt_long=0, cnt_short=0, current_trade_id=None,
    )
    runner = types.SimpleNamespace(
        _runtime_config_scope_valid=True,
        index_name="NIFTY",
        config=_config(short_scope, _scope(s2=True, s4=True)),
        strikes={label: strike},
        paper_execution_adapter=adapter,
        _calc_regime_str=lambda *a, **k: "TREND",
        _calc_mode_str=lambda *a, **k: "TREND",
        _calc_trade_type=lambda *a, **k: "Sell",
    )
    # _execute_entry now routes through the ExecutionService dispatch boundary;
    # in PAPER mode (default) it delegates straight to paper_execution_adapter.
    from app.services.execution_service import ExecutionService
    runner.execution_service = ExecutionService(runner)
    return runner, adapter, strike


@pytest.mark.asyncio
@pytest.mark.parametrize("label,expected_calls", [
    (StrikeLabel.S1, 0), (StrikeLabel.S2, 0), (StrikeLabel.S3, 1),
    (StrikeLabel.S4, 0), (StrikeLabel.S5, 0),
])
async def test_execute_entry_short_scope_s3_only(monkeypatch, label, expected_calls):
    runner, adapter, strike = _mock_runner(monkeypatch, _scope(s3=True), label)
    signal = types.SimpleNamespace(buy=False, sell=True, trig="SELL-V")
    now = datetime(2026, 6, 9, 10, 0, tzinfo=IST)

    await sr.StrategyRunner._execute_entry(runner, label, signal, sr.TradeSource.LIVE, now, None)

    assert adapter.calls == expected_calls
    if expected_calls == 0:
        # blocked: no strike-state mutation toward an active short
        assert strike.lSig == 0 and strike.ep is None and strike.cnt_short == 0
        assert strike.current_trade_id is None


@pytest.mark.asyncio
async def test_execute_entry_long_uses_long_scope(monkeypatch):
    # SHORT=S3 only, LONG=S2/S4 only. A LONG S3 entry must be blocked (S3 not in LONG).
    runner, adapter, strike = _mock_runner(monkeypatch, _scope(s3=True), StrikeLabel.S3)
    signal = types.SimpleNamespace(buy=True, sell=False, trig="BUY-V")
    now = datetime(2026, 6, 9, 10, 0, tzinfo=IST)
    await sr.StrategyRunner._execute_entry(runner, StrikeLabel.S3, signal, sr.TradeSource.LIVE, now, None)
    assert adapter.calls == 0 and strike.lSigLong == 0 and strike.cnt_long == 0


# ── Full direction-aware matrix via the pure gate (covers B/D and dynamic) ───
def _cfg(short_on, long_on):
    return _config(_scope(**{s.lower(): True for s in short_on}),
                   _scope(**{s.lower(): True for s in long_on}))


def _matrix(cfg, is_long):
    return {lbl: ("ALLOW" if is_label_allowed_for_direction(lbl, is_long, cfg)[0] else "BLOCK")
            for lbl in ("S1", "S2", "S3", "S4", "S5")}


def test_matrix_short_s3_only():
    assert _matrix(_cfg(["S3"], ["S2"]), False) == {
        "S1": "BLOCK", "S2": "BLOCK", "S3": "ALLOW", "S4": "BLOCK", "S5": "BLOCK"}


def test_matrix_short_s4_only():
    assert _matrix(_cfg(["S4"], ["S2"]), False) == {
        "S1": "BLOCK", "S2": "BLOCK", "S3": "BLOCK", "S4": "ALLOW", "S5": "BLOCK"}


def test_matrix_long_s2_only():
    assert _matrix(_cfg(["S3"], ["S2"]), True) == {
        "S1": "BLOCK", "S2": "ALLOW", "S3": "BLOCK", "S4": "BLOCK", "S5": "BLOCK"}


def test_matrix_long_s4_only():
    assert _matrix(_cfg(["S3"], ["S4"]), True) == {
        "S1": "BLOCK", "S2": "BLOCK", "S3": "BLOCK", "S4": "ALLOW", "S5": "BLOCK"}


def test_matrix_mixed_short_s3_long_s4():
    cfg = _cfg(["S3"], ["S4"])
    assert is_label_allowed_for_direction("S3", False, cfg)[0] is True   # S3 SHORT allow
    assert is_label_allowed_for_direction("S4", False, cfg)[0] is False  # S4 SHORT block
    assert is_label_allowed_for_direction("S4", True, cfg)[0] is True    # S4 LONG allow
    assert is_label_allowed_for_direction("S3", True, cfg)[0] is False   # S3 LONG block


def test_dynamic_config_change_short_s3_to_s4():
    # Pass condition: changing SHORT scope flips the allowed label set live.
    before = _cfg(["S3"], ["S2"])
    assert is_label_allowed_for_direction("S3", False, before)[0] is True
    assert is_label_allowed_for_direction("S4", False, before)[0] is False
    after = _cfg(["S1", "S2", "S4", "S5"], ["S2"])   # S3 removed, others added
    m = _matrix(after, False)
    assert m == {"S1": "ALLOW", "S2": "ALLOW", "S3": "BLOCK", "S4": "ALLOW", "S5": "ALLOW"}


@pytest.mark.asyncio
async def test_execute_entry_short_s4_only(monkeypatch):
    # SHORT=S4 only: S4 allowed, S3 blocked — proves no S3 hardcode.
    r4, a4, _ = _mock_runner(monkeypatch, _scope(s4=True), StrikeLabel.S4)
    sig = types.SimpleNamespace(buy=False, sell=True, trig="SELL-V")
    now = datetime(2026, 6, 9, 10, 0, tzinfo=IST)
    await sr.StrategyRunner._execute_entry(r4, StrikeLabel.S4, sig, sr.TradeSource.LIVE, now, None)
    assert a4.calls == 1
    r3, a3, s3 = _mock_runner(monkeypatch, _scope(s4=True), StrikeLabel.S3)
    await sr.StrategyRunner._execute_entry(r3, StrikeLabel.S3, sig, sr.TradeSource.LIVE, now, None)
    assert a3.calls == 0 and s3.lSig == 0 and s3.current_trade_id is None
