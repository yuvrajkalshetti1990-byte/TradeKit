"""LIVE-13 P0 — exit gating must never trap an open position.

Two fixes under test:
  P0-1  EXIT readiness is minimal (transmit-only): an exit is NOT blocked by
        entry-grade conditions (stale market data, day-open, risk, in-flight, ...).
  P0-2  submit_live_order is intent-aware: EXIT is exempt from the concurrency /
        in-flight gate, but the DUPLICATE guard still suppresses a re-sent exit.

ENTRY behavior is asserted UNCHANGED. Offline; no real broker call; no mutation.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import live_execution_service as ex
from app.services import live_lifecycle_runtime as rt
from app.services import live_readiness as rd
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl
from app.adapters import zerodha_live_adapter as zla


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live13.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    # Safe risk limits so the runtime risk gate passes for ENTRY submits.
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    # Isolate the risk-config store so dev-machine config can't shadow env.
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(rt.RUNTIME_ENABLED_VAR, raising=False)
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    # Operator authorization on (precondition; the dedicated off-path is tested elsewhere).
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


async def _seed(*, oid, status, symbol="NIFTY2660923300CE", side="BUY", corr=None, boid="B1"):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": oid, "status": "CREATED", "execution_broker": "ZERODHA",
        "execution_account_id": "acct1", "broker_symbol": symbol,
        "broker_order_id": boid, "order_side": side, "transaction_type": side,
        "correlation_id": corr, "requested_qty": 65,
    })
    if status != "CREATED":
        await lm.update_live_order_status(oid, status, enforce_transition=False)


class _RecAdapter:
    def __init__(self): self.calls = []
    async def place_order(self, request): self.calls.append(("place", request)); return {"brokerOrderId": "Z1"}
    async def cancel_order(self, boid): self.calls.append(("cancel", boid)); return {"cancelled": True}


_ENTRY = {"broker_symbol": "NIFTY2660923300CE", "side": "BUY", "qty": 65,
          "product": "MIS", "order_type": "LIMIT", "limit_price": 70.0, "intent": "ENTRY"}
_EXIT = dict(_ENTRY, intent="EXIT")


def _open_send_gates(monkeypatch):
    """Open the hard send gates so a submit can reach the in-flight/duplicate gates."""
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)


# ════════════ P0-1 — EXIT readiness is transmit-minimal ════════════

def _exit_transmit_ready(monkeypatch):
    """All four transmit conditions satisfied (kill switch / capability / arm / session)."""
    ks.disengage_kill_switch(operator="op", reason="test")
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)


@pytest.mark.asyncio
async def test_exit_readiness_ignores_entry_grade_conditions(db_ready, monkeypatch):
    """Session expiry scenario, inverted: broker session VALID + send gates open, but
    every entry-grade condition is red. Entry is NO-GO; EXIT is still ready (an open
    position must be closable)."""
    _exit_transmit_ready(monkeypatch)
    kwargs = dict(
        token_valid=True, broker_session_ready=True,            # session OK → can transmit
        market_data_fresh=False, day_open_ok=False,             # entry-grade red
        static_ipv4_ok=False, broker_validation_recent=False,
        risk_limits_configured=False, recon_loop_healthy_or_off=False, poller_healthy=False,
        daily_mtm_limit_configured=False, max_lots_per_order_configured=False,
        max_open_live_orders_configured=False, daily_loss_limit_configured=False,
        instrument_master_ready=False)
    entry = await rd.evaluate_live_readiness(**kwargs)
    exit_v = await rd.evaluate_exit_readiness(**kwargs)
    assert entry["liveReady"] is False          # entry blocked by entry-grade conditions
    assert exit_v["exitReady"] is True          # exit unaffected — only transmit matters
    assert exit_v["blockers"] == []


@pytest.mark.asyncio
async def test_exit_readiness_requires_broker_session(db_ready, monkeypatch):
    """If the broker session is genuinely down the order cannot transmit → exit NOT
    ready, with the session-specific blocker (never a market-data/day-open blocker)."""
    _exit_transmit_ready(monkeypatch)
    exit_v = await rd.evaluate_exit_readiness(
        token_valid=False, broker_session_ready=False,
        market_data_fresh=True, day_open_ok=True)
    assert exit_v["exitReady"] is False
    assert "EXIT_BROKER_SESSION_INVALID" in exit_v["blockers"]


@pytest.mark.asyncio
async def test_exit_readiness_fail_closed_on_empty_evidence(db_ready, monkeypatch):
    """Hardening: if readiness evidence is empty/unknown (e.g. a transient source
    error), EXIT readiness must FAIL CLOSED — every transmit condition blocks, never
    silently opens."""
    async def _empty(**k):
        return {"liveReady": False, "blockers": [], "evidence": {}}
    monkeypatch.setattr(rd, "evaluate_live_readiness", _empty)
    v = await rd.evaluate_exit_readiness()
    assert v["exitReady"] is False
    for b in ("EXIT_SEND_GATE_BLOCKED", "EXIT_AUTHORIZATION_DISABLED",
              "EXIT_NOT_ARMED", "EXIT_BROKER_SESSION_INVALID"):
        assert b in v["blockers"]


@pytest.mark.asyncio
async def test_exit_readiness_requires_send_gates(db_ready, monkeypatch):
    """Kill switch engaged (send gate shut) → exit not ready even with a valid session."""
    # kill switch left engaged (default-safe); arm/capability on.
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    exit_v = await rd.evaluate_exit_readiness(token_valid=True, broker_session_ready=True)
    assert exit_v["exitReady"] is False
    assert "EXIT_SEND_GATE_BLOCKED" in exit_v["blockers"]


# ════════════ P0-2 — submit_live_order intent-aware concurrency ════════════

@pytest.mark.asyncio
async def test_exit_not_blocked_by_in_flight_order(db_ready, monkeypatch):
    """An EXIT must transmit even while another (unrelated) order is in-flight — the
    concurrency/in-flight gate is exempt for exits (no SUBMIT_GATE). The in-flight
    order is on a DIFFERENT instrument so this isolates the concurrency gate from the
    same-instrument duplicate guard (covered separately)."""
    _open_send_gates(monkeypatch)
    # 2026-07-14 P0 — an EXIT now requires proof this system opened the position
    # (phantom-exit guard). Seed the real short entry the exit is closing; the
    # gate-exemption contract under test is unchanged.
    await _seed(oid="ENT-SHORT", status="FILLED", symbol="NIFTY2660923300CE",
                side="SELL", boid="BENT1")
    await _seed(oid="IF1", status="ACKNOWLEDGED", symbol="NIFTY2660923500PE")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_EXIT, correlation_id="exit-c1", send_adapter=a)
    assert r["sent"] is True and not str(r["reason"]).startswith("SUBMIT_GATE")
    assert a.calls and a.calls[0][0] == "place"            # reached the broker adapter


@pytest.mark.asyncio
async def test_entry_no_longer_blocked_by_clean_active_order(db_ready, monkeypatch):
    """SUPERSEDED: a clean-active order on ANOTHER instrument no longer blocks an ENTRY.

    It used to, and that is what stopped sibling strikes entering at market open
    (prod 2026-09-02: S2's own ACKNOWLEDGED 23800 legs refused S3 and S4). A sibling
    strike is a different instrument, hence the different symbol here; a clean-active
    order on the SAME instrument is still stopped by live_duplicate_guard.

    Ambiguity still blocks too — see the test below.
    """
    _open_send_gates(monkeypatch)
    await _seed(oid="IF2", status="ACKNOWLEDGED", symbol="NIFTY2660923350CE")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_ENTRY, correlation_id="entry-c1", send_adapter=a)
    assert r["sent"] is True, r
    assert a.calls and a.calls[0][0] == "place"


@pytest.mark.asyncio
async def test_entry_still_blocked_by_ambiguous_order(db_ready, monkeypatch):
    """An UNKNOWN order still blocks a new ENTRY at the submit gate."""
    _open_send_gates(monkeypatch)
    await _seed(oid="IF3", status="UNKNOWN")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_ENTRY, correlation_id="entry-c2", send_adapter=a)
    assert r["sent"] is False and str(r["reason"]).startswith("SUBMIT_GATE") and a.calls == []


@pytest.mark.asyncio
async def test_duplicate_exit_suppressed(db_ready, monkeypatch):
    """The duplicate guard still applies to EXIT — a re-sent identical exit is
    suppressed (we must not double-exit a position)."""
    _open_send_gates(monkeypatch)
    # 2026-07-14 P0 — an EXIT now requires proof this system opened the position
    # (phantom-exit guard). Seed the real short entry the exit is closing; the
    # gate-exemption contract under test is unchanged.
    await _seed(oid="ENT-SHORT", status="FILLED", symbol="NIFTY2660923300CE",
                side="SELL", boid="BENT1")
    await _seed(oid="EXD1", status="FILLED", corr="exit-dup", symbol="OTHER")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_EXIT, correlation_id="exit-dup", send_adapter=a)
    assert r["sent"] is False and str(r["reason"]).startswith("DUPLICATE") and a.calls == []


@pytest.mark.asyncio
async def test_entry_unchanged_clean_send(db_ready, monkeypatch):
    """ENTRY baseline UNCHANGED: a clean entry (no in-flight, within risk) still sends."""
    _open_send_gates(monkeypatch)
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_ENTRY, correlation_id="entry-fresh", send_adapter=a)
    assert r["sent"] is True and a.calls and a.calls[0][0] == "place"
