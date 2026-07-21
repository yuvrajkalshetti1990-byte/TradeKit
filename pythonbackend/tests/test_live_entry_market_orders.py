"""LIVE straddle ENTRY via MARKET orders (2026-07-20).

Both CE + PE entry legs are MARKET (no limit price) so they fill together in ~ms instead
of one leg resting on a LIMIT@LTP and leaving a naked leg. Submitted concurrently through
the single ExecutionService boundary; the recorded entry price is the real broker fill;
any asymmetric leg outcome is fail-closed (flatten). EXIT stays a marketable LIMIT.
Verified Zerodha allows MARKET for NIFTY current+near weekly/monthly, non-deep-ITM.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.execution_service import ExecutionService  # noqa: E402
from app.adapters import zerodha_resolver as zr  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_min.csv"


def _make_runner(*, is_long=False, ce_close=210.0, pe_close=190.0):
    cfg = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,
        short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65), execution_mode="LIVE")
    strike = SimpleNamespace(strike_price=24000.0, ce_close=ce_close,
                             pe_close=pe_close, is_long=is_long)
    return SimpleNamespace(config=cfg, strikes={"S3": strike}, paper_execution_adapter=None)


def _svc(monkeypatch, runner):
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", Path(FIXTURE))
    if hasattr(zr, "_MASTER_CACHE"):
        zr._MASTER_CACHE.clear()
    return ExecutionService(runner)


def _legs_by_leg(svc, *, is_long):
    legs = svc._build_live_legs(label="S3", is_long=is_long, intent="ENTRY", time_tag="T")
    return {l["leg"]: l for l in legs}


# ── leg shape: forced/signal SHORT + LONG are all MARKET, no limit price ──────
def test_signal_short_straddle_legs_are_market(monkeypatch):
    by = _legs_by_leg(_svc(monkeypatch, _make_runner(is_long=False)), is_long=False)
    for leg in ("CE", "PE"):
        assert by[leg]["order_type"] == "MARKET"
        assert by[leg]["limit_price"] is None
        assert by[leg]["side"] == "SELL"          # short straddle = SELL both legs
        # 2026-07-21 P0: Kite rejects an API MARKET order with no explicit
        # market_protection ("Market orders without market protection are not
        # allowed via API..."). -1 = Zerodha's own automatic protection band.
        assert by[leg]["market_protection"] == -1


def test_long_straddle_legs_are_market(monkeypatch):
    by = _legs_by_leg(_svc(monkeypatch, _make_runner(is_long=True)), is_long=True)
    for leg in ("CE", "PE"):
        assert by[leg]["order_type"] == "MARKET"
        assert by[leg]["limit_price"] is None
        assert by[leg]["side"] == "BUY"           # long straddle = BUY both legs
        assert by[leg]["market_protection"] == -1


def test_forced_entry_leg_shape_identical_to_signal(monkeypatch):
    # Forced (ignore_logic) vs signal entries differ ONLY in the readiness gate, never in
    # the order shape — both build the same concurrent MARKET legs, both carry
    # market_protection (the gate that rejected forced AND signal entries identically
    # on 2026-07-21 — this is not a forced-entry-only fix).
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY", time_tag="T")
    assert all(l["order_type"] == "MARKET" and l["limit_price"] is None
               and l["market_protection"] == -1 for l in legs)
    assert {l["leg"] for l in legs} == {"CE", "PE"}     # both legs, one straddle group
    assert len({l["straddle_group_id"] for l in legs}) == 1


def test_exit_still_limit_not_market(monkeypatch):
    # Guardrail: the entry→MARKET change (and this market_protection fix) must NOT
    # touch the EXIT path. market_protection is a MARKET-only concept — None on exits.
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    legs = svc._build_live_legs(label="S3", is_long=False, intent="EXIT", time_tag="T",
                                exit_qty_by_leg={"CE": 130, "PE": 130})
    assert all(l["order_type"] == "LIMIT" and l["limit_price"] is not None
               and l["market_protection"] is None for l in legs)


# ── end-to-end: concurrent submit, and fail-closed on an asymmetric MARKET leg ─
def _drive_entry(monkeypatch, svc, submit_map):
    async def _ok(is_forced_entry: bool = False):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)
    calls = []

    async def _fake_submit(leg):
        calls.append(leg)
        r = submit_map[leg["leg"]]
        return {"sent": r[0], "status": r[1], "leg": leg["leg"],
                "reason": r[2] if len(r) > 2 else None,
                "result": {"brokerOrderId": f"OID-{leg['leg']}", "status": r[1]}}
    monkeypatch.setattr(svc, "_submit_leg", _fake_submit)
    return calls


@pytest.mark.asyncio
async def test_both_market_legs_ack_submits_concurrently(monkeypatch):
    # _live_two_leg is the concurrent-submit boundary (returns accepted on both-ACK, before
    # the paper/DB trade-row step) — isolates the submission behaviour.
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    calls = _drive_entry(monkeypatch, svc,
                         {"CE": (True, "ACKNOWLEDGED"), "PE": (True, "ACKNOWLEDGED")})
    res = await svc._live_two_leg(label="S3", is_long=False, intent="ENTRY", time_tag="T")
    assert res.accepted is True
    assert {c["leg"] for c in calls} == {"CE", "PE"}            # BOTH legs submitted
    assert all(c["order_type"] == "MARKET" for c in calls)     # …as MARKET orders
    assert all(c["market_protection"] == -1 for c in calls)    # …reaching _submit_leg


@pytest.mark.asyncio
async def test_one_market_leg_rejected_flattens(monkeypatch):
    # CE ACK, PE rejected (e.g. Zerodha blocks MARKET on a restricted contract) → asymmetric
    # → fail-closed flatten of the filled leg. Never a naked leg.
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    _drive_entry(monkeypatch, svc,
                 {"CE": (True, "ACKNOWLEDGED"), "PE": (True, "REJECTED", "BROKER_REJECT:market_blocked")})
    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code == "LIVE_PARTIAL_ENTRY_FLATTENED"
    assert res.raw.get("halted") is True and res.raw.get("reconciliationRequired") is True
    assert res.raw.get("succeededLeg") == "CE" and res.raw.get("failedLeg") == "PE"


@pytest.mark.asyncio
async def test_both_market_legs_rejected_no_naked_leg(monkeypatch):
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    _drive_entry(monkeypatch, svc,
                 {"CE": (True, "REJECTED", "BROKER_REJECT"), "PE": (True, "REJECTED", "BROKER_REJECT")})
    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code == "LIVE_SEND_BLOCKED"               # nothing opened → nothing to flatten


@pytest.mark.asyncio
async def test_rejected_legs_summary_shows_real_reason_not_sent(monkeypatch):
    """2026-07-21 P0: submit_live_order() ALWAYS returns reason="SENT" once the adapter
    is merely called — the real per-leg outcome lives nested in result.reason. Before
    this fix the ENTRY_REJECTED_BY_ADAPTER-style summary showed "CE:SENT; PE:SENT" for
    58 real broker rejections that day. Reproduces the REAL submit_live_order() nesting
    (top-level reason="SENT", detail nested under result) to prove the summary now
    surfaces the actual broker rejection detail."""
    svc = _svc(monkeypatch, _make_runner(is_long=False))

    async def _ok(is_forced_entry: bool = False):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)

    async def _fake_submit(leg):
        # Mirrors submit_live_order()'s REAL shape exactly: sent=True/reason="SENT"
        # at top level regardless of outcome; the true result nested under "result".
        return {"sent": True, "reason": "SENT", "leg": leg["leg"], "status": "REJECTED",
                "result": {"accepted": False, "status": "REJECTED", "method": "place_order",
                           "reason": f"BROKER_REJECT:InputException: {leg['leg']} rejected"}}
    monkeypatch.setattr(svc, "_submit_leg", _fake_submit)

    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code == "LIVE_SEND_BLOCKED"
    assert "SENT" not in res.message           # the shadowing bug is gone
    assert "CE:REJECTED:BROKER_REJECT:InputException: CE rejected" in res.message
    assert "PE:REJECTED:BROKER_REJECT:InputException: PE rejected" in res.message


# ── duplicate-submit foundation: one straddle group, unique per-leg correlation ─
def test_leg_group_and_correlation_ids(monkeypatch):
    # The submit gate is straddle-group-aware (blocks a duplicate straddle) and the
    # duplicate guard is per-leg via correlation_id — both unchanged by the MARKET switch.
    svc = _svc(monkeypatch, _make_runner(is_long=False))
    legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY", time_tag="T")
    assert len({l["straddle_group_id"] for l in legs}) == 1        # ONE group (gate unit)
    corrs = {l["correlation_id"] for l in legs}
    assert len(corrs) == 2                                          # unique per leg (dedup)
    assert all(l["correlation_id"].endswith("_" + l["leg"]) for l in legs)


# ── actual-fill persistence: entry price = real broker fill, not the MARKET order ─
@pytest.mark.asyncio
async def test_entry_price_is_actual_broker_fill(monkeypatch):
    from app.strategy.types import TradeSource
    import app.services.live_fill_bridge as bridge

    trade = SimpleNamespace(trade_id="T1", strike_label="S3", source=TradeSource.LIVE,
                            is_long=False, entry_price=0.0, entry_time=None)
    runner = SimpleNamespace(state=SimpleNamespace(active_trades=[]),
                             strikes={"S3": SimpleNamespace()})

    async def _orders(tid):   # both entry legs, MARKET (no limit price on the order)
        return [{"id": "L-CE", "correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"},
                {"id": "L-PE", "correlation_id": "g_ENTRY_PE", "straddle_group_id": "SR_x_ENTRY_y"}]
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _orders)

    fills = {"L-CE": {"status": "FILLED", "avg_fill_price": 124.30},
             "L-PE": {"status": "FILLED", "avg_fill_price": 96.50}}
    async def _summary(oid):
        return fills[oid]
    monkeypatch.setattr("app.services.live_fill_pnl.live_order_fill_summary", _summary)

    async def _persist(t, status=None, date_str=None):
        return None
    monkeypatch.setattr(bridge, "_persist_trade", _persist)

    await bridge.reconcile_trade(runner, trade)
    # entry price is the SUM of the two legs' REAL broker fills — never an LTP/limit
    assert trade.entry_price == round(124.30 + 96.50, 2)       # 220.8
    assert getattr(trade, "_live_entry_confirmed", False) is True
