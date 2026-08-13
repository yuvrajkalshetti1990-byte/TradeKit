"""LIVE-7A T2B — ExecutionService two-leg LIVE order builder certification.

Scope: app/services/execution_service.py LIVE path ONLY. PAPER untouched.
LIVE stays blocked in production (capability False, kill switch engaged); these
tests exercise the DORMANT construction logic in-process without enabling LIVE.

Covers (per the T2B brief):
  A) Resolver success — fixture instruments.csv (NIFTY/BANKNIFTY CE+PE)
  B) Resolver fail-closed — MASTER_MISSING → build fails, no order
  C) Payload certification — SHORT/LONG ENTRY + SHORT/LONG EXIT
     (symbol, side, qty, expiry, strike, option type)
  D) Partial-fill — AUTO-FLATTEN + HALT + reconciliationRequired + submit block
  + single expiry authority proof
  + LIVE-still-blocked proof (real readiness NO-GO)
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.execution_service import ExecutionService  # noqa: E402
from app.adapters import zerodha_resolver as zr  # noqa: E402
from app.adapters.zerodha_resolver import ZerodhaResolutionError  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_min.csv"


def _make_runner(*, index="NIFTY", strike_price=24000.0, is_long=False,
                 ce_close=210.0, pe_close=190.0, execution_mode="LIVE"):
    """Minimal runner stub exposing exactly what ExecutionService reads."""
    cfg = SimpleNamespace(
        index=SimpleNamespace(value=index),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,          # → 2026-06-23
        short=SimpleNamespace(lots=2),
        long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65),
        execution_mode=execution_mode,
    )
    strike = SimpleNamespace(strike_price=strike_price, ce_close=ce_close,
                             pe_close=pe_close, is_long=is_long)
    return SimpleNamespace(config=cfg, strikes={"S3": strike},
                           paper_execution_adapter=None)


def _svc(monkeypatch, runner, *, master=FIXTURE):
    # Point the resolver's default master at our fixture (or a missing path).
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", Path(master))
    zr._MASTER_CACHE.clear() if hasattr(zr, "_MASTER_CACHE") else None
    return ExecutionService(runner)


# ── C + A) Payload certification with real resolver ──────────────────────────
@pytest.mark.parametrize("intent,is_long,exp_side", [
    ("ENTRY", False, "SELL"),   # SHORT ENTRY  → CE/PE SELL
    ("ENTRY", True,  "BUY"),    # LONG ENTRY   → CE/PE BUY
    ("EXIT",  False, "BUY"),    # SHORT EXIT   → CE/PE BUY  (opposite)
    ("EXIT",  True,  "SELL"),   # LONG EXIT    → CE/PE SELL (opposite)
])
def test_two_leg_payload_matrix(monkeypatch, intent, is_long, exp_side):
    svc = _svc(monkeypatch, _make_runner(is_long=is_long))
    legs = svc._build_live_legs(label="S3", is_long=is_long, intent=intent, time_tag="T")
    assert len(legs) == 2
    ce = next(l for l in legs if l["leg"] == "CE")
    pe = next(l for l in legs if l["leg"] == "PE")
    # symbol comes ONLY from the fixture (resolver), never generated
    assert ce["broker_symbol"] == "NIFTY2662324000CE"
    assert pe["broker_symbol"] == "NIFTY2662324000PE"
    # side
    assert ce["side"] == exp_side and pe["side"] == exp_side
    # qty = lots × lot_size (long.lots=6, short.lots=2, lot_size=65)
    expected_qty = (6 if is_long else 2) * 65
    assert ce["qty"] == expected_qty and pe["qty"] == expected_qty
    # per-leg LTP, never synthetic straddle. ENTRY prices AT the leg LTP; EXIT
    # prices the LTP-derived *marketable* limit (RC1 — crosses the spread so a
    # close actually fills), still sourced from the correct per-leg close.
    if intent == "EXIT":
        from app.services.execution_service import _DEFAULT_TICK, _marketable_exit_price
        assert ce["limit_price"] == _marketable_exit_price(210.0, exp_side, _DEFAULT_TICK)
        assert pe["limit_price"] == _marketable_exit_price(190.0, exp_side, _DEFAULT_TICK)
        assert ce["order_type"] == "LIMIT" and pe["order_type"] == "LIMIT"
    else:  # ENTRY → MARKET order (no limit price; both legs fill together)
        assert ce["order_type"] == "MARKET" and pe["order_type"] == "MARKET"
        assert ce["limit_price"] is None and pe["limit_price"] is None
    assert ce["product"] == "MIS"


def test_resolver_success_banknifty(monkeypatch):
    svc = _svc(monkeypatch, _make_runner(index="BANKNIFTY", strike_price=52000.0))
    legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY", time_tag="T")
    syms = {l["leg"]: l["broker_symbol"] for l in legs}
    assert syms["CE"] == "BANKNIFTY2662352000CE"
    assert syms["PE"] == "BANKNIFTY2662352000PE"


# ── expiry single-authority proof ────────────────────────────────────────────
def test_expiry_single_authority(monkeypatch):
    svc = _svc(monkeypatch, _make_runner())
    assert svc._expiry_date() == date(2026, 6, 23)
    # canonical built for resolution carries exactly that expiry
    canon = svc._canonical("CE", 24000.0)
    assert canon.expiry == date(2026, 6, 23)
    assert canon.underlying == "NIFTY" and canon.exchange == "NSE"
    assert canon.option_type == "CE" and canon.strike == 24000.0


# ── B) MASTER_MISSING fails closed ───────────────────────────────────────────
def test_master_missing_build_raises(monkeypatch):
    svc = _svc(monkeypatch, _make_runner(), master=ROOT / "tests" / "fixtures" / "NOPE.csv")
    with pytest.raises(ZerodhaResolutionError):
        svc._build_live_legs(label="S3", is_long=False, intent="ENTRY", time_tag="T")


@pytest.mark.asyncio
async def test_master_missing_live_entry_fail_closed(monkeypatch):
    svc = _svc(monkeypatch, _make_runner(), master=ROOT / "tests" / "fixtures" / "NOPE.csv")
    # bypass readiness to reach the builder; build must still fail closed
    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)
    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code == "LIVE_SYMBOL_UNRESOLVED"


# ── D) Partial-fill: AUTO-FLATTEN + HALT + reconciliationRequired ────────────
@pytest.mark.asyncio
async def test_partial_entry_fail_closed(monkeypatch):
    svc = _svc(monkeypatch, _make_runner())

    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)

    # CE acknowledged, PE rejected — realistic submit_live_order shape (top-level
    # status; a REJECTED leg is still sent=True but NOT accepted).
    async def _fake_submit(leg):
        if leg["leg"] == "CE":
            return {"sent": True, "status": "ACKNOWLEDGED", "leg": "CE",
                    "result": {"brokerOrderId": "OID-CE", "status": "ACKNOWLEDGED"}}
        return {"sent": True, "status": "REJECTED", "leg": "PE", "reason": "BROKER_REJECT:margin"}
    monkeypatch.setattr(svc, "_submit_leg", _fake_submit)

    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code == "LIVE_PARTIAL_ENTRY_FLATTENED"
    assert res.raw.get("reconciliationRequired") is True
    assert res.raw.get("halted") is True
    assert res.raw.get("blockFurtherSubmits") is True
    assert res.raw.get("succeededLeg") == "CE" and res.raw.get("failedLeg") == "PE"


@pytest.mark.asyncio
async def test_partial_exit_fail_closed(monkeypatch):
    svc = _svc(monkeypatch, _make_runner(is_long=True))

    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)
    monkeypatch.setattr(svc, "_exit_readiness_ok", _ok)   # LIVE-13: exit uses minimal readiness

    async def _fake_submit(leg):
        if leg["leg"] == "CE":
            return {"sent": True, "status": "ACKNOWLEDGED", "leg": "CE",
                    "result": {"brokerOrderId": "OID-CE", "status": "ACKNOWLEDGED"}}
        return {"sent": True, "status": "REJECTED", "leg": "PE", "reason": "BROKER_REJECT"}
    monkeypatch.setattr(svc, "_submit_leg", _fake_submit)

    # C6 Phase 3 — an exit must now PROVE which legs the position holds before it
    # builds any. This test is about the partial-fail policy, so give it a real
    # two-leg position to exit. Previously it called _live_exit with no trade_id at
    # all, which meant both exit legs were sized from config with no record of what
    # was being closed — the very pattern the leg-set resolver exists to stop.
    async def _opened(trade_id, *, opening_side):
        return {"CE": 6 * 65, "PE": 6 * 65}
    monkeypatch.setattr(svc, "_opened_qty_by_leg", _opened)

    res = await svc._live_exit(label="S3", exit_time="T", trade_id="TID-PARTIAL")
    assert res.accepted is False
    assert res.error_code == "LIVE_PARTIAL_EXIT_UNRESOLVED"
    assert res.raw.get("reconciliationRequired") is True


@pytest.mark.asyncio
async def test_exit_without_a_provable_position_is_refused(monkeypatch):
    """C6 Phase 3 — no trade_id and no entry orders => nothing provably open.

    Pins the behaviour change the test above had to be updated for: rather than
    building a straddle exit for an unknown position, the exit fails closed and no
    leg is ever constructed."""
    svc = _svc(monkeypatch, _make_runner(is_long=True))

    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)
    monkeypatch.setattr(svc, "_exit_readiness_ok", _ok)

    submitted = []
    monkeypatch.setattr(svc, "_submit_leg",
                        lambda leg: submitted.append(leg))

    res = await svc._live_exit(label="S3", exit_time="T")
    assert res.accepted is False
    assert res.error_code == "EXIT_SHAPE_UNKNOWN"
    assert submitted == [], "no order may be submitted for an unprovable position"


@pytest.mark.asyncio
async def test_both_legs_sent_success(monkeypatch):
    runner = _make_runner()
    # LIVE-13: after both legs ACK, _live_entry creates the strategy trade row via the
    # SAME PAPER persistence path and returns THAT trade result. Provide a paper adapter.
    class _PaperOk:
        async def open_strategy_trade(self, **kw):
            return SimpleNamespace(accepted=True, order_id="TID-1", raw={"trade_id": "TID-1"})
    runner.paper_execution_adapter = _PaperOk()
    svc = _svc(monkeypatch, runner)

    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ok)

    async def _fake_submit(leg):
        return {"sent": True, "status": "ACKNOWLEDGED", "leg": leg["leg"],
                "result": {"brokerOrderId": f"OID-{leg['leg']}", "status": "ACKNOWLEDGED"}}
    monkeypatch.setattr(svc, "_submit_leg", _fake_submit)

    res = await svc._live_entry(label="S3", current_time="T")
    # New contract: _live_entry returns the strategy trade result (row created after ACK).
    assert res.accepted is True and res.order_id == "TID-1"


# ── LIVE-still-blocked proof (real readiness NO-GO, no monkeypatch) ──────────
@pytest.mark.asyncio
async def test_live_blocked_by_real_readiness(monkeypatch):
    """With the real readiness gate (NO-GO today) the LIVE path is refused before
    any order is built or sent — proves LIVE remains blocked."""
    svc = _svc(monkeypatch, _make_runner())
    res = await svc._live_entry(label="S3", current_time="T")
    assert res.accepted is False
    assert res.error_code in ("LIVE_NOT_READY", "LIVE_SEND_BLOCKED")


# ── PAPER path untouched: PAPER mode never reaches LIVE builder ──────────────
@pytest.mark.asyncio
async def test_paper_mode_does_not_use_live_builder(monkeypatch):
    runner = _make_runner(execution_mode="PAPER")
    captured = {}

    class _PaperAdapter:
        async def open_strategy_trade(self, **kw):
            captured["entry"] = kw
            return "PAPER_OK"
    runner.paper_execution_adapter = _PaperAdapter()
    svc = ExecutionService(runner)
    out = await svc.execute_entry(label="S3", current_time="T")
    assert out == "PAPER_OK"            # delegated straight to paper adapter
    assert captured["entry"]["label"] == "S3"
