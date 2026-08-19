"""C6 supervised single-leg LIVE validation gate — BRANCH-ONLY contract.

Branch: c6-single-leg-live-validation. Companion to test_single_leg_live_blocked.py,
which pins the NORMAL (unauthorized) behavior and must keep passing unchanged.

Proven here:
  * NORMAL (no authorization)      -> CE_ONLY / PE_ONLY LIVE rejected, SINGLE_LEG_LIVE_BLOCKED
  * SUPERVISED_VALIDATION          -> CE_ONLY / PE_ONLY, 1 lot, 1 strike, flat -> allowed
  * constraints                    -> 2 lots / 2 strikes / concurrent / bad shape -> BLOCKED
  * STRADDLE                       -> never touches this gate, in either state
  * safety gates                   -> the gate cannot bypass readiness / kill switch /
                                      capability / session / reconciliation / risk /
                                      E-Stop, structurally proven
  * exits                          -> never blocked; the gate only logs
  * authorization                  -> phrase-gated, in-memory, expiring, fail-closed,
                                      unreachable from trading configuration
"""
from __future__ import annotations

import ast
import inspect
import pathlib
import time
from datetime import datetime, timedelta

import pytest

from app.services import c6_validation_gate as gate
from app.services.execution_service import ExecutionService
from app.strategy.types import OptionType, TradeDirection

PHRASE = gate.AUTHORIZATION_PHRASE


# ── Fixtures / doubles ────────────────────────────────────────────────────────
class _Adapter:
    def __init__(self):
        self.opened, self.closed = [], []

    async def open_strategy_trade(self, **kw):
        self.opened.append(kw)
        return "PAPER_OPENED"

    async def close_strategy_trade(self, **kw):
        self.closed.append(kw)
        return "PAPER_CLOSED"


class _Leg:
    def __init__(self, lots): self.lots = lots


class _Cfg:
    def __init__(self, lots): self.long = _Leg(lots); self.short = _Leg(lots); self.strikes = []


class _Trade:
    def __init__(self, label="S3", active=True):
        self.strike_label = label
        self.is_active = active
        self.trade_id = "T1"
        self.option_type = OptionType.CE
        self.direction = "SHORT"


class _State:
    def __init__(self, trades): self.active_trades = list(trades)


class _Runner:
    def __init__(self, *, lots=1, trades=()):
        self.paper_execution_adapter = _Adapter()
        self.config = _Cfg(lots)
        self.state = _State(trades)


def _svc(*, live: bool, lots: int = 1, trades=()) -> tuple[ExecutionService, list]:
    svc = ExecutionService.__new__(ExecutionService)
    svc._runner = _Runner(lots=lots, trades=trades)
    svc._is_live = lambda: live
    svc._emergency_stopped = lambda: False
    reached: list = []

    async def _spy_live_entry(**kw):
        reached.append(kw)
        return "LIVE_ENTRY_REACHED"

    async def _spy_live_exit(**kw):
        reached.append(("EXIT", kw))
        return "LIVE_EXIT_REACHED"

    svc._live_entry = _spy_live_entry
    svc._live_exit = _spy_live_exit
    return svc, reached


@pytest.fixture(autouse=True)
def _blocked_by_default():
    """Every test starts and ends in the BLOCKED state — authorization never leaks
    between tests, exactly as it must never leak across a restart."""
    gate.revoke(operator="test-setup")
    yield
    gate.revoke(operator="test-teardown")


def _authorize():
    return gate.authorize(phrase=PHRASE, operator="tester", reason="unit test")


async def _entry(svc, *, opt, label="S3", long=False):
    return await svc.execute_entry(
        option_type=opt, label=label,
        direction=TradeDirection.LONG if long else TradeDirection.SHORT)


# ── NORMAL mode: the main-branch contract, unchanged ──────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE])
async def test_normal_mode_single_leg_live_is_blocked(opt):
    svc, reached = _svc(live=True)
    res = await _entry(svc, opt=opt)
    assert res.accepted is False
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert res.raw["blockers"] == ["SINGLE_LEG_LIVE_NOT_CERTIFIED"]
    assert gate.REASON_NOT_AUTHORIZED in res.raw["c6Validation"]["blockers"]
    assert not reached, "must reject before _live_entry — no leg construction, no submit"
    assert not svc._runner.paper_execution_adapter.opened, "must never fall back to PAPER"


def test_default_status_is_blocked_on_a_fresh_process():
    assert gate.status() == gate.STATUS_BLOCKED
    assert gate.is_authorized() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.STR, "STR", None])
async def test_normal_mode_straddle_reaches_the_production_path(opt):
    svc, reached = _svc(live=True)
    assert await _entry(svc, opt=opt) == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1


