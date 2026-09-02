"""Local LIVE runtime completion — guarded Zerodha send boundary, scheduled
read-only reconciliation loop, broker-fill P&L, StrategyRunner LIVE readiness
gate. All offline; no real broker call; no mutation.
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest
import pytest_asyncio

from app.services import live_execution_service as ex
from app.services import live_lifecycle_runtime as rt
from app.services import live_fill_pnl as pnl
from app.services import live_readiness as rd
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl
from app.adapters import zerodha_live_adapter as zla

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ex.db")
    await dbase.init_db()
    # LIVE-7C: seed a fresh CLEAN reconciliation verdict so the hardened submit
    # gate allows; these tests exercise the OTHER gates (duplicate/shape/send).
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    # LIVE-9A: safe risk limits so the runtime risk gate passes for ENTRY submits.
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(rt.RUNTIME_ENABLED_VAR, raising=False)
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    # LIVE-11B — these tests exercise the gates AFTER capability. Operator capability
    # is enabled here as a precondition so each test reaches the gate under test; the
    # dedicated operator-capability-disabled block is covered by its own test below.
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


_GOOD_ORDER = {"broker_symbol": "NIFTY2660923300CE", "side": "BUY", "qty": 65,
               "product": "MIS", "order_type": "LIMIT", "limit_price": 70.0}


# ════════════ Phase 1 — guarded Zerodha send boundary ════════════

@pytest.mark.asyncio
async def test_kill_switch_blocks_submit_before_send(db_ready):
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"].startswith("KILL_SWITCH") and a.calls == []


@pytest.mark.asyncio
async def test_capability_gate_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    # live_send_allowed stays False (capability constant False)
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"] == "LIVE_SEND_CAPABILITY_DISABLED" and a.calls == []


@pytest.mark.asyncio
async def test_operator_capability_disabled_blocks_before_send(db_ready, monkeypatch):
    # LIVE-11B — operator capability OFF blocks immediately after the kill switch,
    # before the live-env/backstop capability gate and before any send.
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)  # backstop "open" in mock
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: False)
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"] == "LIVE_CAPABILITY_NOT_ENABLED" and a.calls == []


@pytest.mark.asyncio
async def test_rate_limit_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    rl.configure_rate_limit("ZERODHA", capacity=1, refill_rate=0.001)
    rl.get_rate_limiter("ZERODHA").allow()  # drain
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"] == "RATE_LIMITED" and a.calls == []


@pytest.mark.asyncio
async def test_clean_active_order_does_not_block_send(db_ready, monkeypatch):
    """SUPERSEDED: a clean-active order on ANOTHER instrument no longer blocks a send.

    It used to block, which made concurrent straddles impossible (prod 2026-09-02:
    S2's own ACKNOWLEDGED 23800 legs refused S3's 23850 entry). A sibling strike is a
    DIFFERENT instrument, which is why this seeds a different symbol.

    Two protections deliberately remain and are covered below:
      * same instrument       -> live_duplicate_guard (DUPLICATE_ACTIVE_INSTRUMENT)
      * ambiguous (UNKNOWN)   -> submit gate
    """
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    await _seed(oid="IF1", status="ACKNOWLEDGED", symbol="NIFTY2660923350CE")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is True, r
    assert a.calls and a.calls[0][0] == "place"


@pytest.mark.asyncio
async def test_clean_active_order_on_SAME_instrument_still_blocks(db_ready, monkeypatch):
    """Relaxing concurrency must not open the door to double-sending one leg."""
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    await _seed(oid="IF1", status="ACKNOWLEDGED")   # same symbol as _GOOD_ORDER
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"].startswith("DUPLICATE") and a.calls == []


@pytest.mark.asyncio
async def test_unknown_order_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    await _seed(oid="UN1", status="UNKNOWN")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and "UNKNOWN" in r["reason"] and a.calls == []


@pytest.mark.asyncio
async def test_duplicate_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    await _seed(oid="D1", status="FILLED", corr="dupc", symbol="OTHER")
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="dupc", send_adapter=a)
    assert r["sent"] is False and r["reason"].startswith("DUPLICATE") and a.calls == []


@pytest.mark.asyncio
async def test_bad_shape_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    a = _RecAdapter()
    bad = dict(_GOOD_ORDER, qty=0)
    r = await ex.submit_live_order(order=bad, correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and r["reason"].startswith("ORDER_SHAPE") and a.calls == []


@pytest.mark.asyncio
async def test_missing_correlation_blocks_before_send(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="", send_adapter=a)
    assert r["sent"] is False and r["reason"] == "MISSING_CORRELATION_ID" and a.calls == []


@pytest.mark.asyncio
async def test_all_gates_pass_reaches_send_adapter_only(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    a = _RecAdapter()
    r = await ex.submit_live_order(order=_GOOD_ORDER, correlation_id="fresh", send_adapter=a)
    assert r["sent"] is True and a.calls and a.calls[0][0] == "place"


@pytest.mark.asyncio
async def test_cancel_blocked_by_kill_switch(db_ready):
    a = _RecAdapter()
    r = await ex.cancel_live_order(broker_order_id="B1", send_adapter=a)
    assert r["sent"] is False and r["reason"].startswith("KILL_SWITCH") and a.calls == []


# ════════════ Phase 2 — scheduled read-only reconciliation loop ════════════

@pytest.mark.asyncio
async def test_loop_disabled_by_default(db_ready):
    r = await rt.reconciliation_loop(max_iterations=3)
    assert r["started"] is False and r["iterations"] == 0


@pytest.mark.asyncio
async def test_loop_clean_db_no_broker_call(db_ready, monkeypatch):
    monkeypatch.setenv(rt.RUNTIME_ENABLED_VAR, "true")
    called = []
    monkeypatch.setattr("app.services.live_order_sync.sync_order_status_from_broker",
                        lambda *a, **k: called.append(1))
    r = await rt.reconciliation_loop(interval_s=1.0, max_iterations=3)
    assert r["started"] is True and r["iterations"] == 3 and called == []


@pytest.mark.asyncio
async def test_loop_active_order_triggers_readonly_recon(db_ready, monkeypatch):
    monkeypatch.setenv(rt.RUNTIME_ENABLED_VAR, "true")
    await _seed(oid="A1", status="ACKNOWLEDGED", boid="BORD1")
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))
    calls = []

    async def _sync(lid, *, api_key, access_token, http_get=None):
        calls.append(lid)
        return {"result": "NO_CHANGE", "status": "ACKNOWLEDGED"}

    monkeypatch.setattr("app.services.live_order_sync.sync_order_status_from_broker", _sync)
    r = await rt.reconciliation_loop(interval_s=1.0, max_iterations=1)
    assert r["iterations"] == 1 and calls == ["A1"]


@pytest.mark.asyncio
async def test_loop_repeated_ticks_no_duplicate_events(db_ready, monkeypatch):
    monkeypatch.setenv(rt.RUNTIME_ENABLED_VAR, "true")
    import db.live_models as lm
    before = len(await lm.get_live_order_events())
    await rt.reconciliation_loop(interval_s=1.0, max_iterations=3)
    after = len(await lm.get_live_order_events())
    assert before == after


@pytest.mark.asyncio
async def test_loop_shutdown_cancels_cleanly(db_ready, monkeypatch):
    monkeypatch.setenv(rt.RUNTIME_ENABLED_VAR, "true")
    stop = asyncio.Event()
    task = asyncio.create_task(rt.reconciliation_loop(interval_s=30.0, stop_event=stop))
    await asyncio.sleep(0.05)
    stop.set()
    r = await asyncio.wait_for(task, timeout=2.0)
    assert r["started"] is True


# ════════════ Phase 3 — broker-fill P&L ════════════

def test_dedupe_by_broker_trade_id():
    fills = [{"broker_trade_id": "T1", "fill_qty": 20, "fill_price": 100.0},
             {"broker_trade_id": "T1", "fill_qty": 20, "fill_price": 100.0},  # dup
             {"broker_trade_id": "T2", "fill_qty": 45, "fill_price": 101.0}]
    agg = pnl.aggregate_fills(fills)
    assert agg["qty"] == 65 and agg["count"] == 2


def test_derive_status():
    assert pnl.derive_status(65, 0) == pnl.STATUS_ACKNOWLEDGED
    assert pnl.derive_status(65, 20) == pnl.STATUS_PARTIALLY_FILLED
    assert pnl.derive_status(65, 65) == pnl.STATUS_FILLED


def test_gross_pnl_long_and_short():
    entry = [{"broker_trade_id": "E", "fill_qty": 65, "fill_price": 100.0}]
    exit_ = [{"broker_trade_id": "X", "fill_qty": 65, "fill_price": 110.0}]
    long_pnl = pnl.compute_gross_pnl(entry, exit_, entry_side="BUY")
    assert long_pnl["gross_pnl"] == round((110 - 100) * 65, 2)
    short_pnl = pnl.compute_gross_pnl(entry, exit_, entry_side="SELL")
    assert short_pnl["gross_pnl"] == round((100 - 110) * 65, 2)


def test_duplicate_fill_no_double_count():
    entry = [{"broker_trade_id": "E", "fill_qty": 65, "fill_price": 100.0}]
    exit_ = [{"broker_trade_id": "X", "fill_qty": 65, "fill_price": 110.0},
             {"broker_trade_id": "X", "fill_qty": 65, "fill_price": 110.0}]  # dup
    r = pnl.compute_gross_pnl(entry, exit_, entry_side="BUY")
    assert r["matched_qty"] == 65 and r["gross_pnl"] == round(10 * 65, 2)


def test_partial_then_complete_avg():
    fills = [{"broker_trade_id": "F1", "fill_qty": 20, "fill_price": 100.0},
             {"broker_trade_id": "F2", "fill_qty": 45, "fill_price": 109.0}]
    agg = pnl.aggregate_fills(fills)
    assert agg["qty"] == 65
    assert agg["avg_price"] == round((20 * 100 + 45 * 109) / 65, 4)


@pytest.mark.asyncio
async def test_ack_only_no_fill(db_ready):
    await _seed(oid="ACK1", status="ACKNOWLEDGED")
    s = await pnl.live_order_fill_summary("ACK1")
    assert s["filled_qty"] == 0 and s["status"] == pnl.STATUS_ACKNOWLEDGED


@pytest.mark.asyncio
async def test_partial_summary_and_restart_recovery_from_fills(db_ready):
    import db.live_models as lm
    await _seed(oid="P1", status="ACKNOWLEDGED")
    await lm.insert_broker_fill({"live_order_id": "P1", "broker_order_id": "B1",
                                 "broker_trade_id": "TT1", "fill_qty": 20,
                                 "fill_price": 100.0, "fill_time": "t1", "source": "BROKER"})
    s = await pnl.live_order_fill_summary("P1")
    assert s["filled_qty"] == 20 and s["pending_qty"] == 45
    assert s["status"] == pnl.STATUS_PARTIALLY_FILLED
    # "restart": re-read derives the same from broker_fills (source of truth)
    s2 = await pnl.live_order_fill_summary("P1")
    assert s2 == s


@pytest.mark.asyncio
async def test_entry_exit_gross_pnl_from_db(db_ready):
    import db.live_models as lm
    await _seed(oid="EN", status="FILLED", side="BUY")
    await _seed(oid="EX", status="FILLED", side="SELL", boid="B2")
    await lm.insert_broker_fill({"live_order_id": "EN", "broker_trade_id": "e1",
                                 "fill_qty": 65, "fill_price": 100.0, "source": "BROKER"})
    await lm.insert_broker_fill({"live_order_id": "EX", "broker_trade_id": "x1",
                                 "fill_qty": 65, "fill_price": 112.0, "source": "BROKER"})
    r = await pnl.live_trade_gross_pnl("EN", "EX", entry_side="BUY")
    assert r["gross_pnl"] == round(12 * 65, 2) and r["matched_qty"] == 65


# ════════════ Phase 4 — StrategyRunner LIVE readiness gate ════════════

@pytest.mark.asyncio
async def test_readiness_default_no_go(db_ready):
    r = await rd.evaluate_live_readiness()
    assert r["liveReady"] is False and r["strategyRunnerLiveAllowed"] is False
    # LIVE-12: capability is runtime (pipeline healthy here); the default-safe block
    # is the persisted arm state being disarmed.
    assert "EXECUTION_NOT_ARMED" in r["blockers"]


@pytest.mark.asyncio
async def test_readiness_unknown_order_blocks(db_ready):
    await _seed(oid="U9", status="UNKNOWN")
    r = await rd.evaluate_live_readiness()
    assert any("DB_UNKNOWN" in b for b in r["blockers"])


@pytest.mark.asyncio
async def test_readiness_stale_market_data_blocks(db_ready):
    r = await rd.evaluate_live_readiness(market_data_fresh=False)
    assert any("NOT_READY_marketDataFresh" in b for b in r["blockers"])


@pytest.mark.asyncio
async def test_readiness_missing_broker_validation_blocks(db_ready, monkeypatch):
    # LIVE-8C P2: broker_validation_recent now auto-sources from the registry session
    # (validate output). No valid+fresh session → it blocks (fail-closed).
    from app.services import broker_registry as _br
    monkeypatch.setattr(_br, "get_strategy_execution_session_status",
                        lambda: {"present": False, "connected": False, "tokenStatus": "MISSING",
                                 "lastValidatedAt": None, "validationStaleHours": None,
                                 "validationFresh": False, "clientId": None})
    r = await rd.evaluate_live_readiness(broker_validation_recent=None)
    assert any("brokerValidationRecent" in b for b in r["blockers"])


@pytest.mark.asyncio
async def test_readiness_all_clean_ready_in_mock_only(db_ready, monkeypatch):
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    ks.disengage_kill_switch(operator="yuvi", reason="mock-test")
    r = await rd.evaluate_live_readiness(
        token_valid=True, broker_session_ready=True, static_ipv4_ok=True,
        broker_validation_recent=True, market_data_fresh=True, day_open_ok=True,
        risk_limits_configured=True, recon_loop_healthy_or_off=True,
        poller_healthy=True, ui_live_approved=True,
        # granular risk-limit readiness (added in the final pass) must all be green
        daily_mtm_limit_configured=True, max_lots_per_order_configured=True,
        max_open_live_orders_configured=True, daily_loss_limit_configured=True,
        instrument_master_ready=True)
    assert r["liveReady"] is True and r["strategyRunnerLiveAllowed"] is True
    # but the REAL persisted arm state is unchanged outside the patch (prod stays disarmed)
    from app.services.live_execution_arm import load_arm_state
    assert load_arm_state()["armed"] is False


# ════════════ Cross-cutting safety ════════════

def test_capability_constant_remains_false():
    import importlib
    import app.adapters.zerodha_live_adapter as z
    importlib.reload(z)
    assert z.live_send_allowed() is False


def test_new_service_modules_no_raw_broker_mutation():
    """No module performs an actual broker HTTP call (the readiness module may
    NAME banned constants in its scan list — that's detection, not a call)."""
    for rel in ("app/services/live_execution_service.py",
                "app/services/live_lifecycle_runtime.py",
                "app/services/live_fill_pnl.py",
                "app/services/live_readiness.py"):
        src = (_BACKEND / rel).read_text()
        assert ".post(" not in src and ".delete(" not in src
        assert "httpx" not in src and "requests." not in src


def test_no_ltp_in_fill_pnl():
    """Fill P&L must not derive fills from a quote/LTP source."""
    src = (_BACKEND / "app/services/live_fill_pnl.py").read_text()
    assert "fetch_quotes" not in src and "fetch_option_ltp" not in src


def test_new_modules_not_imported_by_strategy_runner():
    src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    for mod in ("live_execution_service", "live_fill_pnl", "live_readiness",
                "live_lifecycle_runtime", "guarded_mutation"):
        assert mod not in src
