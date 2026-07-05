"""LIVE-20 — daily reconciliation & source-of-truth reset.

Zerodha is the only source of truth for the CURRENT trading day. TradeKit runtime
reconciliation must compare today's broker state against today's runtime ONLY;
prior-IST-session DB rows are history and must never block today's trading.

Proves:
  * current-session DB read helpers exclude prior-day rows,
  * a PRIOR-day local fill no longer nets to a phantom position (the July-1 bug),
  * a CURRENT-day local fill with no broker position STILL blocks (safety kept),
  * archive_prior_day_open_orders marks only prior-day unresolved orders, idempotent,
  * scan_in_flight_live_orders (readiness) ignores prior-day rows,
  * the end-to-end July-1 scenario auto-resolves to CLEAN after a healthy startup.

All offline. No broker call, no mutation of broker, LIVE stays disabled.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import pytest_asyncio

from app.adapters import live_reconciliation as rec
from app.adapters import zerodha_readonly as ro
from app.services import live_lifecycle_runtime as llr
import db.live_models as lm
from db.live_models import (
    insert_broker_fill, insert_live_order,
    get_current_session_live_orders, get_current_session_broker_fills,
    archive_prior_day_open_orders,
)

SYM = "NIFTY2670723900CE"
PRIOR = "2020-01-01T04:00:00+00:00"  # a definitively prior IST session


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live20.db")
    await dbase.init_db()
    return dbase


async def _fill(symbol, txn, qty, oid, fid, created_at):
    await insert_broker_fill({
        "broker": "ZERODHA", "broker_symbol": symbol, "transaction_type": txn,
        "fill_qty": qty, "fill_price": 100.0, "broker_order_id": oid,
        "broker_fill_id": fid, "source": "BROKER", "created_at": created_at,
    })


async def _order(oid, status, recon_status, created_at):
    # insert_live_order does not persist reconciliation_status (it is stamped later by
    # the recon writers), so set it directly to model the real DB state.
    await insert_live_order({
        "id": oid, "status": status, "execution_broker": "ZERODHA",
        "broker_symbol": SYM, "order_side": "BUY", "requested_qty": 65,
        "created_at": created_at,
    })
    if recon_status:
        from db.database import get_db_connection
        async with get_db_connection() as db:
            await db.execute(
                "UPDATE live_orders SET reconciliation_status=? WHERE id=?",
                (recon_status, oid))
            await db.commit()


# ── session-scoped reads ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_session_reads_exclude_prior_day(db_ready):
    await _fill(SYM, "BUY", 65, "TODAY", "FT", _now_iso())
    await _fill(SYM, "BUY", 65, "OLD", "FO", PRIOR)
    fills = await get_current_session_broker_fills()
    assert [f["broker_order_id"] for f in fills] == ["TODAY"]

    await _order("o_today", "FILLED", "", _now_iso())
    await _order("o_old", "FILLED", "", PRIOR)
    orders = await get_current_session_live_orders()
    assert [o["id"] for o in orders] == ["o_today"]


# ── the July-1 bug: prior-day fill must NOT create a phantom orphan ───────────

@pytest.mark.asyncio
async def test_prior_day_fill_no_longer_orphans_against_flat_broker(db_ready):
    # A prior-session BUY with no exit, broker flat today. Before LIVE-20 this
    # netted to a phantom +65 position → POSITION_LOCAL_ORPHAN forever.
    await _fill(SYM, "BUY", 65, "OLD", "FO", PRIOR)
    report = await rec.reconcile_live_state([], [], [], positions_checked=True)
    assert "POSITION_LOCAL_ORPHAN" not in report.blockingReasons
    assert report.overallStatus == "OK"


@pytest.mark.asyncio
async def test_current_day_fill_still_orphans_when_broker_flat(db_ready):
    # Safety preserved: a CURRENT-session local position with no broker position is
    # a real exposure and must still BLOCK.
    await _fill(SYM, "BUY", 65, "TODAY", "FT", _now_iso())
    report = await rec.reconcile_live_state([], [], [], positions_checked=True)
    assert "POSITION_LOCAL_ORPHAN" in report.blockingReasons


# ── archival ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_archive_marks_only_prior_unresolved(db_ready):
    await _order("old_unresolved", "FILLED", "", PRIOR)                 # → archive
    await _order("old_recon_req", "FILLED", "RECONCILIATION_REQUIRED", PRIOR)  # → archive
    await _order("old_resolved", "FILLED", "RESOLVED_MANUAL_FILL_EXIT", PRIOR)  # keep
    await _order("today_unresolved", "FILLED", "", _now_iso())          # keep (today)

    out = await archive_prior_day_open_orders()
    assert set(out["archived_ids"]) == {"old_unresolved", "old_recon_req"}

    by_id = {o["id"]: o["reconciliation_status"]
             for o in await lm.get_all_live_orders()}
    assert by_id["old_unresolved"] == "ARCHIVED_PRIOR_DAY"
    assert by_id["old_recon_req"] == "ARCHIVED_PRIOR_DAY"
    assert by_id["old_resolved"] == "RESOLVED_MANUAL_FILL_EXIT"  # untouched
    assert by_id["today_unresolved"] in ("", None)               # today untouched

    # Idempotent — second run archives nothing new.
    again = await archive_prior_day_open_orders()
    assert again["archived_count"] == 0


@pytest.mark.asyncio
async def test_scan_in_flight_ignores_prior_day(db_ready):
    await _order("old_recon", "RECONCILIATION_REQUIRED", "RECONCILIATION_REQUIRED", PRIOR)
    scan = await llr.scan_in_flight_live_orders()
    assert scan["active_count"] == 0  # prior-day row is not in-flight today


# ── end-to-end: July-1 scenario auto-resolves to CLEAN ───────────────────────

@pytest.mark.asyncio
async def test_july1_scenario_auto_resolves_clean(db_ready, monkeypatch):
    # Reproduce prod: two prior-day FILLED BUY orders + fills, no exit; broker flat
    # today with a healthy (successful) fetch. After the daily reset + startup recon,
    # reconciliation must be CLEAN with no manual intervention.
    await _order("o_ce", "FILLED", "", PRIOR)
    await _order("o_pe", "FILLED", "", PRIOR)
    await _fill(SYM, "BUY", 65, "260701220081702", "150738", PRIOR)
    await _fill("NIFTY2670723900PE", "BUY", 65, "260701220081735", "150683", PRIOR)

    # daily reset (as main.py runs at startup)
    await archive_prior_day_open_orders()

    # healthy startup reconciliation — broker flat, fetch OK
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: ("k", "t"))
    def ob(*, api_key, access_token): return {"ok": True, "data": []}
    def tb(*, api_key, access_token): return {"ok": True, "data": []}
    def pos(*, api_key, access_token): return {"ok": True, "data": {"net": [], "day": []}}
    out = await llr.run_position_reconciliation(
        broker="ZZ_JULY1", fetch_orderbook=ob, fetch_tradebook=tb, fetch_positions=pos)

    assert out["ok"] is True
    assert out["overallStatus"] == "OK"
    assert out["blocked"] is False
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_JULY1")) is False


@pytest.mark.asyncio
async def test_fetch_failure_still_fails_closed(db_ready, monkeypatch):
    # LIVE-20 must NOT weaken fail-closed: if the broker fetch FAILS, never assume
    # flat — persist MANUAL_INTERVENTION_REQUIRED and block.
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: ("k", "t"))
    def bad(*, api_key, access_token): return {"ok": False, "error": "HTTP_403:TokenException"}
    out = await llr.run_position_reconciliation(
        broker="ZZ_FAIL", fetch_orderbook=bad, fetch_tradebook=bad, fetch_positions=bad)
    assert out["ok"] is False and out["blocked"] is True
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_FAIL")) is True
