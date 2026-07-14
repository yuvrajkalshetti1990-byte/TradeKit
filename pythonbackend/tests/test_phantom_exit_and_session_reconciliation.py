"""
2026-07-14 P0 regression suite — the incident, encoded.

Two independent failures put real, unwanted BUY orders in a live Zerodha account and
made every LIVE strategy entry impossible:

  RC-1  No CLEAN reconciliation verdict is ever recorded → the fail-closed submit gate
        rejects EVERY live entry (SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING). The
        09:15:40 market-open entry was rejected on both legs despite a valid token,
        live ticks and correct timing.
  RC-2  The exit path bypasses that gate by design (a real position must always be
        closable) — but nothing verified the position EXISTED. Rehydrated phantom state
        fired the 14:30 time-exit and sent real BUY CE+PE to the broker for a position
        that was never opened (trade_id empty, zero trade rows).

These tests fail on the pre-fix code and pass after. Do not delete or weaken them.
"""

import asyncio
from typing import Any

import pytest

from app.services import live_lifecycle_runtime as llr


# ── RC-2: exit_position_proof — the phantom-exit guard ───────────────────────

def _orders(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    base = {"broker_symbol": "NIFTY2671424050CE", "execution_broker": "ZERODHA",
            "order_side": "SELL", "status": "FILLED"}
    return [{**base, **r} for r in rows]


def _fills(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    base = {"broker_symbol": "NIFTY2671424050CE", "broker": "ZERODHA",
            "side": "SELL", "fill_qty": 65}
    return [{**base, **r} for r in rows]


def _patch_db(monkeypatch, orders: list, fills: list) -> None:
    async def _o() -> list:
        return orders

    async def _f() -> list:
        return fills

    monkeypatch.setattr("db.live_models.get_current_session_live_orders", _o)
    monkeypatch.setattr("db.live_models.get_current_session_broker_fills", _f)


def test_exit_refused_when_no_entry_this_session(monkeypatch):
    """THE 2026-07-14 CASE. Entries were all blocked → zero entry orders exist → a BUY
    exit is a phantom and must be refused. Pre-fix this sent real BUY orders."""
    _patch_db(monkeypatch, [], [])
    proof = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="BUY"))
    assert proof["ok"] is False
    assert proof["reason"] == "NO_ENTRY_THIS_SESSION"


def test_exit_allowed_when_short_entry_filled(monkeypatch):
    """A genuine short (SELL filled) must ALWAYS be closable by a BUY exit."""
    _patch_db(monkeypatch, _orders({}), _fills({}))
    proof = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="BUY"))
    assert proof["ok"] is True
    assert proof["detail"]["openQty"] == 65


def test_exit_allowed_when_entry_still_in_flight(monkeypatch):
    """Fill/ack lag must never trap a real position: an entry order in ANY non-dead
    state permits the exit, even with no fill recorded yet."""
    for status in ("SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "UNKNOWN"):
        _patch_db(monkeypatch, _orders({"status": status}), [])
        proof = asyncio.run(llr.exit_position_proof(
            broker_symbol="NIFTY2671424050CE", side="BUY"))
        assert proof["ok"] is True, status


def test_rejected_entry_order_proves_nothing(monkeypatch):
    """An entry that was REJECTED never reached the market — it cannot authorise an exit."""
    _patch_db(monkeypatch, _orders({"status": "REJECTED"}), [])
    proof = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="BUY"))
    assert proof["ok"] is False
    assert proof["reason"] == "NO_ENTRY_THIS_SESSION"


def test_exit_refused_when_already_flat(monkeypatch):
    """Sold 65 then bought 65 back → flat. A second BUY exit would OPEN a long."""
    _patch_db(monkeypatch, _orders({}, {"order_side": "BUY"}),
              _fills({}, {"side": "BUY"}))
    proof = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="BUY"))
    assert proof["ok"] is False
    assert proof["reason"] == "ALREADY_FLAT"
    assert proof["detail"]["openQty"] == 0


