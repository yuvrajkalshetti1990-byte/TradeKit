"""LIVE-9A — runtime risk enforcement certification.

Proves the fail-closed risk gate: limit exceeded → blocked; not exceeded → allowed;
missing config → blocked; validation failure → blocked; EXIT never risk-blocked;
group-aware open-order counting. No broker order is ever sent (gates injected/offline).
LIVE stays blocked (capability/kill-switch untouched)."""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import live_risk_enforcement as lre
from app.services import live_execution_service as les
from app.adapters import live_kill_switch as ks
from app.adapters import zerodha_live_adapter as zla
from app.adapters import broker_rate_limit as rl


SAFE = {"LIVE_DAILY_MTM_LIMIT": "10000", "LIVE_DAILY_LOSS_LIMIT": "10000",
        "LIVE_MAX_LOTS_PER_ORDER": "10", "LIVE_MAX_OPEN_LIVE_ORDERS": "5"}


def _set_limits(monkeypatch, **over):
    vals = {**SAFE, **{k: str(v) for k, v in over.items()}}
    for k, v in vals.items():
        monkeypatch.setenv(k, v)


def _state(mtm=0.0, realized_loss=0.0, open_orders=0):
    async def _p(_group):
        return {"mtm": mtm, "realized_loss": realized_loss, "open_orders": open_orders}
    return _p


# ════════════ Matrix — evaluate_runtime_risk (injected state) ════════════
@pytest.mark.asyncio
async def test_config_missing_blocks(monkeypatch):
    for k in SAFE:
        monkeypatch.delenv(k, raising=False)
    r = await lre.evaluate_runtime_risk(state_provider=_state())
    assert r["blocked"] is True and r["reason"] == lre.RISK_CONFIG_MISSING


@pytest.mark.asyncio
async def test_within_limits_allowed(monkeypatch):
    _set_limits(monkeypatch)
    r = await lre.evaluate_runtime_risk(state_provider=_state(mtm=-100, realized_loss=50, open_orders=1))
    assert r["blocked"] is False and r["reason"] is None


@pytest.mark.asyncio
async def test_mtm_limit_exceeded_blocks(monkeypatch):
    _set_limits(monkeypatch, LIVE_DAILY_MTM_LIMIT=5000)
    r = await lre.evaluate_runtime_risk(state_provider=_state(mtm=-5000))  # at -limit
    assert r["blocked"] is True and r["reason"] == lre.RISK_DAILY_MTM_LIMIT_EXCEEDED


@pytest.mark.asyncio
async def test_daily_loss_limit_exceeded_blocks(monkeypatch):
    _set_limits(monkeypatch, LIVE_DAILY_LOSS_LIMIT=3000)
    r = await lre.evaluate_runtime_risk(state_provider=_state(realized_loss=3000))  # at limit
    assert r["blocked"] is True and r["reason"] == lre.RISK_DAILY_LOSS_LIMIT_EXCEEDED


@pytest.mark.asyncio
async def test_max_open_orders_exceeded_blocks(monkeypatch):
    _set_limits(monkeypatch, LIVE_MAX_OPEN_LIVE_ORDERS=2)
    r = await lre.evaluate_runtime_risk(state_provider=_state(open_orders=2))  # at limit
    assert r["blocked"] is True and r["reason"] == lre.RISK_MAX_OPEN_ORDERS_EXCEEDED


@pytest.mark.asyncio
async def test_validation_error_blocks(monkeypatch):
    _set_limits(monkeypatch)
    async def _boom(_group):
        raise RuntimeError("cannot compute")
    r = await lre.evaluate_runtime_risk(state_provider=_boom)
    assert r["blocked"] is True and r["reason"] == lre.RISK_VALIDATION_ERROR


