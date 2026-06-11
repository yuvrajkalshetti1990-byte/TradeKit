"""Phase 3 tests — read-only broker fetch, broker-confirmed sync, fill
lifecycle into broker_fills, restart recovery, reconciliation wiring.

ALL broker I/O is mocked via the injectable http_get. No network, no order
API, temp DBs only.
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.adapters import zerodha_readonly as zro
from app.services import live_order_sync as los

_OID = "KITE9001"


# ── helpers ───────────────────────────────────────────────────────────────────

def _hist_entry(status: str, filled: int = 0, pending: int = 65,
                avg: float = 0.0, msg: str | None = None) -> dict[str, Any]:
    return {"order_id": _OID, "status": status, "filled_quantity": filled,
            "pending_quantity": pending, "average_price": avg,
            "status_message": msg, "tradingsymbol": "NIFTY2660923300CE",
            "transaction_type": "BUY", "quantity": 65}


def _trade(trade_id: str, qty: int, price: float) -> dict[str, Any]:
    return {"trade_id": trade_id, "order_id": _OID,
            "tradingsymbol": "NIFTY2660923300CE", "transaction_type": "BUY",
            "quantity": qty, "average_price": price,
            "fill_timestamp": "2026-06-11 10:00:01"}


def _mock_get(history: list | None = None, trades: list | None = None,
              fail_history: bool = False, fail_trades: bool = False):
    """http_get stub routing by URL."""
    calls: list[str] = []

    def _get(url: str, headers: dict[str, str]):
        calls.append(url)
        if "/orders/" in url:  # order history
            if fail_history:
                return 500, {"status": "error", "message": "boom"}
            return 200, {"status": "success", "data": history or []}
        if url.endswith("/trades"):
            if fail_trades:
                return 503, {"status": "error", "message": "gateway"}
            return 200, {"status": "success", "data": trades or []}
        if url.endswith("/orders"):  # orderbook
            return 200, {"status": "success", "data": history or []}
        return 404, {}

    _get.calls = calls  # type: ignore[attr-defined]
    return _get


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "sync.db")
    await dbase.init_db()
    return dbase


async def _mk_order(status: str = "ACKNOWLEDGED",
                    broker_order_id: str | None = _OID) -> str:
    from db.live_models import insert_live_order, update_live_order_status
    oid = await insert_live_order({
        "execution_broker": "ZERODHA",
        "broker_symbol": "NIFTY2660923300CE",
        "order_side": "BUY", "transaction_type": "BUY",
        "order_type": "LIMIT", "product_type": "MIS", "validity": "DAY",
        "requested_qty": 65, "pending_qty": 65, "status": "CREATED",
    })
    if status == "CREATED":
        return oid
    await update_live_order_status(oid, "SUBMITTING")
    await update_live_order_status(
        oid, "SUBMITTED",
        extra={"broker_order_id": broker_order_id} if broker_order_id else None)
    if status == "SUBMITTED":
        return oid
    if status == "UNKNOWN":
        await update_live_order_status(oid, "UNKNOWN")
        return oid
    await update_live_order_status(oid, "ACKNOWLEDGED")
    return oid


async def _fills_for(broker_order_id: str) -> list[dict[str, Any]]:
    from db.live_models import get_all_broker_fills
    return [f for f in await get_all_broker_fills()
            if f.get("broker_order_id") == broker_order_id]


# ── translators ──────────────────────────────────────────────────────────────

def test_status_mapping():
    assert zro.map_kite_order_status("COMPLETE") == "FILLED"
    assert zro.map_kite_order_status("REJECTED") == "REJECTED"
    assert zro.map_kite_order_status("CANCELLED") == "CANCELLED"
    assert zro.map_kite_order_status("OPEN") == "ACKNOWLEDGED"
    assert zro.map_kite_order_status("OPEN", filled_qty=30) == "PARTIALLY_FILLED"
    assert zro.map_kite_order_status("TRIGGER PENDING") == "ACKNOWLEDGED"
    assert zro.map_kite_order_status(None) == "ACKNOWLEDGED"


def test_order_translator():
    o = zro.kite_order_to_simulated(_hist_entry("COMPLETE", filled=65, avg=99.5))
    assert o.broker_order_id == _OID
    assert o.status == "FILLED"
    assert o.filled_qty == 65
    assert o.avg_fill_price == 99.5


def test_fill_translator_uses_broker_trade_price():
    f = zro.kite_trade_to_simulated_fill(_trade("T1", 65, 99.5))
    assert f.broker_fill_id == "T1"
    assert f.fill_price == 99.5
    assert f.fill_qty == 65


# ── sync: broker-confirmed lifecycle ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_complete_with_fills_becomes_filled(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("OPEN"), _hist_entry("COMPLETE", filled=65, pending=0, avg=99.5)],
                  trades=[_trade("T1", 65, 99.5)])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_OK
    assert r["status"] == "FILLED"
    assert r["fillsInserted"] == 1
    fills = await _fills_for(_OID)
    assert len(fills) == 1
    assert fills[0]["fill_price"] == 99.5
    assert fills[0]["source"] == "BROKER"
    order = await los._load_live_order(oid)
    assert order["status"] == "FILLED"
    assert order["filled_qty"] == 65
    assert order["avg_fill_price"] == 99.5


@pytest.mark.asyncio
async def test_partial_fill_becomes_partially_filled(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("OPEN", filled=30, pending=35, avg=99.0)],
                  trades=[_trade("T1", 30, 99.0)])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_OK
    assert r["status"] == "PARTIALLY_FILLED"
    assert len(await _fills_for(_OID)) == 1


@pytest.mark.asyncio
async def test_rejected_records_reason(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("REJECTED", msg="Insufficient funds")])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["status"] == "REJECTED"
    order = await los._load_live_order(oid)
    assert order["broker_rejection_reason"] == "Insufficient funds"


@pytest.mark.asyncio
async def test_cancelled(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("CANCELLED")])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_unknown_resolved_by_broker_truth(db):
    oid = await _mk_order("UNKNOWN")
    g = _mock_get(history=[_hist_entry("CANCELLED")])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_OK
    assert r["status"] == "CANCELLED"


# ── ambiguity: never invent, never mutate ────────────────────────────────────

@pytest.mark.asyncio
async def test_history_fetch_failure_no_db_change(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(fail_history=True)
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_AMBIGUOUS
    order = await los._load_live_order(oid)
    assert order["status"] == "ACKNOWLEDGED"
    assert await _fills_for(_OID) == []


@pytest.mark.asyncio
async def test_filled_but_tradebook_unreachable_is_ambiguous(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("COMPLETE", filled=65, pending=0)],
                  fail_trades=True)
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_AMBIGUOUS
    assert (await los._load_live_order(oid))["status"] == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_complete_without_visible_fills_is_ambiguous(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("COMPLETE", filled=65, pending=0)], trades=[])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r["result"] == los.SYNC_AMBIGUOUS
    assert r["reason"] == "COMPLETE_WITHOUT_VISIBLE_FILLS"
    assert (await los._load_live_order(oid))["status"] == "ACKNOWLEDGED"


# ── idempotency & gating ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_resync_is_idempotent_no_duplicate_fills(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("COMPLETE", filled=65, pending=0, avg=99.5)],
                  trades=[_trade("T1", 65, 99.5)])
    r1 = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    assert r1["fillsInserted"] == 1
    r2 = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g)
    # FILLED is terminal → second sync is a no-op before any fetch.
    assert r2["result"] == los.SYNC_NOOP
    assert len(await _fills_for(_OID)) == 1


@pytest.mark.asyncio
async def test_partial_resync_dedupes_existing_fills(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g1 = _mock_get(history=[_hist_entry("OPEN", filled=30, pending=35)],
                   trades=[_trade("T1", 30, 99.0)])
    await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g1)
    # Second partial arrives; T1 must not duplicate.
    g2 = _mock_get(history=[_hist_entry("OPEN", filled=60, pending=5)],
                   trades=[_trade("T1", 30, 99.0), _trade("T2", 30, 99.1)])
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t", http_get=g2)
    assert r["fillsInserted"] == 1
    assert len(await _fills_for(_OID)) == 2


@pytest.mark.asyncio
async def test_no_broker_order_id_blocked(db):
    oid = await _mk_order("CREATED", broker_order_id=None)
    r = await los.sync_order_status_from_broker(oid, api_key="k", access_token="t",
                                                http_get=_mock_get())
    assert r["result"] == los.SYNC_BLOCKED
    assert r["reason"] == "NO_BROKER_ORDER_ID"


@pytest.mark.asyncio
async def test_missing_order_blocked(db):
    r = await los.sync_order_status_from_broker("nope", api_key="k", access_token="t",
                                                http_get=_mock_get())
    assert r["result"] == los.SYNC_BLOCKED


# ── restart recovery & polling ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_find_in_flight_orders(db):
    a = await _mk_order("SUBMITTED")
    b = await _mk_order("UNKNOWN")
    c = await _mk_order("CREATED", broker_order_id=None)  # no broker id → excluded
    in_flight = await los.find_in_flight_orders()
    ids = {o["live_order_id"] for o in in_flight}
    assert a in ids and b in ids and c not in ids


@pytest.mark.asyncio
async def test_poll_stops_at_terminal(db):
    oid = await _mk_order("ACKNOWLEDGED")
    g = _mock_get(history=[_hist_entry("CANCELLED")])
    r = await los.poll_order_status(oid, api_key="k", access_token="t",
                                    attempts=5, interval_s=0.0, http_get=g)
    assert r["status"] == "CANCELLED"
    assert r["attempt"] == 1  # terminal on first attempt — no extra polls


# ── reconciliation wiring (real engine, translated broker state) ─────────────

@pytest.mark.asyncio
async def test_reconciliation_blocks_on_db_order_missing_at_broker(db):
    await _mk_order("ACKNOWLEDGED")  # DB says broker must know this order
    from app.adapters.live_reconciliation import reconcile_live_state
    report = await reconcile_live_state([], [], [])  # broker shows nothing
    assert report.overallStatus == "RECONCILIATION_REQUIRED"
    assert report.blockingReasons


@pytest.mark.asyncio
async def test_reconciliation_clean_when_broker_matches(db):
    await _mk_order("ACKNOWLEDGED")
    from app.adapters.live_reconciliation import reconcile_live_state
    broker_orders = [zro.kite_order_to_simulated(_hist_entry("OPEN"))]
    report = await reconcile_live_state(broker_orders, [], [])
    assert report.overallStatus in ("OK", "WARN")  # no BLOCKING mismatch
    assert not report.blockingReasons


# ── safety guards ────────────────────────────────────────────────────────────

def test_sync_module_never_uses_ltp():
    tree = ast.parse(inspect.getsource(los))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and "ltp" in node.id.lower():
            offenders.append(node.id)
        elif isinstance(node, ast.Attribute) and "ltp" in node.attr.lower():
            offenders.append(node.attr)
    assert offenders == [], f"LTP usage in sync module: {offenders}"


def test_readonly_module_cannot_mutate_orders():
    src = inspect.getsource(zro)
    for forbidden in ("client.post", "client.delete", "client.put",
                      "place_order", "cancel_order", "orders/regular"):
        assert forbidden not in src, f"mutation capability found: {forbidden}"
    src2 = inspect.getsource(los)
    for forbidden in ("client.post", "client.delete", "client.put",
                      "place_order", "cancel_order", "orders/regular"):
        assert forbidden not in src2, f"mutation capability found: {forbidden}"


def test_cli_not_imported_by_runtime():
    backend = Path(__file__).resolve().parents[1]
    hits = []
    for sub in ("app", "db"):
        for f in (backend / sub).rglob("*.py"):
            for line in f.read_text().splitlines():
                s = line.strip()
                # import statements only — docstring mentions of the CLI
                # path are fine.
                if s.startswith(("import ", "from ")) and "live_reconcile" in s \
                        and "live_reconciliation" not in s:
                    hits.append(f"{f}: {s}")
    assert hits == [], f"runtime imports the CLI: {hits}"


def test_runtime_does_not_import_sync_or_readonly():
    # StrategyRunner / routes must not wire these (CLI-only this phase).
    backend = Path(__file__).resolve().parents[1]
    hits = []
    for f in (backend / "app" / "routes").rglob("*.py"):
        t = f.read_text()
        if "live_order_sync" in t or "zerodha_readonly" in t:
            hits.append(str(f))
    t = (backend / "app" / "strategy" / "strategy_runner.py").read_text()
    if "live_order_sync" in t or "zerodha_readonly" in t:
        hits.append("strategy_runner.py")
    assert hits == [], f"runtime wiring found: {hits}"