def test_long_exit_mirrors_short(monkeypatch):
    """A SELL exit closes a LONG (BUY entry) — and is refused when no long exists."""
    _patch_db(monkeypatch, _orders({"order_side": "BUY"}), _fills({"side": "BUY"}))
    ok = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="SELL"))
    assert ok["ok"] is True

    _patch_db(monkeypatch, [], [])
    phantom = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="SELL"))
    assert phantom["ok"] is False


def test_other_symbol_never_authorises_this_exit(monkeypatch):
    """A short on the PE leg must not authorise an exit on the CE leg."""
    _patch_db(monkeypatch, _orders({"broker_symbol": "NIFTY2671424050PE"}),
              _fills({"broker_symbol": "NIFTY2671424050PE"}))
    proof = asyncio.run(llr.exit_position_proof(
        broker_symbol="NIFTY2671424050CE", side="BUY"))
    assert proof["ok"] is False
    assert proof["reason"] == "NO_ENTRY_THIS_SESSION"


# ── RC-1: session reconciliation — the entry unblocker ───────────────────────

def test_disabled_runtime_recon_never_fabricates_clean(monkeypatch):
    """Fail-closed: with the runtime flag off we must NOT record CLEAN — and must say
    plainly that every LIVE entry will be rejected."""
    async def _no_state(*a, **k):
        return None

    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state",
                        _no_state)
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: False)
    res = asyncio.run(llr.ensure_session_reconciliation_clean())
    assert res["clean"] is False
    assert res["ran"] is False
    assert "LIVE_LIFECYCLE_RUNTIME_ENABLED" in res["reason"]


def test_already_clean_this_session_is_a_noop(monkeypatch):
    async def _clean(*a, **k):
        return {"status": "CLEAN", "checked_at": "now"}

    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state",
                        _clean)
    monkeypatch.setattr("app.adapters.live_reconciliation._recon_is_same_ist_session",
                        lambda _ts: True)
    ran = {"n": 0}
    monkeypatch.setattr(llr, "run_position_reconciliation",
                        lambda **k: ran.__setitem__("n", ran["n"] + 1))
    res = asyncio.run(llr.ensure_session_reconciliation_clean())
    assert res["clean"] is True and res["ran"] is False
    assert ran["n"] == 0, "must not re-run a broker reconciliation needlessly"


def test_clean_recorded_when_broker_and_db_agree(monkeypatch):
    """The fix: a successful read-only reconciliation records CLEAN → entries unblock."""
    async def _no_state(*a, **k):
        return None

    async def _recon(**k):
        return {"ok": True, "blocked": False, "overallStatus": "CLEAN",
                "blockingReasons": []}

    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state",
                        _no_state)
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)
    res = asyncio.run(llr.ensure_session_reconciliation_clean())
    assert res["clean"] is True and res["ran"] is True


def test_mismatch_leaves_block_in_place(monkeypatch):
    """A real orphan/mismatch must NOT be cleared — the block holds, with reasons."""
    async def _no_state(*a, **k):
        return None

    async def _recon(**k):
        return {"ok": True, "blocked": True,
                "overallStatus": "RECONCILIATION_REQUIRED",
                "blockingReasons": ["POSITION_LOCAL_ORPHAN"]}

    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state",
                        _no_state)
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)
    res = asyncio.run(llr.ensure_session_reconciliation_clean())
    assert res["clean"] is False
    assert res["blockingReasons"] == ["POSITION_LOCAL_ORPHAN"]


def test_broker_fetch_error_fails_closed(monkeypatch):
    async def _no_state(*a, **k):
        return None

    async def _boom(**k):
        raise RuntimeError("kite down")

    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state",
                        _no_state)
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(llr, "run_position_reconciliation", _boom)
    res = asyncio.run(llr.ensure_session_reconciliation_clean())
    assert res["clean"] is False
    assert res["reason"].startswith("ERROR:")