# ── SUPERVISED_VALIDATION: the narrow window ──────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE])
@pytest.mark.parametrize("long", [False, True])
async def test_validation_mode_allows_one_lot_one_strike(opt, long):
    _authorize()
    svc, reached = _svc(live=True, lots=1)
    assert await _entry(svc, opt=opt, long=long) == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1, "an authorized 1-lot/1-strike single leg reaches LIVE entry"
    assert reached[0]["option_type"] in ("CE", "PE")


def test_readiness_reports_exactly_the_two_required_status_strings():
    """§6 — the operator must never have to read source to know the state.
    Behavioral: status() is BLOCKED unauthorized, SUPERVISED_VALIDATION authorized.
    Structural: /api/v1/live/readiness publishes that SAME value as c6SingleLegLive."""
    assert gate.status() == "BLOCKED"
    _authorize()
    assert gate.status() == "SUPERVISED_VALIDATION"
    gate.revoke(operator="tester")
    assert gate.status() == "BLOCKED"

    tree = ast.parse(pathlib.Path(
        "app/routes/live_readiness_routes.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "live_readiness")
    assigns = {ast.unparse(a.targets[0]): ast.unparse(a.value)
               for a in ast.walk(fn) if isinstance(a, ast.Assign)}
    assert assigns.get("verdict['c6SingleLegLive']") == "_c6_status()", \
        "readiness must publish the gate's own status(), not a re-derived value"
    assert assigns.get("verdict['c6SingleLegValidation']") == "authorization_state()"


def test_validation_status_is_visible_and_names_the_constraints():
    _authorize()
    st = gate.authorization_state()
    assert st["status"] == gate.STATUS_SUPERVISED_VALIDATION
    assert st["constraints"]["maxLots"] == 1
    assert st["constraints"]["maxConcurrentPositions"] == 1
    assert sorted(st["constraints"]["shapes"]) == ["CE", "PE"]
    assert "_expires_monotonic" not in st


# ── Constraints ───────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("lots", [2, 5, 0, -1])
async def test_multi_lot_is_blocked_even_when_authorized(lots):
    _authorize()
    svc, reached = _svc(live=True, lots=lots)
    res = await _entry(svc, opt=OptionType.CE)
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert not reached
    codes = res.raw["c6Validation"]["blockers"]
    assert gate.REASON_LOT_LIMIT in codes


@pytest.mark.asyncio
async def test_a_second_simultaneous_position_is_blocked():
    """One live position at a time — a second single leg is refused while one is open."""
    _authorize()
    svc, reached = _svc(live=True, lots=1, trades=[_Trade("S3")])
    res = await _entry(svc, opt=OptionType.PE, label="S3")
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert gate.REASON_CONCURRENT in res.raw["c6Validation"]["blockers"]
    assert not reached


@pytest.mark.asyncio
async def test_a_second_strike_is_blocked_while_another_strike_is_open():
    """One strike at a time — a different strike is refused too."""
    _authorize()
    svc, reached = _svc(live=True, lots=1, trades=[_Trade("S2")])
    res = await _entry(svc, opt=OptionType.CE, label="S4")
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert gate.REASON_CONCURRENT in res.raw["c6Validation"]["blockers"]
    assert res.raw["c6Validation"]["openPositions"] == ["S2"]
    assert not reached


@pytest.mark.asyncio
async def test_a_closed_trade_does_not_block():
    _authorize()
    svc, reached = _svc(live=True, lots=1, trades=[_Trade("S2", active=False)])
    assert await _entry(svc, opt=OptionType.CE) == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1


@pytest.mark.parametrize("shape", ["STR", "BOTH", "", None, "ce", "XX", 7])
def test_unknown_or_invalid_shape_is_never_allowed(shape):
    _authorize()
    d = gate.evaluate_entry(option_type=shape, lots=1, label="S3", open_strike_labels=[])
    assert d["allowed"] is False
    assert gate.REASON_INVALID_SHAPE in d["blockers"]


@pytest.mark.parametrize("lots", [None, "1", 1.0, True])
def test_unreadable_lots_fail_closed(lots):
    _authorize()
    d = gate.evaluate_entry(option_type="CE", lots=lots, label="S3", open_strike_labels=[])
    assert d["allowed"] is False
    assert gate.REASON_LOTS_UNKNOWN in d["blockers"]


def test_unreadable_runner_state_fails_closed():
    _authorize()
    d = gate.evaluate_entry(option_type="CE", lots=1, label="S3", open_strike_labels=None)
    assert d["allowed"] is False
    assert gate.REASON_STATE_UNREADABLE in d["blockers"]


@pytest.mark.asyncio
async def test_a_broken_runner_fails_closed_not_open():
    _authorize()
    svc, reached = _svc(live=True, lots=1)
    del svc._runner.state          # unreadable active trades
    del svc._runner.config         # unresolvable lots
    res = await _entry(svc, opt=OptionType.CE)
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert not reached


@pytest.mark.asyncio
async def test_straddle_never_enters_the_validation_gate_even_when_authorized():
    """Hard regression boundary: STRADDLE uses the exact production path."""
    _authorize()
    svc, reached = _svc(live=True, lots=5, trades=[_Trade("S1"), _Trade("S2")])
    assert await _entry(svc, opt=OptionType.STR) == "LIVE_ENTRY_REACHED"
    assert len(reached) == 1, "no lot / concurrency / shape constraint applies to STRADDLE"
    assert "c6Validation" not in str(reached[0])


# ── Authorization mechanics ───────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["", "authorize", PHRASE.lower(), PHRASE + "!", None, 1,
                                 "CE_ONLY", "SUPERVISED_VALIDATION"])
