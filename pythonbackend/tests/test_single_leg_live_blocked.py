"""C6 — single-leg LIVE entries are fail-closed until reconciliation is leg-aware.

docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md: `_reconcile_with_broker` assumes a
strategy position is always CE+PE. A CE_ONLY/PE_ONLY LIVE position trips
`if not ce_pos or not pe_pos` -> "Broker flat" -> the engine resets to flat while
the leg is STILL OPEN at the broker. PR #141 taught `_build_live_legs` to emit a
single leg; nothing then stopped LIVE + CE_ONLY from reaching it.

Contract proven here:
  * LIVE  + CE_ONLY / PE_ONLY -> rejected, SINGLE_LEG_LIVE_BLOCKED, no broker call
  * LIVE  + STRADDLE          -> NOT rejected by this guard (reaches _live_entry)
  * PAPER + CE_ONLY / PE_ONLY -> unchanged, fully supported
  * the guard runs BEFORE _build_live_legs and before any submission
  * EXIT is never guarded — an open single-leg position must always be flattenable
"""
from __future__ import annotations

import ast
import inspect
import pathlib

import pytest

from app.services.execution_service import ExecutionService
from app.strategy.types import OptionType


class _Adapter:
    """Records PAPER calls so 'unchanged' is proven, not assumed."""

    def __init__(self):
        self.opened, self.closed = [], []

    async def open_strategy_trade(self, **kw):
        self.opened.append(kw)
        return "PAPER_OPENED"

    async def close_strategy_trade(self, **kw):
        self.closed.append(kw)
        return "PAPER_CLOSED"


class _Runner:
    def __init__(self):
        self.paper_execution_adapter = _Adapter()


def _svc(*, live: bool) -> tuple[ExecutionService, list]:
    """ExecutionService with the LIVE/PAPER selector and E-Stop stubbed, and
    _live_entry replaced by a spy — reaching the spy means the guard let it past."""
    svc = ExecutionService.__new__(ExecutionService)
    svc._runner = _Runner()
    svc._is_live = lambda: live
    svc._emergency_stopped = lambda: False
    reached: list = []

    async def _spy_live_entry(**kw):
        reached.append(kw)
        return "LIVE_ENTRY_REACHED"

    svc._live_entry = _spy_live_entry

    async def _spy_live_exit(**kw):
        reached.append(("EXIT", kw))
        return "LIVE_EXIT_REACHED"

    svc._live_exit = _spy_live_exit
    return svc, reached


# ── LIVE single-leg: rejected ──────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE, "CE", "PE"])
async def test_live_single_leg_entry_is_rejected(opt):
    svc, reached = _svc(live=True)
    res = await svc.execute_entry(option_type=opt, label="S5")

    assert res.accepted is False
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert res.raw["blockers"] == ["SINGLE_LEG_LIVE_NOT_CERTIFIED"]
    assert not reached, "guard must reject BEFORE _live_entry (and thus any broker call)"
    assert not svc._runner.paper_execution_adapter.opened, \
        "a blocked LIVE entry must NEVER silently fall back to PAPER"


@pytest.mark.asyncio
async def test_live_rejection_message_names_the_mode_and_the_way_out():
    svc, _ = _svc(live=True)
    res = await svc.execute_entry(option_type=OptionType.PE)
    assert "PE_ONLY" in res.message and "PAPER" in res.message and "BOTH" in res.message


# ── LIVE straddle: untouched ───────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.STR, "STR", None])
async def test_live_straddle_is_not_rejected_by_this_guard(opt):
    svc, reached = _svc(live=True)
    res = await svc.execute_entry(option_type=opt, label="S3")
    assert res == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1, "STRADDLE must reach the normal LIVE entry path"


@pytest.mark.asyncio
async def test_live_entry_without_an_option_type_kwarg_is_unaffected():
    """Every pre-Fix-B caller omits option_type entirely — must behave as before."""
    svc, reached = _svc(live=True)
    assert await svc.execute_entry(label="S3") == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1