# ── RC-2 at the execution boundary: the send adapter must never be reached ───

class _SpyAdapter:
    """Records any broker send. On 2026-07-14 this is what fired for real."""

    def __init__(self):
        self.sent: list[dict[str, Any]] = []

    async def place_order(self, order):
        self.sent.append(order)
        return {"status": "ACK", "broker_order_id": "SPY-1"}


def _open_all_gates(monkeypatch):
    monkeypatch.setattr("app.adapters.live_kill_switch.assert_broker_mutation_allowed",
                        lambda action: None)
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled",
                        lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_live_adapter.live_send_allowed",
                        lambda: True)

    class _Limiter:
        def allow(self):
            return True

    monkeypatch.setattr("app.adapters.broker_rate_limit.get_rate_limiter",
                        lambda broker: _Limiter())

    async def _no_dupe(**kwargs):
        return None

    monkeypatch.setattr(
        "app.adapters.live_duplicate_guard.assert_no_duplicate_live_order", _no_dupe)

    # Persistence is not under test here — these tests assert exactly one thing:
    # was the BROKER called? (On 2026-07-14 it was, for a position that never existed.)
    async def _persisted(*a, **k):
        return {"live_order_id": "spy", "status": "ACKNOWLEDGED"}

    monkeypatch.setattr(
        "app.services.live_execution_service._persist_place_result", _persisted)


def test_boundary_refuses_phantom_exit_and_never_calls_broker(monkeypatch):
    """END-TO-END 2026-07-14 REPRODUCTION: the runner asks to EXIT S3 (BUY CE) at 14:30
    with no entry ever filled. Every other gate is open (exits bypass them by design).
    Pre-fix this reached the adapter and put a real long straddle in the account."""
    from app.services.live_execution_service import submit_live_order

    _open_all_gates(monkeypatch)
    _patch_db(monkeypatch, [], [])            # no entry orders, no fills — the phantom
    spy = _SpyAdapter()

    res = asyncio.run(submit_live_order(
        order={"intent": "EXIT", "side": "BUY", "broker_symbol": "NIFTY2671424050CE",
               "qty": 65, "order_type": "MARKET", "product": "NRML",
               "straddle_group_id": "g1", "lots": 1},
        correlation_id="SR_SHORT_EXIT_S3_2026-07-14 14:30:40_CE",
        send_adapter=spy))

    assert res["sent"] is False
    assert res["reason"].startswith("EXIT_NO_LIVE_POSITION")
    assert spy.sent == [], "the broker must NEVER be called for a phantom exit"


def test_boundary_still_flattens_a_real_position(monkeypatch):
    """The guard must not trap a genuine position: a filled SELL entry means the BUY
    exit reaches the adapter exactly as before."""
    from app.services.live_execution_service import submit_live_order

    _open_all_gates(monkeypatch)
    _patch_db(monkeypatch, _orders({}), _fills({}))   # real short exists
    spy = _SpyAdapter()

    res = asyncio.run(submit_live_order(
        order={"intent": "EXIT", "side": "BUY", "broker_symbol": "NIFTY2671424050CE",
               "qty": 65, "order_type": "MARKET", "product": "NRML",
               "straddle_group_id": "g1", "lots": 1},
        correlation_id="SR_SHORT_EXIT_S3_real_CE",
        send_adapter=spy))

    assert res["reason"] != "EXIT_NO_LIVE_POSITION:NO_ENTRY_THIS_SESSION"
    assert len(spy.sent) == 1, "a real position must still be closable"


