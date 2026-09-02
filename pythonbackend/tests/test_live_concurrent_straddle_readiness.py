"""Readiness must not veto a LIVE entry just because a SIBLING strike is un-settled.

Production 2026-09-02, NIFTY LIVE. All three configured strikes decided to enter at
market open; only the first one traded:

    09:15:07  MARKET_OPEN_ENTRY_DECISION  S2  outcome=ENTER   -> 2 legs ACKNOWLEDGED
    09:15:08  MARKET_OPEN_ENTRY_DECISION  S3  outcome=ENTER
    09:15:08  ENTRY_REJECTED_BY_ADAPTER   S3  LIVE_NOT_READY  DB_ACTIVE_ORDERS:2
    09:15:14  MARKET_OPEN_ENTRY_DECISION  S4  outcome=ENTER
    09:15:14  ENTRY_REJECTED_BY_ADAPTER   S4  LIVE_NOT_READY  DB_ACTIVE_ORDERS:2

The strikes are entered sequentially inside one tick pass, so the first strike's own
un-settled legs blocked every sibling — and `forced_entry_used` was already burned,
so neither retried. Every LIVE session since 2026-08-20 shows the same signature:
exactly one strike per 3-minute bar.

`evaluate_live_readiness` had no straddle_group_id and so no way to tell "my own
sibling leg" from "someone else's order". Concurrency is a per-submission question,
so it now belongs solely to the submit boundary; readiness reports technical
readiness. Ambiguity (UNKNOWN / RECONCILIATION_REQUIRED) still blocks in BOTH.
"""
from __future__ import annotations

import pathlib

import pytest
import pytest_asyncio

from app.services import live_lifecycle_runtime as rt
from app.services.live_readiness import evaluate_live_readiness
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "concurrent.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(rt.RUNTIME_ENABLED_VAR, raising=False)
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


async def _seed_leg(oid, status, symbol):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": oid, "status": "CREATED", "execution_broker": "ZERODHA",
        "execution_account_id": "acct1", "broker_symbol": symbol,
        "broker_order_id": "B" + oid, "order_side": "SELL",
        "transaction_type": "SELL", "correlation_id": None, "requested_qty": 65,
    })
    if status != "CREATED":
        await lm.update_live_order_status(oid, status, enforce_transition=False)


async def _seed_s2_entry_legs(status="ACKNOWLEDGED"):
    """The exact shape that refused S3 and S4: S2's CE+PE, submitted, not yet filled."""
    await _seed_leg("S2CE", status, "NIFTY2690823800CE")
    await _seed_leg("S2PE", status, "NIFTY2690823800PE")


def _blockers(verdict):
    return verdict.get("blockers") or verdict.get("blockingReasons") or []


@pytest.mark.asyncio
async def test_siblings_unsettled_legs_no_longer_veto_readiness(db_ready):
    await _seed_s2_entry_legs()
    v = await evaluate_live_readiness()
    assert not any("DB_ACTIVE_ORDERS" in b for b in _blockers(v)), _blockers(v)


@pytest.mark.asyncio
async def test_unsettled_legs_stay_visible_as_evidence(db_ready):
    """Dropping the blocker must not drop the observability — Broker Readiness shows it."""
    await _seed_s2_entry_legs()
    v = await evaluate_live_readiness()
    ev = v.get("evidence") or v.get("factEvidence") or {}
    assert ev.get("dbActiveOrders") == 2, ev


@pytest.mark.asyncio
async def test_unknown_order_still_blocks_readiness(db_ready):
    """Ambiguity is never waived: an UNKNOWN leg still vetoes."""
    await _seed_s2_entry_legs(status="UNKNOWN")
    v = await evaluate_live_readiness()
    assert any("DB_UNKNOWN_ORDERS" in b for b in _blockers(v)), _blockers(v)


@pytest.mark.asyncio
async def test_recon_required_order_still_blocks_readiness(db_ready):
    """The 2026-09-02 stuck exit leg went RECONCILIATION_REQUIRED — that must still veto."""
    await _seed_s2_entry_legs(status="RECONCILIATION_REQUIRED")
    v = await evaluate_live_readiness()
    assert any("DB_RECON_REQUIRED" in b for b in _blockers(v)), _blockers(v)


@pytest.mark.asyncio
async def test_submit_gate_agrees_with_readiness(db_ready):
    """Both gates must reach the same verdict, or one silently overrules the other.

    This is the inconsistency that produced the incident: the submit boundary already
    had group-awareness, but readiness ran first and refused with no group context.
    """
    await _seed_s2_entry_legs()
    assert (await rt.is_new_live_submit_blocked(
        straddle_group_id="SR_S3_ENTRY"))["blocked"] is False
    assert not any("DB_ACTIVE_ORDERS" in b
                   for b in _blockers(await evaluate_live_readiness()))
