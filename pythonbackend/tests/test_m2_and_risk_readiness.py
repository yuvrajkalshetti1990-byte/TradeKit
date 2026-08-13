"""Final LIVE-readiness pass: granular risk-limit readiness (P5), LIVE exit path
(P3), and M2 pre-validation tooling (P6). Offline; no broker call; no mutation.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

from app.services import live_readiness as rd
from app.services import m2_preflight as m2
from app.services.execution_service import ExecutionService
from app.adapters import zerodha_live_adapter as zla
from app.adapters import zerodha_resolver as zr
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl

# Same resolver fixture + shape as test_live7a_t2b_order_builder.py (no second
# mock contract): NIFTY CE+PE, strike 24000, expiry 2026-06-23.
FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_min.csv"


def _wire_resolver(monkeypatch):
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    if hasattr(zr, "_MASTER_CACHE"):
        zr._MASTER_CACHE.clear()


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "m2.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    return dbase


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    # Isolate the persisted risk-config store to an absent temp file so risk env
    # (set/cleared per test) is the authority — otherwise a developer-machine
    # data/live_risk_config.json (store > env) shadows the readiness assertions.
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


# ════════════ P5 — granular risk-limit readiness ════════════

@pytest.mark.asyncio
async def test_missing_risk_config_blocks(db_ready, monkeypatch):
    # Deterministic: ensure no risk env (other tests/the M2 proof may set it).
    for _v in ("LIVE_DAILY_MTM_LIMIT", "LIVE_DAILY_LOSS_LIMIT",
               "LIVE_MAX_LOTS_PER_ORDER", "LIVE_MAX_OPEN_LIVE_ORDERS"):
        monkeypatch.delenv(_v, raising=False)
    r = await rd.evaluate_live_readiness()
    assert r["liveReady"] is False
    for b in ("UNKNOWN_dailyMtmLimitConfigured", "UNKNOWN_maxLotsPerOrderConfigured",
              "UNKNOWN_maxOpenLiveOrdersConfigured", "UNKNOWN_dailyLossLimitConfigured"):
        assert b in r["blockers"]


@pytest.mark.asyncio
async def test_risk_false_blocks_not_ready(db_ready):
    r = await rd.evaluate_live_readiness(daily_mtm_limit_configured=False)
    assert "NOT_READY_dailyMtmLimitConfigured" in r["blockers"]


@pytest.mark.asyncio
async def test_risk_evidence_present(db_ready):
    r = await rd.evaluate_live_readiness(max_lots_per_order_configured=True)
    assert r["evidence"]["maxLotsPerOrderConfigured"] is True


@pytest.mark.asyncio
async def test_all_green_incl_risk_ready_mock_only(db_ready, monkeypatch):
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    ks.disengage_kill_switch(operator="yuvi", reason="mock")
    r = await rd.evaluate_live_readiness(
        token_valid=True, broker_session_ready=True, static_ipv4_ok=True,
        broker_validation_recent=True, market_data_fresh=True, day_open_ok=True,
        risk_limits_configured=True, recon_loop_healthy_or_off=True, poller_healthy=True,
        ui_live_approved=True, daily_mtm_limit_configured=True,
        max_lots_per_order_configured=True, max_open_live_orders_configured=True,
        daily_loss_limit_configured=True, instrument_master_ready=True)
    assert r["liveReady"] is True and r["strategyRunnerLiveAllowed"] is True
    # the REAL persisted arm state is unchanged outside the patch (prod stays disarmed)
    from app.services.live_execution_arm import load_arm_state
    assert load_arm_state()["armed"] is False


# ════════════ P3 — LIVE exit path ════════════

class _RecPaper:
    async def open_strategy_trade(self, **k): pass
    async def close_strategy_trade(self, **k): pass


class _LiveSend:
    def __init__(self): self.calls = []
    # Current two-leg contract: a leg counts as accepted only when the adapter
    # returns status=="ACKNOWLEDGED" (T2D). The old {"brokerOrderId": "Z"} shape
    # (no status) is treated as not-accepted, so it must return ACKNOWLEDGED.
    async def place_order(self, req): self.calls.append(("place", req)); return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "Z"}
    async def cancel_order(self, boid): self.calls.append(("cancel", boid)); return {"cancelled": True}


@pytest.fixture
def force_live(monkeypatch):
    """Routing follows the operator's SELECTED mode (single execution authority). Force
    SELECTED LIVE (and clear Emergency Stop) so the ExecutionService LIVE branch runs."""
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: False)


def _runner(mode="LIVE"):
    # Two-leg builder contract (matches t2b _make_runner): populated S3 strike +
    # cfg index/expiry/lots/index_config. Was strikes={} (pre-T2B) → STRIKE_PRICE_UNAVAILABLE.
    cfg = SimpleNamespace(
        execution_mode=mode,
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,          # → 2026-06-23 (fixture)
        short=SimpleNamespace(lots=2),
        long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65),
    )
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0,
                             is_long=False)
    return SimpleNamespace(config=cfg, paper_execution_adapter=_RecPaper(),
                           strikes={"S3": strike})


_EXIT_KW = dict(trade_id="T1", label="S3", exit_price=72.0,
                exit_time="2026-06-18T10:05:00", exit_reason="SIGNAL", source=None,
                broker_order_id="B1")


@pytest.mark.asyncio
async def test_live_exit_blocked_by_readiness_default(db_ready, force_live):
    live = _LiveSend()
    svc = ExecutionService(_runner(), live_send_adapter=live)
    r = await svc.execute_exit(**_EXIT_KW)
    assert r.accepted is False and r.error_code == "LIVE_NOT_READY" and live.calls == []


@pytest.mark.asyncio
async def test_live_exit_blocked_by_kill_switch_after_readiness(db_ready, monkeypatch, force_live):
    # Defense-in-depth: even if EXIT readiness is bypassed/green, the submit-boundary
    # kill switch (engaged by default here) remains the hard backstop — the exit legs
    # are blocked at gate 1 and the adapter is never reached.
    async def _exit_ready(**k): return {"exitReady": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_exit_readiness", _exit_ready)
    _wire_resolver(monkeypatch)
    # C6 Phase 3 — this test is about the SUBMIT-boundary kill switch, so the exit has
    # to get as far as building legs. Give it the entry orders a real position always
    # has; otherwise the leg-set resolver refuses first and the kill switch is never
    # reached (a different, also-correct rejection — but not the one under test).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry("NIFTY2662324000CE", exit_side="BUY", trade_id="T1")
    await seed_live_entry("NIFTY2662324000PE", exit_side="BUY", trade_id="T1")
    live = _LiveSend()
    svc = ExecutionService(_runner(), live_send_adapter=live)
    r = await svc.execute_exit(**_EXIT_KW)
    assert r.accepted is False and "KILL_SWITCH" in r.message and live.calls == []


@pytest.mark.asyncio
async def test_live_exit_all_green_reaches_opposite_order_place(db_ready, monkeypatch, force_live):
    # Exit is now an OPPOSITE-SIDE order (place), not a cancel (LIVE lifecycle
    # completion). Short entry (is_long False) exits with a BUY place.
    # EXIT readiness is transmit-minimal (LIVE-13); mock it green and open the submit
    # gates so the exit reaches the opposite-side place.
    async def _exit_ready(**k): return {"exitReady": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_exit_readiness", _exit_ready)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    _wire_resolver(monkeypatch)
    # 2026-07-14 P0 — seed the short entry this exit closes (phantom-exit guard).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry("NIFTY2662324000CE", exit_side="BUY", trade_id="T1")
    await seed_live_entry("NIFTY2662324000PE", exit_side="BUY", trade_id="T1")
    live = _LiveSend()
    svc = ExecutionService(_runner(), live_send_adapter=live)
    r = await svc.execute_exit(**_EXIT_KW)
    assert r.accepted is True and live.calls and live.calls[0][0] == "place"


@pytest.mark.asyncio
async def test_paper_exit_unchanged(db_ready):
    called = []

    class _Paper:
        async def close_strategy_trade(self, **k):
            called.append(k)
            return SimpleNamespace(accepted=True)

    runner = SimpleNamespace(config=SimpleNamespace(execution_mode="PAPER"),
                             paper_execution_adapter=_Paper(), strikes={})
    svc = ExecutionService(runner)
    await svc.execute_exit(**_EXIT_KW)
    assert len(called) == 1 and called[0] == _EXIT_KW   # delegated unchanged


# ════════════ P6 — M2 pre-validation tooling ════════════

@pytest.mark.asyncio
async def test_readiness_report_no_go_default(db_ready):
    r = await m2.readiness_report()
    assert r["strategyRunnerLiveAllowed"] is False and len(r["blockers"]) > 0


def test_egress_ip_proof_match():
    r = m2.egress_ip_proof(fetch_ip=lambda: m2.EXPECTED_ZERODHA_WHITELIST_IP)
    assert r["match"] is True and r["egressIp"] == m2.EXPECTED_ZERODHA_WHITELIST_IP


def test_egress_ip_proof_mismatch():
    r = m2.egress_ip_proof(fetch_ip=lambda: "1.2.3.4")
    assert r["match"] is False


def test_egress_ip_proof_fail_closed():
    def _boom(): raise RuntimeError("net")
    r = m2.egress_ip_proof(fetch_ip=_boom)
    assert r["match"] is False and r["error"] == "RuntimeError"


def test_readonly_broker_proof_mocked():
    with patch("app.adapters.zerodha_readonly.get_readonly_zerodha_creds", return_value=("k", "t")):
        r = m2.readonly_broker_proof(http_get=lambda u, h: (200, {"status": "success", "data": []}))
    assert r["ok"] is True and r["tokenSource"] == "BROKER_REGISTRY"


def test_m2_tooling_no_secrets_in_source():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "app/services/m2_preflight.py").read_text()
    # no access token / api key literals; broker mutation absent
    assert "access_token" not in src and "api_key" not in src.replace("api_keyx", "")
    assert "place_order" not in src and "cancel_order" not in src and ".post(" not in src