def test_force_flatten_escape_hatch_bypasses_the_guard(monkeypatch):
    """Operator emergency squareoff of a broker-truth orphan is never blocked."""
    from app.services.live_execution_service import submit_live_order

    _open_all_gates(monkeypatch)
    _patch_db(monkeypatch, [], [])
    spy = _SpyAdapter()

    res = asyncio.run(submit_live_order(
        order={"intent": "EXIT", "side": "BUY", "broker_symbol": "NIFTY2671424050CE",
               "qty": 65, "order_type": "MARKET", "product": "NRML",
               "force_flatten": True, "straddle_group_id": "g1", "lots": 1},
        correlation_id="OPERATOR_FLATTEN_CE",
        send_adapter=spy))

    assert len(spy.sent) == 1
    assert res["reason"] != "EXIT_NO_LIVE_POSITION:NO_ENTRY_THIS_SESSION"


# ── Fix 3: stale-data self-halt is market-hours scoped ───────────────────────

def test_stale_data_halt_is_market_hours_scoped():
    """Post-close the feed legitimately stops; halting there caused the 59-halt /
    61-autostart loop that manufactured CRASH_RECOVERY on every boot."""
    import inspect
    from app.strategy.strategy_runner import StrategyRunner
    src = inspect.getsource(StrategyRunner._run_loop)
    assert "self._is_market_hours(now)" in src
    stale_line = next(l for l in src.splitlines()
                      if "ref_time and" in l)
    assert "_is_market_hours" in stale_line, (
        "the stale-data halt must be gated on market hours")


# ── RC-2 at the source: a rejected entry must not leave a phantom in the DB ───

def test_rejected_entry_persists_cleared_state(monkeypatch):
    """The phantom's SOURCE. When the adapter rejects an entry, the rolled-back strike
    state must be PERSISTED — otherwise a snapshot taken while the entry was in flight
    keeps lSig=-1 in strike_state, and the next CRASH_RECOVERY rehydrates a short that
    never existed (exactly what fired the 14:30 BUY orders on 2026-07-14)."""
    from datetime import datetime
    from types import SimpleNamespace

    from app.strategy.config import StrategyConfig
    from app.strategy.entry_coordinator import EntryCoordinator
    from app.strategy.strategy_runner import StrategyRunner
    from app.strategy.types import IndexType, StrikeLabel, TradeSource

    runner = StrategyRunner(StrategyConfig(index=IndexType.NIFTY))
    strike = runner.strikes[StrikeLabel.S3]
    strike.strike_price = 24050.0
    strike.ce_close, strike.pe_close, strike.close = 100.0, 100.0, 200.0

    class _RejectingExecution:
        async def execute_entry(self, **kwargs):
            return SimpleNamespace(accepted=False, error_code="LIVE_SEND_BLOCKED",
                                   message="SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING")

    monkeypatch.setattr(runner, "execution_service", _RejectingExecution(),
                        raising=False)

    saved: dict = {}

    async def _save(strike_price, state_dict, date_str=""):
        saved["price"] = strike_price
        saved["state"] = state_dict

    monkeypatch.setattr("db.models.save_strike_state", _save)

    signal = SimpleNamespace(buy=False, sell=True, trig="SELL-V")
    bar = SimpleNamespace(close=200.0, ema=0.0, vwma=0.0, vwap=0.0)
    # in-session timestamp (the hard execution guard drops entries outside 09:15-15:30)
    from app.strategy.utils import MARKET_TZ
    in_session = datetime(2026, 7, 14, 9, 15, 40, tzinfo=MARKET_TZ)

    asyncio.run(EntryCoordinator(runner)._execute_entry(
        label=StrikeLabel.S3, signal=signal, source=TradeSource.LIVE,
        current_time=in_session, bar=bar, is_forced_entry=True))

    # In-memory rollback
    assert strike.lSig == 0 and strike.ep is None
    # ...and it reached the DB, so no restart can rehydrate the phantom.
    assert saved, "rolled-back strike state was never persisted"
    assert saved["price"] == 24050.0
    assert saved["state"]["lSig"] == 0
    assert saved["state"]["ep"] is None
