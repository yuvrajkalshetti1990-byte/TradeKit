"""Runtime LIVE-lifecycle wiring — startup recovery scan, new-submit gate,
guarded mutation boundary, read-only validation. All offline; no broker call;
no mutation.
"""
from __future__ import annotations

import pathlib
from unittest.mock import patch

import pytest
import pytest_asyncio

from app.services import live_lifecycle_runtime as rt
from app.adapters import guarded_mutation as gm
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "rt.db")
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


async def _seed(*, oid, status, broker="ZERODHA", symbol="NIFTY2660923300CE",
                side="BUY", corr=None, boid="B1"):
    import db.live_models as lm
    await lm.insert_live_order({
        "id": oid, "status": "CREATED", "execution_broker": broker,
        "execution_account_id": "acct1", "broker_symbol": symbol,
        "broker_order_id": boid, "order_side": side, "transaction_type": side,
        "correlation_id": corr, "requested_qty": 65,
    })
    if status != "CREATED":
        await lm.update_live_order_status(oid, status, enforce_transition=False)


# ── Startup recovery scan + new-submit gate ──────────────────────────────────

@pytest.mark.asyncio
async def test_scan_clean_when_no_orders(db_ready):
    r = await rt.startup_recovery_scan()
    assert r["active_count"] == 0 and r["reconciled"] is False


@pytest.mark.asyncio
async def test_scan_records_in_flight_but_clean_active_does_not_block_submit(db_ready):
    """The scan still SEES the in-flight order; it just no longer gates on it.

    Clean-active is known, unsettled exposure. Only ambiguity gates — the two tests
    directly below (UNKNOWN, RECONCILIATION_REQUIRED) are unchanged and still block.
    """
    await _seed(oid="A1", status="ACKNOWLEDGED")
    r = await rt.startup_recovery_scan()
    assert r["active_count"] == 1, "visibility of in-flight orders must not regress"
    gate = await rt.is_new_live_submit_blocked()
    assert gate["blocked"] is False, gate["reasons"]
    assert not any("ACTIVE_ORDER_PRESENT" in x for x in gate["reasons"])


@pytest.mark.asyncio
async def test_unknown_order_blocks_submit(db_ready):
    await _seed(oid="U1", status="UNKNOWN")
    gate = await rt.is_new_live_submit_blocked()
    assert gate["blocked"] and any("UNKNOWN_ORDER_PRESENT" in x for x in gate["reasons"])


@pytest.mark.asyncio
async def test_recon_required_blocks_submit(db_ready):
    await _seed(oid="R1", status="RECONCILIATION_REQUIRED")
    gate = await rt.is_new_live_submit_blocked()
    assert gate["blocked"] and any("RECONCILIATION_REQUIRED" in x for x in gate["reasons"])


@pytest.mark.asyncio
async def test_runtime_reconciliation_disabled_by_default(db_ready):
    assert rt.is_runtime_reconciliation_enabled() is False
    await _seed(oid="A2", status="ACKNOWLEDGED")
    r = await rt.startup_recovery_scan()
    # default: DB-only scan, no broker reconciliation
    assert r["reconciled"] is False and r["active_count"] == 1


@pytest.mark.asyncio
async def test_startup_scan_idempotent(db_ready):
    await _seed(oid="A3", status="ACKNOWLEDGED")
    import db.live_models as lm
    before = len(await lm.get_live_order_events())
    r1 = await rt.startup_recovery_scan()
    r2 = await rt.startup_recovery_scan()
    after = len(await lm.get_live_order_events())
    assert r1 == r2
    assert before == after, "read-only scan must not append events/fills"


# ── Phase 8 read-only validation (mocked) ────────────────────────────────────

