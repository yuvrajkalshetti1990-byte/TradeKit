"""Operator Square Off All — on-demand flatten that does NOT stop the engine.

Pins the contract of app/services/square_off_service:

  * scope ALL → "account" (strategy + manual), STRATEGY → "strategy" (manual left open);
  * the engine is never stopped and no MTM halt flag is set — this only closes positions;
  * LIVE reports EXIT_SUBMITTED, never "closed" (the poller books the close from fills);
  * partial failure is surfaced, never swallowed;
  * manual rows are NOT stamped as MTM halts;
  * guards: unknown scope, no runner, engine stopped, unreadable routing mode (fail-closed).

Also guards the reuse contract: the MTM defaults in _mtm_squareoff_scope must stay
byte-identical, and ExitCoordinator._square_off_all must remain untouched by this path.

Offline; no broker call; no real order.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.services.square_off_service import SquareOffError, square_off_all


class _FakeRunner:
    def __init__(self, *, live=False, engine_running=True, counts=None, mode_raises=False):
        self.index_name = "NIFTY"
        self.state = SimpleNamespace(engine_running=engine_running)
        self._live = live
        self._mode_raises = mode_raises
        self._counts = counts or {
            "strategy_closed": 2, "strategy_failed": 0,
            "manual_closed": 1, "manual_skipped": 0, "is_partial": False,
        }
        self.calls = []
        self.stopped = False          # nothing here may ever stop the engine

    def _selected_is_live(self):
        if self._mode_raises:
            raise RuntimeError("orchestrator unreadable")
        return self._live

    async def _mtm_squareoff_scope(self, scope, reason, **kwargs):
        self.calls.append({"scope": scope, "reason": reason, **kwargs})
        return self._counts


# ── Scope mapping ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_scope_all_maps_to_account():
    r = _FakeRunner()
    out = await square_off_all(r, "ALL")
    assert r.calls[0]["scope"] == "account"      # strategy + manual
    assert out["scope"] == "ALL"
    assert out["strategyClosed"] == 2 and out["manualClosed"] == 1


@pytest.mark.asyncio
async def test_scope_strategy_maps_to_strategy_only():
    r = _FakeRunner(counts={"strategy_closed": 2, "strategy_failed": 0,
                            "manual_closed": 0, "manual_skipped": 0, "is_partial": False})
    out = await square_off_all(r, "STRATEGY")
    assert r.calls[0]["scope"] == "strategy"     # manual/QTP deliberately untouched
    assert out["manualClosed"] == 0


@pytest.mark.asyncio
async def test_scope_is_case_insensitive_and_defaults_to_all():
    r = _FakeRunner()
    assert (await square_off_all(r, "all"))["scope"] == "ALL"
    assert (await square_off_all(r, ""))["scope"] == "ALL"


@pytest.mark.asyncio
async def test_unknown_scope_rejected():
    with pytest.raises(SquareOffError) as e:
        await square_off_all(_FakeRunner(), "EVERYTHING")
    assert e.value.code == "INVALID_SCOPE"


# ── Engine stays running; manual rows not MTM-stamped ────────────────────────

@pytest.mark.asyncio
async def test_engine_is_never_stopped():
    r = _FakeRunner()
    await square_off_all(r, "ALL")
    assert r.stopped is False
    assert r.state.engine_running is True


@pytest.mark.asyncio
async def test_manual_exit_reason_is_operator_not_mtm():
    r = _FakeRunner()
    await square_off_all(r, "ALL")
    call = r.calls[0]
    for key in ("manual_single_exit_reason", "manual_matching_exit_reason"):
        assert "MTM" not in call[key], f"{key} must not file an operator action as an MTM halt"
        assert call[key] == "OPERATOR_SQUARE_OFF"
    assert call["log_event"] == "OPERATOR_SQUAREOFF_ALL"


# ── PAPER vs LIVE semantics ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_paper_reports_closed():
    out = await square_off_all(_FakeRunner(live=False), "ALL")
    assert out["mode"] == "PAPER" and out["resultSemantics"] == "CLOSED"


@pytest.mark.asyncio
async def test_live_reports_exit_submitted_not_closed():
    # The close is booked from broker fills by the poller — claiming "closed" here
    # would assert a settled real-money position we have not been told about.
    out = await square_off_all(_FakeRunner(live=True), "ALL")
    assert out["mode"] == "LIVE" and out["resultSemantics"] == "EXIT_SUBMITTED"


# ── Failure reporting + guards ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_partial_failure_is_surfaced():
    r = _FakeRunner(counts={"strategy_closed": 1, "strategy_failed": 1,
                            "manual_closed": 0, "manual_skipped": 2, "is_partial": True})
    out = await square_off_all(r, "ALL")
    assert out["isPartial"] is True
    assert out["strategyFailed"] == 1 and out["manualSkipped"] == 2


@pytest.mark.asyncio
async def test_no_runner_rejected():
    with pytest.raises(SquareOffError) as e:
        await square_off_all(None, "ALL")
    assert e.value.code == "ENGINE_NOT_RUNNING"


@pytest.mark.asyncio
async def test_stopped_engine_rejected():
    with pytest.raises(SquareOffError) as e:
        await square_off_all(_FakeRunner(engine_running=False), "ALL")
    assert e.value.code == "ENGINE_NOT_RUNNING"


@pytest.mark.asyncio
async def test_unreadable_mode_fails_closed():
    r = _FakeRunner(mode_raises=True)
    with pytest.raises(SquareOffError) as e:
        await square_off_all(r, "ALL")
    assert e.value.code == "MODE_UNREADABLE"
    assert r.calls == [], "must not square off when the PAPER/LIVE mode is unknown"


# ── Reuse contract: don't disturb what already works ─────────────────────────

def test_mtm_labelling_defaults_unchanged():
    """MTM callers pass none of the new kwargs — their strings must be byte-identical."""
    from app.strategy.mtm_supervisor import MtmSupervisor
    sig = inspect.signature(MtmSupervisor._mtm_squareoff_scope)
    assert sig.parameters["manual_single_exit_reason"].default is None
    assert sig.parameters["manual_matching_exit_reason"].default is None
    assert sig.parameters["log_event"].default == "MTM_HALT_SQUAREOFF"
    src = inspect.getsource(MtmSupervisor._mtm_squareoff_scope)
    assert 'or f"MTM_{scope.upper()}_HALT"' in src
    assert 'or f"MTM_HALT_{reason}"' in src


def test_square_off_service_does_not_use_exit_coordinator_path():
    """ExitCoordinator._square_off_all is strategy-only, has no zero-price guard and
    returns None. It stays owned by engine-stop; this service must not call it."""
    import app.services.square_off_service as svc
    src = inspect.getsource(svc)
    assert "_square_off_all(" not in src.replace("async def square_off_all(", "")
    assert "_live_square_off_all" not in src