def test_authorization_requires_the_exact_phrase(bad):
    with pytest.raises(ValueError):
        gate.authorize(phrase=bad, operator="tester", reason="x")
    assert gate.status() == gate.STATUS_BLOCKED


@pytest.mark.parametrize("kw", [{"operator": None}, {"operator": "  "}, {"reason": None},
                                {"reason": ""}])
def test_authorization_requires_operator_and_reason(kw):
    args = {"phrase": PHRASE, "operator": "tester", "reason": "x"} | kw
    with pytest.raises(ValueError):
        gate.authorize(**args)
    assert gate.status() == gate.STATUS_BLOCKED


def test_revoke_returns_to_blocked_immediately():
    _authorize()
    assert gate.status() == gate.STATUS_SUPERVISED_VALIDATION
    gate.revoke(operator="tester")
    assert gate.status() == gate.STATUS_BLOCKED


def test_authorization_ttl_is_sixty_minutes():
    """Operator-set bound. A supervised test is minutes; 60m is the forget-to-revoke
    backstop, not a working window."""
    assert gate.AUTH_TTL_SEC == 60 * 60 == 3600
    st = _authorize()
    assert st["constraints"]["authTtlSec"] == 3600

    authorized_at = datetime.fromisoformat(st["authorizedAt"])
    expires_at = datetime.fromisoformat(st["expiresAt"])
    assert (expires_at - authorized_at) == timedelta(minutes=60)


def test_authorization_is_still_live_just_before_the_ttl_and_dead_just_after():
    _authorize()
    # The stored value is the DEADLINE. Fresh grant -> ~AUTH_TTL_SEC of runway left.
    assert gate.AUTH_TTL_SEC - 5 < gate._auth["_expires_monotonic"] - time.monotonic() \
        <= gate.AUTH_TTL_SEC

    gate._auth["_expires_monotonic"] = time.monotonic() + 30    # 59m30s elapsed
    assert gate.is_authorized() is True
    assert gate.status() == gate.STATUS_SUPERVISED_VALIDATION

    gate._auth["_expires_monotonic"] = time.monotonic() - 1     # 60m01s elapsed
    assert gate.is_authorized() is False
    assert gate.status() == gate.STATUS_BLOCKED
    assert gate.authorization_state()["expired"] is True


@pytest.mark.asyncio
async def test_an_expired_authorization_blocks_a_single_leg_live_entry():
    """Expiry is not cosmetic — it must actually fail the entry closed."""
    _authorize()
    gate._auth["_expires_monotonic"] = time.monotonic() - 1
    svc, reached = _svc(live=True, lots=1)
    res = await _entry(svc, opt=OptionType.CE)
    assert res.error_code == "SINGLE_LEG_LIVE_BLOCKED"
    assert gate.REASON_NOT_AUTHORIZED in res.raw["c6Validation"]["blockers"]
    assert not reached


def test_authorization_is_process_memory_only_and_never_persisted():
    """A restart / redeploy must land in BLOCKED. Structurally: the module never
    writes a file, never touches the DB, and holds no env-var read."""
    src = pathlib.Path("app/services/c6_validation_gate.py").read_text(encoding="utf-8")
    code = ast.unparse(ast.parse(src))
    for banned in ("write_text", "open(", "json.dump", "os.environ", "getenv",
                   "aiosqlite", "save_", "execute("):
        assert banned not in code, f"authorization must not persist via {banned}"