@pytest.mark.asyncio
async def test_mtm_checked_before_loss(monkeypatch):
    # First failing check wins: MTM is evaluated before daily loss.
    _set_limits(monkeypatch, LIVE_DAILY_MTM_LIMIT=1000, LIVE_DAILY_LOSS_LIMIT=1000)
    r = await lre.evaluate_runtime_risk(state_provider=_state(mtm=-2000, realized_loss=2000))
    assert r["reason"] == lre.RISK_DAILY_MTM_LIMIT_EXCEEDED


# ════════════ Default provider: group-aware open-order counting ════════════
@pytest.mark.asyncio
async def test_default_state_excludes_same_straddle_group(monkeypatch):
    # Two active orders: one in our group (excluded), one other (counted).
    async def _scan():
        return {"active": [{"straddle_group_id": "G1", "status": "ACKNOWLEDGED"},
                           {"straddle_group_id": "G2", "status": "ACKNOWLEDGED"}],
                "active_count": 2, "unknown_count": 0, "recon_count": 0}
    monkeypatch.setattr("app.services.live_lifecycle_runtime.scan_in_flight_live_orders", _scan)
    monkeypatch.setattr("app.strategy.strategy_runner.get_all_runners", lambda: {})
    st = await lre._default_risk_state("G1")
    assert st["open_orders"] == 1  # only the other group counts


# ════════════ Integration through submit_live_order ════════════
@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "r9a.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    return dbase


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    # Isolate the persisted risk-config store to an absent temp file so the env
    # vars these tests set are the authority (their documented bootstrap-fallback
    # role). Without this, a developer-machine data/live_risk_config.json would
    # shadow the env limits (store > env) and break every limit assertion.
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


def _open(monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)


class _Adapter:
    def __init__(self): self.calls = []
    async def place_order(self, order):
        self.calls.append(order)
        return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "Z1"}


_ENTRY = {"broker_symbol": "NIFTY2660223450CE", "side": "SELL", "qty": 65, "product": "MIS",
          "order_type": "LIMIT", "limit_price": 100.0, "intent": "ENTRY",
          "straddle_group_id": "G1"}


@pytest.mark.asyncio
async def test_submit_entry_risk_blocks_before_send(db_ready, monkeypatch):
    _open(monkeypatch)
    _set_limits(monkeypatch, LIVE_DAILY_LOSS_LIMIT=1000)
    a = _Adapter()
    r = await les.submit_live_order(order=_ENTRY, correlation_id="c1", send_adapter=a,
                                    risk_state_provider=_state(realized_loss=5000))
    assert r["sent"] is False and r["reason"] == lre.RISK_DAILY_LOSS_LIMIT_EXCEEDED
    assert a.calls == []  # never reached the adapter


@pytest.mark.asyncio
async def test_submit_entry_risk_ok_reaches_adapter(db_ready, monkeypatch):
    _open(monkeypatch)
    _set_limits(monkeypatch)
    a = _Adapter()
    r = await les.submit_live_order(order=_ENTRY, correlation_id="c2", send_adapter=a,
                                    risk_state_provider=_state(mtm=-10, realized_loss=0, open_orders=0))
    assert r["sent"] is True and a.calls and a.calls[0]["broker_symbol"] == _ENTRY["broker_symbol"]


@pytest.mark.asyncio
async def test_submit_exit_is_never_risk_blocked(db_ready, monkeypatch):
    _open(monkeypatch)
    for k in SAFE:
        monkeypatch.delenv(k, raising=False)  # NO risk config at all
    a = _Adapter()
    # 2026-07-14 P0 — seed the short entry this exit closes (phantom-exit guard).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry(_ENTRY["broker_symbol"], exit_side="BUY")
    exit_order = {**_ENTRY, "intent": "EXIT", "side": "BUY", "correlation_id": "c3"}
    r = await les.submit_live_order(order=exit_order, correlation_id="c3", send_adapter=a,
                                    risk_state_provider=_state(realized_loss=999999))
    # EXIT bypasses the risk gate entirely → reaches the adapter despite no config.
    assert r["sent"] is True and a.calls
