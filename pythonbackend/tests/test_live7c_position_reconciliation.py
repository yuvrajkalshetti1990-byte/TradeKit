"""LIVE-7C — runtime position reconciliation (Phase 1) + gate hardening proof.

Covers:
  * read-only Kite positions fetcher + translator (offline, injected http_get)
  * reconcile_live_state net-qty / sign matrix (local net derived from broker_fills)
  * run_position_reconciliation runtime entrypoint (fail-closed, injected fetchers)

All offline. No broker call, no mutation, LIVE stays disabled.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.adapters import live_reconciliation as rec
from app.adapters import zerodha_readonly as ro
from app.services import live_lifecycle_runtime as llr
from db.live_models import insert_broker_fill

SYM = "NIFTY2660223450CE"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "rec.db")
    await dbase.init_db()
    return dbase


# ── helpers ──────────────────────────────────────────────────────────────────
async def _fill(symbol: str, txn: str, qty: int, oid: str, fid: str) -> None:
    await insert_broker_fill({
        "broker": "ZERODHA", "broker_symbol": symbol, "transaction_type": txn,
        "fill_qty": qty, "fill_price": 100.0, "broker_order_id": oid,
        "broker_fill_id": fid, "source": "BROKER",
    })


def _pos(symbol: str, net_qty: int):
    return rec.SimulatedBrokerPosition(broker_symbol=symbol, net_qty=net_qty,
                                       avg_price=100.0, product_type="MIS")


def _types(report) -> set[str]:
    return {m["type"] for m in report.mismatches}


# ── read-only fetcher + translator ───────────────────────────────────────────
def test_fetch_kite_positions_uses_get_only_and_returns_net():
    captured = {}

    def fake_get(url, headers):
        captured["url"] = url
        return 200, {"status": "success",
                     "data": {"net": [{"tradingsymbol": SYM, "quantity": -65,
                                       "average_price": 101.0, "product": "MIS"}],
                              "day": []}}

    from app.adapters.broker_rate_limit import reset_all_limiters
    reset_all_limiters()
    r = ro.fetch_kite_positions(api_key="k", access_token="t", http_get=fake_get)
    assert r["ok"] is True
    assert captured["url"].endswith("/portfolio/positions")
    assert r["data"]["net"][0]["tradingsymbol"] == SYM


def test_kite_position_translator_maps_fields():
    sp = ro.kite_position_to_simulated(
        {"tradingsymbol": SYM, "quantity": -65, "average_price": 101.0, "product": "MIS"})
    assert sp.broker_symbol == SYM
    assert sp.net_qty == -65
    assert sp.avg_price == 101.0
    assert sp.product_type == "MIS"


# ── reconcile_live_state position matrix ─────────────────────────────────────
@pytest.mark.asyncio
async def test_position_matched(db_ready):
    await _fill(SYM, "SELL", 65, "O1", "F1")  # local net -65
    r = await rec.reconcile_live_state([], [], [_pos(SYM, -65)], positions_checked=True)
    assert r.overallStatus == "OK"
    assert any(m["type"] == "MATCHED_POSITION" for m in r.matches)


@pytest.mark.asyncio
async def test_position_sign_mismatch_blocks(db_ready):
    await _fill(SYM, "SELL", 65, "O1", "F1")  # local net -65
    r = await rec.reconcile_live_state([], [], [_pos(SYM, 65)], positions_checked=True)
    assert "POSITION_SIGN_MISMATCH" in r.blockingReasons
    assert r.overallStatus == "RECONCILIATION_REQUIRED"


@pytest.mark.asyncio
async def test_position_qty_mismatch_is_warn_not_block(db_ready):
    await _fill(SYM, "SELL", 65, "O1", "F1")  # local net -65
    r = await rec.reconcile_live_state([], [], [_pos(SYM, -130)], positions_checked=True)
    assert "POSITION_QTY_MISMATCH" in _types(r)
    assert "POSITION_QTY_MISMATCH" not in r.blockingReasons
    assert r.overallStatus == "WARN"


@pytest.mark.asyncio
async def test_position_broker_orphan_is_warn(db_ready):
    await _fill(SYM, "BUY", 65, "O1", "F1")   # net 0 but symbol owned
    await _fill(SYM, "SELL", 65, "O2", "F2")
    r = await rec.reconcile_live_state([], [], [_pos(SYM, -65)], positions_checked=True)
    assert "POSITION_BROKER_ORPHAN" in _types(r)
    assert not r.blockingReasons


@pytest.mark.asyncio
async def test_broker_position_no_db_ownership_still_blocks(db_ready):
    # No fills at all → symbol unknown to DB → existing BLOCKING preserved.
    r = await rec.reconcile_live_state([], [], [_pos("ORPHANSYM", -65)], positions_checked=True)
    assert "BROKER_POSITION_DB_MISSING" in r.blockingReasons


@pytest.mark.asyncio
async def test_local_orphan_blocks_only_when_positions_checked(db_ready):
    await _fill(SYM, "SELL", 65, "O1", "F1")  # local net -65, broker reports nothing
    blocked = await rec.reconcile_live_state([], [], [], positions_checked=True)
    assert "POSITION_LOCAL_ORPHAN" in blocked.blockingReasons
    # Legacy call (positions not fetched) must NOT infer a local orphan.
    legacy = await rec.reconcile_live_state([], [], [], positions_checked=False)
    assert "POSITION_LOCAL_ORPHAN" not in _types(legacy)


# ── runtime entrypoint: run_position_reconciliation ──────────────────────────
def _ok_fetchers(orders=None, fills=None, net=None):
    def ob(*, api_key, access_token): return {"ok": True, "data": orders or []}
    def tb(*, api_key, access_token): return {"ok": True, "data": fills or []}
    def pos(*, api_key, access_token): return {"ok": True, "data": {"net": net or [], "day": []}}
    return ob, tb, pos


@pytest.mark.asyncio
async def test_runtime_recon_clean(db_ready, monkeypatch):
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: ("k", "t"))
    ob, tb, pos = _ok_fetchers()
    out = await llr.run_position_reconciliation(
        broker="ZZ_RUN_CLEAN", fetch_orderbook=ob, fetch_tradebook=tb, fetch_positions=pos)
    assert out["ok"] is True
    assert out["overallStatus"] == "OK"
    assert out["blocked"] is False
    # Persisted CLEAN this session → gate allows for that broker.
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_RUN_CLEAN")) is False


@pytest.mark.asyncio
async def test_runtime_recon_mismatch_blocks(db_ready, monkeypatch):
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: ("k", "t"))
    ob, tb, pos = _ok_fetchers(
        net=[{"tradingsymbol": "ORPHANSYM", "quantity": -65, "average_price": 100.0,
              "product": "MIS"}])
    out = await llr.run_position_reconciliation(
        broker="ZZ_RUN_BAD", fetch_orderbook=ob, fetch_tradebook=tb, fetch_positions=pos)
    assert out["blocked"] is True
    assert out["overallStatus"] == "RECONCILIATION_REQUIRED"
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_RUN_BAD")) is True


@pytest.mark.asyncio
async def test_runtime_recon_no_creds_fails_closed(db_ready, monkeypatch):
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: None)
    out = await llr.run_position_reconciliation(broker="ZZ_RUN_NOCRED")
    assert out["ok"] is False
    assert out["error"] == "NO_REGISTRY_CREDS"
    assert out["blocked"] is True
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_RUN_NOCRED")) is True


@pytest.mark.asyncio
async def test_m2_lifecycle_proof_passes(monkeypatch):
    # Phase 4 regression anchor: the PLACE→ACK→FILL→RECONCILE harness must PASS.
    # Set risk env via monkeypatch so the harness's os.environ.setdefault is a no-op
    # and the limits do NOT leak into other tests (LIVE-9A risk gate runs in PLACE).
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    import importlib.util, pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "m2_lifecycle_proof", root / "scripts" / "m2_lifecycle_proof.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    proof = await mod._run()
    assert proof["result"] == "PASS", proof
    assert proof["realOrder"] is False and proof["capabilityChanged"] is False
    assert [s["ok"] for s in proof["stages"].values()] == [True] * 5


@pytest.mark.asyncio
async def test_reader_failure_fails_closed(db_ready, monkeypatch):
    # If the recon-state read itself raises, the submit gate must fail CLOSED.
    async def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(rec, "is_live_entry_blocked_by_reconciliation", boom)
    gate = await llr.is_new_live_submit_blocked(broker="ZZ_READERR")
    assert gate["blocked"] is True
    assert any("RECON_STATE_CHECK_ERROR" in r for r in gate["reasons"])


@pytest.mark.asyncio
async def test_runtime_recon_fetch_failure_fails_closed(db_ready, monkeypatch):
    monkeypatch.setattr(ro, "get_readonly_zerodha_creds", lambda: ("k", "t"))
    def ob(*, api_key, access_token): return {"ok": False, "error": "HTTP_500:boom"}
    def tb(*, api_key, access_token): return {"ok": True, "data": []}
    def pos(*, api_key, access_token): return {"ok": True, "data": {"net": [], "day": []}}
    out = await llr.run_position_reconciliation(
        broker="ZZ_RUN_FETCHFAIL", fetch_orderbook=ob, fetch_tradebook=tb, fetch_positions=pos)
    assert out["ok"] is False
    assert out["error"] == "FETCH_FAILED"
    assert out["blocked"] is True
    assert (await rec.is_live_entry_blocked_by_reconciliation(broker="ZZ_RUN_FETCHFAIL")) is True