def test_authorization_is_unreachable_from_trading_configuration():
    """Nothing in the strategy config, opening trade mode or execution mode can
    authorize: the ONLY writer of the auth record is authorize()/revoke()."""
    src = pathlib.Path("app/services/c6_validation_gate.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    writers = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "update" and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == "_auth":
            fn = next(f for f in ast.walk(tree)
                      if isinstance(f, ast.FunctionDef) and node in ast.walk(f))
            writers.add(fn.name)
    assert writers == {"authorize", "revoke"}, f"unexpected authorization writers: {writers}"

    callers = [n for n in ast.walk(ast.parse(pathlib.Path(
        "app/services/execution_service.py").read_text(encoding="utf-8")))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id in ("authorize", "revoke")]
    assert not callers, "the execution path must never be able to authorize itself"


# ── Existing safety gates are NOT bypassed ────────────────────────────────────
@pytest.mark.asyncio
async def test_emergency_stop_still_freezes_an_authorized_validation_entry():
    _authorize()
    svc, reached = _svc(live=True, lots=1)
    svc._emergency_stopped = lambda: True
    res = await _entry(svc, opt=OptionType.CE)
    assert res.error_code == "EMERGENCY_STOP"
    assert not reached


def test_validation_gate_runs_before_the_live_entry_dispatch_so_every_gate_still_applies():
    """readiness / kill switch / capability / broker session / risk / reconciliation
    all live UNDER _live_entry -> _live_two_leg -> _readiness_ok + live_execution_service.
    The validation gate only decides whether _live_entry is CALLED — it cannot weaken
    anything inside it. Proven structurally, not by comment."""
    tree = ast.parse(pathlib.Path(
        "app/services/execution_service.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute_entry")
    called = {n.func.attr for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "_live_entry" in called
    for gated in ("_readiness_ok", "_live_two_leg", "_build_live_legs", "place_order"):
        assert gated not in called, f"execute_entry must not reach {gated} directly"


def test_the_validation_gate_touches_no_other_gate():
    """The gate module must not IMPORT any other LIVE control — it cannot weaken,
    read or re-decide the kill switch, readiness, capability, arm, risk,
    reconciliation, the broker or the execution router. Its only import from the app
    is resolve_lots (the same lot authority the leg builder uses)."""
    tree = ast.parse(pathlib.Path(
        "app/services/c6_validation_gate.py").read_text(encoding="utf-8"))
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            imported.update(f"{n.module}.{a.name}" for a in n.names)
        elif isinstance(n, ast.Import):
            imported.update(a.name for a in n.names)
    assert {i for i in imported if i.startswith("app.")} == {"app.strategy.config.resolve_lots"}
    for other in ("kill_switch", "live_readiness", "live_capability", "live_risk",
                  "live_reconciliation", "live_execution_service", "zerodha",
                  "execution_orchestrator", "live_execution_arm", "db."):
        assert not any(other in i for i in imported), \
            f"validation gate must not import {other}"


def test_the_gate_never_touches_straddle_construction():
    """The only production file the branch changes in the entry path is
    execution_service.execute_entry, and only in the CE/PE branch."""
    src = pathlib.Path("app/services/execution_service.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute_entry")
    guard = next(n for n in ast.walk(fn) if isinstance(n, ast.If)
                 and any(isinstance(t, ast.Constant) and t.value == "CE"
                         for t in ast.walk(n.test)))
    assert "decide_single_leg_entry" in ast.dump(guard), \
        "the validation decision must be scoped inside the CE/PE branch"

    legs = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "_build_live_legs")
    assert "c6_validation_gate" not in ast.dump(legs), \
        "leg construction must be untouched by the validation branch"


# ── Exits ─────────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, True])
async def test_validation_position_can_always_be_exited(authorized):
    """No validation exit blocker, in either state — trapping a real position is
    strictly worse than the bug the blocker exists to prevent."""
    if authorized:
        _authorize()
    svc, reached = _svc(live=True, lots=1, trades=[_Trade("S3")])
    assert await svc.execute_exit(trade_id="T1", label="S3",
                                  exit_reason="TEST") == "LIVE_EXIT_REACHED"
    assert reached and reached[0][0] == "EXIT"


@pytest.mark.asyncio
async def test_exit_logging_cannot_break_an_exit():
    svc, reached = _svc(live=True)
    del svc._runner.state
    assert await svc.execute_exit(trade_id="NOPE") == "LIVE_EXIT_REACHED"


def test_execute_exit_has_no_validation_gate():
    src = inspect.getsource(ExecutionService.execute_exit)
    assert "decide_single_leg_entry" not in src
    assert "return self._result(" not in src, "execute_exit must not gain a rejection path"


# ── PAPER is untouched ────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, True])
@pytest.mark.parametrize("opt", [OptionType.CE, OptionType.PE, OptionType.STR, None])
async def test_paper_is_unchanged_in_both_states(authorized, opt):
    if authorized:
        _authorize()
    svc, reached = _svc(live=False, lots=9, trades=[_Trade("S1")])
    assert await _entry(svc, opt=opt) == "PAPER_OPENED"
    assert svc._runner.paper_execution_adapter.opened[0]["option_type"] is opt
    assert not reached