@pytest.mark.asyncio
async def test_validate_readonly_broker_access_mocked():
    def _ob(*, api_key, access_token, http_get=None):
        return {"ok": True, "data": [{"order_id": "o1"}], "error": None}

    def _tb(*, api_key, access_token, http_get=None):
        return {"ok": True, "data": [{"trade_id": "t1"}, {"trade_id": "t2"}], "error": None}

    # LIVE-17 — the broker proof now also validates positions (via the single
    # BrokerCapabilityAuthority); inject an offline positions fetcher too.
    def _pos(*, api_key, access_token, http_get=None):
        return {"ok": True, "data": {"net": [], "day": []}, "error": None}

    with patch.object(rt, "validate_readonly_broker_access", wraps=rt.validate_readonly_broker_access):
        with patch("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                   return_value=("k", "t")):
            res = rt.validate_readonly_broker_access(
                fetch_orderbook=_ob, fetch_tradebook=_tb, fetch_positions=_pos)
    assert res["ok"] is True and res["orders"] == 1 and res["trades"] == 2
    assert res["tokenSource"] == "BROKER_REGISTRY"


def test_validate_readonly_no_creds_fails_safe():
    with patch("app.adapters.zerodha_readonly.get_readonly_zerodha_creds", return_value=None):
        res = rt.validate_readonly_broker_access()
    assert res["ok"] is False and res["error"] == "NO_REGISTRY_CREDS"


# ── Guarded mutation boundary ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_kill_switch_blocks_place_before_send(db_ready):
    sent = []
    r = await gm.guarded_place_order(
        send_fn=lambda: sent.append(1),
        duplicate_check={"execution_broker": "ZERODHA", "broker_symbol": "X", "side": "BUY"})
    assert r["sent"] is False and r["reason"].startswith("KILL_SWITCH")
    assert sent == [], "send_fn must NOT be called when kill switch blocks"


@pytest.mark.asyncio
@pytest.mark.parametrize("fn", ["guarded_cancel_order", "guarded_modify_order"])
async def test_kill_switch_blocks_cancel_modify(db_ready, fn):
    sent = []
    r = await getattr(gm, fn)(send_fn=lambda: sent.append(1))
    assert r["sent"] is False and r["reason"].startswith("KILL_SWITCH")
    assert sent == []


@pytest.mark.asyncio
async def test_rate_limit_blocks_after_kill_switch_passes(db_ready, monkeypatch):
    # Bypass kill switch to exercise the next gate; empty the bucket.
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    rl.configure_rate_limit("ZERODHA", capacity=1, refill_rate=0.001)
    rl.get_rate_limiter("ZERODHA").allow()  # drain the single token
    sent = []
    r = await gm.guarded_cancel_order(send_fn=lambda: sent.append(1))
    assert r["sent"] is False and r["reason"] == "RATE_LIMITED" and sent == []


@pytest.mark.asyncio
async def test_submit_gate_allows_when_clean_active_inflight(db_ready, monkeypatch):
    """A clean-active order in flight no longer stops the next send reaching the adapter.

    This is what blocked sibling strikes at market open (prod 2026-09-02): S2's own
    un-settled legs refused S3 and S4.
    """
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    await _seed(oid="IF1", status="ACKNOWLEDGED")
    sent = []

    async def _send():
        sent.append(1)
        return {"ok": True}

    r = await gm.guarded_place_order(
        send_fn=_send,
        duplicate_check={"execution_broker": "ZERODHA", "broker_symbol": "Z", "side": "BUY"})
    assert r["sent"] is True, r
    assert sent == [1]


@pytest.mark.asyncio
async def test_submit_gate_still_blocks_when_ambiguous(db_ready, monkeypatch):
    """...but an UNKNOWN order still stops it at the SUBMIT_GATE. Ambiguity is absolute."""
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    await _seed(oid="IF2", status="UNKNOWN")
    sent = []

    async def _send():
        sent.append(1)
        return {"ok": True}

    r = await gm.guarded_place_order(
        send_fn=_send,
        duplicate_check={"execution_broker": "ZERODHA", "broker_symbol": "Z", "side": "BUY"})
    assert r["sent"] is False and r["reason"].startswith("SUBMIT_GATE") and sent == []


@pytest.mark.asyncio
async def test_duplicate_blocks_after_gates(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    # clean DB except a terminal order sharing correlation_id (idempotency hit)
    await _seed(oid="D1", status="FILLED", corr="dup-corr", symbol="OTHER")
    sent = []
    r = await gm.guarded_place_order(
        send_fn=lambda: sent.append(1),
        duplicate_check={"execution_broker": "ZERODHA", "broker_symbol": "NEW",
                         "side": "BUY", "correlation_id": "dup-corr"})
    assert r["sent"] is False and r["reason"].startswith("DUPLICATE") and sent == []


@pytest.mark.asyncio
async def test_all_gates_pass_calls_send_fn(db_ready, monkeypatch):
    """Only when kill switch (bypassed here), rate-limit, submit-gate and
    duplicate-guard ALL pass is send_fn reached."""
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    sent = []

    async def _send():
        sent.append(1)
        return {"brokerOrderId": "X1"}

    r = await gm.guarded_place_order(
        send_fn=_send,
        duplicate_check={"execution_broker": "ZERODHA", "broker_symbol": "FRESH",
                         "side": "BUY", "correlation_id": "fresh-corr"})
    assert r["sent"] is True and sent == [1] and r["result"]["brokerOrderId"] == "X1"


@pytest.mark.asyncio
async def test_place_missing_duplicate_args_fails_closed(db_ready, monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    sent = []
    r = await gm.guarded_broker_mutation(gm.ACTION_PLACE, send_fn=lambda: sent.append(1))
    assert r["sent"] is False and r["reason"] == "DUPLICATE_CHECK_ARGS_MISSING" and sent == []


# ── Cross-cutting safety ─────────────────────────────────────────────────────

def test_runtime_and_guard_not_imported_by_strategy_runner():
    src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    for mod in ("live_lifecycle_runtime", "guarded_mutation"):
        assert mod not in src, f"strategy_runner must not import {mod}"


def test_runtime_and_guard_have_no_broker_mutation_calls():
    """Neither module performs an ACTUAL broker mutation (HTTP POST/DELETE, the
    Kite place-order URL, or the manual submit). The guarded_* wrappers only
    gate a caller-supplied send_fn — they never send themselves."""
    for rel in ("app/services/live_lifecycle_runtime.py", "app/adapters/guarded_mutation.py"):
        src = (_BACKEND / rel).read_text()
        assert "_KITE_PLACE_ORDER_URL" not in src
        assert "submit_manual_test_limit_order" not in src
        assert ".post(" not in src and ".delete(" not in src
        assert "httpx" not in src and "requests." not in src


def test_capability_constant_remains_false():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.live_send_allowed() is False
