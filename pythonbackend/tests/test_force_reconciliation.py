"""Forced reconciliation — obtain a FRESH broker-vs-DB verdict while a position is open.

WHY THIS EXISTS (2026-08-21): the C6 single-leg validation needed one reconciliation
pass against an OPEN single-leg position — the exact defect the blocker was raised for.
It could never get one. `ensure_session_reconciliation_clean` early-returns once a CLEAN
verdict exists for the current IST session, and the 09:08 pre-open pass always records
one, so every later call replayed a cached verdict (observed: checkedAt frozen at 10:26
IST while sampling at 11:00). The only existing way to re-run was `recover=true`, which
cancels working orders and adopts broker orders — unsafe to fire at a live position.

CONTRACT PINNED HERE:
  * force=True skips ONLY the already-clean short-circuit
  * force=False is byte-identical to previous behavior (default everywhere)
  * force does NOT bypass the runtime-enabled gate
  * force does NOT bypass the broker-token defer
  * force CANNOT manufacture CLEAN — the real run persists the genuine verdict
  * the route stays READ-ONLY: no place/cancel/squareoff on any path
"""
from __future__ import annotations

import ast
import inspect
import pathlib

import pytest

from app.services import live_lifecycle_runtime as llr


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch):
    """A CLEAN verdict already recorded for this session — the state that caused the
    short-circuit in production."""
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    async def _state(broker, acct):
        return {"status": "CLEAN", "checked_at": "2026-08-21T04:56:48+00:00"}
    monkeypatch.setattr("app.adapters.live_reconciliation.get_reconciliation_state", _state)
    monkeypatch.setattr("app.adapters.live_reconciliation._recon_is_same_ist_session",
                        lambda ts: True)


def _spy_real_run(monkeypatch) -> list:
    """Record whether the REAL reconciliation was reached."""
    ran: list = []
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _run(*a, **k):
        ran.append(k or a)
        return {"status": "CLEAN", "blocking_reasons": []}

    for target in ("app.adapters.live_reconciliation.run_position_reconciliation",
                   "app.services.live_lifecycle_runtime.run_position_reconciliation"):
        try:
            monkeypatch.setattr(target, _run)
        except AttributeError:
            pass
    return ran


# ── the short-circuit, and skipping it ───────────────────────────────────────
@pytest.mark.asyncio
async def test_default_still_short_circuits_when_already_clean():
    """Unchanged behavior — this is what every existing caller relies on."""
    res = await llr.ensure_session_reconciliation_clean(reason="STARTUP")
    assert res == {"clean": True, "ran": False, "reason": "ALREADY_CLEAN_THIS_SESSION"}


@pytest.mark.asyncio
async def test_force_does_not_short_circuit(monkeypatch):
    ran = _spy_real_run(monkeypatch)
    res = await llr.ensure_session_reconciliation_clean(reason="X", force=True)
    assert res.get("reason") != "ALREADY_CLEAN_THIS_SESSION"
    assert ran, "force must reach the REAL broker-vs-DB reconciliation"


# ── force must not weaken any other gate ─────────────────────────────────────
@pytest.mark.asyncio
async def test_force_does_not_bypass_the_runtime_enabled_gate(monkeypatch):
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: False)
    res = await llr.ensure_session_reconciliation_clean(reason="X", force=True)
    assert res["clean"] is False and res["ran"] is False
    assert "NOT_TRUE" in res["reason"]


@pytest.mark.asyncio
async def test_force_does_not_bypass_the_broker_token_defer(monkeypatch):
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: None)
    res = await llr.ensure_session_reconciliation_clean(reason="X", force=True)
    assert res["clean"] is False, "no creds must DEFER, not run and not fake CLEAN"


@pytest.mark.asyncio
async def test_force_cannot_manufacture_clean(monkeypatch):
    """A real mismatch must still come back blocked, even under force."""
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _blocked(*a, **k):
        return {"status": "BLOCKING_MISMATCH",
                "blocking_reasons": ["SHAPE_MISSING_EXPECTED_LEG"]}

    for target in ("app.adapters.live_reconciliation.run_position_reconciliation",
                   "app.services.live_lifecycle_runtime.run_position_reconciliation"):
        try:
            monkeypatch.setattr(target, _blocked)
        except AttributeError:
            pass
    res = await llr.ensure_session_reconciliation_clean(reason="X", force=True)
    assert res.get("clean") is not True, "force must never turn a mismatch into CLEAN"


# ── structural: the flag reaches only the one branch, route stays read-only ──
def test_force_only_guards_the_already_clean_branch():
    src = inspect.getsource(llr._ensure_session_reconciliation_clean_impl)
    tree = ast.parse(src.lstrip())
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "force"]
    assert len(uses) <= 3, f"force referenced {len(uses)}x — it must gate one branch only"

    # AST, not substring: the ALREADY_CLEAN early return must be guarded by `not force`,
    # and nothing else may consult the flag to weaken a gate.
    early = next(n for n in ast.walk(tree) if isinstance(n, ast.If)
                 and "ALREADY_CLEAN_THIS_SESSION" in ast.dump(n))
    assert any(isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.Not)
               and isinstance(x.operand, ast.Name) and x.operand.id == "force"
               for x in ast.walk(early.test)), \
        "the already-clean short-circuit must be guarded by `not force`"


def test_resolve_route_places_nothing_on_the_force_path():
    src = pathlib.Path("app/routes/live_reconciliation_routes.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "resolve_reconciliation")
    called = {n.func.attr for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    called |= {n.func.id for n in ast.walk(fn)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    for banned in ("place_order", "cancel_live_order", "square_off", "_submit_leg"):
        assert banned not in called, f"resolve route must never call {banned}"
    assert "force" in {a.arg for a in fn.args.args}, "route must expose force"


def test_force_defaults_to_false_everywhere():
    for fn in (llr.ensure_session_reconciliation_clean,
               llr._ensure_session_reconciliation_clean_impl):
        assert inspect.signature(fn).parameters["force"].default is False