# ── PAPER: fully supported, unchanged ──────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE, OptionType.STR, None])
async def test_paper_entry_is_unchanged_for_every_mode(opt):
    svc, reached = _svc(live=False)
    res = await svc.execute_entry(option_type=opt, label="S5")
    assert res == "PAPER_OPENED"
    assert len(svc._runner.paper_execution_adapter.opened) == 1
    assert svc._runner.paper_execution_adapter.opened[0]["option_type"] is opt
    assert not reached


@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE])
async def test_paper_single_leg_reaches_the_adapter_with_its_instrument(opt):
    """PAPER CE_ONLY/PE_ONLY must stay fully functional — the guard is LIVE-only."""
    svc, _ = _svc(live=False)
    await svc.execute_entry(option_type=opt, strike_label="S5", effective_price=200.0)
    call = svc._runner.paper_execution_adapter.opened[0]
    assert call["option_type"] is opt and call["effective_price"] == 200.0


# ── Exits are never guarded ────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE])
async def test_live_single_leg_exit_is_NOT_blocked(opt):
    """Guarding exits would trap an already-open single-leg position at the broker."""
    svc, reached = _svc(live=True)
    assert await svc.execute_exit(option_type=opt, trade_id="T1") == "LIVE_EXIT_REACHED"
    assert reached and reached[0][0] == "EXIT"


# ── Ordering / structural guarantees ───────────────────────────────────────────

def test_guard_precedes_live_entry_dispatch_in_source_order():
    src = inspect.getsource(ExecutionService.execute_entry)
    assert src.index("SINGLE_LEG_LIVE_NOT_CERTIFIED") < src.index("self._live_entry("), \
        "the guard must be evaluated before the LIVE entry dispatch"
    assert src.index("if not self._is_live():") < src.index("SINGLE_LEG_LIVE_NOT_CERTIFIED"), \
        "the PAPER short-circuit must come first, so PAPER never sees the guard"


def test_guard_returns_before_reaching_build_live_legs_or_any_submit():
    """_build_live_legs (order construction) and submission live under _live_entry.
    Proven structurally: execute_entry never calls them, so returning before
    _live_entry provably precedes both."""
    # AST, not substring: the guard's own comment names _build_live_legs.
    tree = ast.parse(pathlib.Path(
        "app/services/execution_service.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute_entry")
    called = {n.func.attr for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    for callee in ("_build_live_legs", "_live_two_leg", "place_order", "submit"):
        assert callee not in called, f"execute_entry unexpectedly calls {callee} directly"

    live_fn = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.AsyncFunctionDef) and n.name == "_live_entry")
    live_called = {n.func.attr for n in ast.walk(live_fn)
                   if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "_live_two_leg" in live_called, \
        "order construction is under _live_entry as assumed — re-verify guard placement"


def test_guard_is_a_single_early_return_not_a_conditional_mutation():
    """AST: the guard body must be exactly a log + a return — no state writes."""
    tree = ast.parse(pathlib.Path(
        "app/services/execution_service.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute_entry")
    guard = next(n for n in ast.walk(fn) if isinstance(n, ast.If)
                 and any("SINGLE_LEG_LIVE_NOT_CERTIFIED" in ast.dump(c) for c in n.body))
    kinds = {type(stmt).__name__ for stmt in guard.body}
    assert kinds <= {"Expr", "Return"}, f"guard body must not mutate state, got {kinds}"
    assert any(isinstance(s, ast.Return) for s in guard.body)


def test_blocker_doc_exists_and_is_referenced_from_the_guard():
    doc = pathlib.Path("../docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md")
    assert doc.exists(), "the guard's rationale doc must not be deleted while it stands"
    assert "BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION" in inspect.getsource(
        ExecutionService.execute_entry)


def test_reconciliation_was_not_modified():
    """C6 itself is explicitly out of scope for this change."""
    src = pathlib.Path("app/strategy/strategy_runner.py").read_text(encoding="utf-8")
    assert "strike.ep = ce_avg + pe_avg" in src, \
        "reconciliation must remain untouched in this change"
