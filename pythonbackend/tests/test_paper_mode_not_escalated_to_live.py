"""Regression tests — an operator's PAPER selection must never self-escalate to LIVE.

Root cause being guarded (2026-07-14, production):
  live_preparation.has_active_positions() returned True for ANY runtime active trade.
  A PAPER trade (no broker order behind it) therefore read as "unresolved LIVE broker
  exposure", and execution_orchestrator's EXEC_MODE_INVARIANT_HEAL forced
  SELECTED PAPER → LIVE on the next ~20s tick:

    EXEC_SELECTED_MODE_SET   | mode=PAPER | by=OPERATOR
    EXEC_MODE_INVARIANT_HEAL | reasons=['OPEN_LIVE_POSITIONS']
                             | evidence={'openPositions': True, 'openOrders': 0}
    EXEC_SELECTED_MODE_SET   | mode=LIVE  | by=AUTO_ORCHESTRATOR_INVARIANT

  openOrders=0 is the proof: exposure was asserted with ZERO live broker orders behind
  it. The operator could not keep PAPER, and a simulated session silently began routing
  real Zerodha orders.

Fix: exposure is now BROKER-BACKED — an active trade counts only if a live_orders row
exists for its trade_id (live_orders is written only when an order is truly sent to a
broker; a PAPER trade never has one). trades.execution_mode is NOT usable for this:
broker-routed trades are still stamped PAPER in that column.

The safety invariant the heal exists for is PRESERVED and tested here: a REAL open
broker position must still force LIVE, because routing its exit to PAPER would
fake-close a real position.

All offline; no broker call.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import pytest_asyncio


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "paper_escalation.db")
    await dbase.init_db()
    return dbase


@pytest.fixture(autouse=True)
def _reset_cache():
    """The broker-backed set is module state — never leak it between tests."""
    import app.services.live_preparation as prep
    prep._broker_backed_trade_ids = None
    yield
    prep._broker_backed_trade_ids = None


class _Trade:
    def __init__(self, trade_id: str):
        self.trade_id = trade_id
        self.is_active = True


class _State:
    def __init__(self, trades):
        self.active_trades = list(trades)
        self.engine_running = True


class _Runner:
    def __init__(self, trades):
        self.state = _State(trades)


def _install_runner(monkeypatch, trades):
    import app.services.live_preparation as prep
    monkeypatch.setattr(prep, "_get_runner", lambda _idx: _Runner(trades))


async def _insert_live_order(*, oid: str, trade_id: str | None = None,
                             execution_id: str | None = None,
                             status: str = "FILLED") -> None:
    """A live_orders row = an order genuinely routed to a broker."""
    from db.database import get_db_connection

    now = datetime.now(timezone.utc).isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_orders
               (id, trade_id, execution_id, status, execution_broker, broker_symbol,
                order_side, transaction_type, requested_qty, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (oid, trade_id, execution_id, status, "ZERODHA", "NIFTY2671424050CE",
             "SELL", "SELL", 75, now, now),
        )
        await db.commit()


# ── 1. THE BUG: a PAPER position must not be LIVE exposure ───────────────────

@pytest.mark.asyncio
async def test_paper_trade_is_not_live_exposure(db_ready, monkeypatch):
    """An active trade with NO live_orders row is a PAPER position. It must not block
    PAPER routing, and must not trigger the invariant heal. This is the exact
    production state: openPositions=True while openOrders=0."""
    from app.services.live_preparation import unresolved_live_exposure

    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_paper01")])

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is False, (
        f"A PAPER trade must NOT be unresolved LIVE exposure. Got: {result}")
    assert "OPEN_LIVE_POSITIONS" not in result["reasons"]
    assert result["evidence"]["openPositions"] is False


# ── 2. THE SAFETY PROPERTY: a real broker position still forces LIVE ─────────

@pytest.mark.asyncio
async def test_broker_backed_position_still_blocks_paper(db_ready, monkeypatch):
    """A trade WITH a live_orders row is a real open broker position. Switching to PAPER
    would route its exit to the PAPER adapter and fake-close it — still forbidden."""
    from app.services.live_preparation import unresolved_live_exposure

    await _insert_live_order(oid="lo-1", trade_id="NIFTY_SHORT_live01")
    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_live01")])

    result = await unresolved_live_exposure("NIFTY")

    assert result["blocked"] is True, (
        f"A real broker-backed position MUST block PAPER. Got: {result}")
    assert "OPEN_LIVE_POSITIONS" in result["reasons"]
    assert result["evidence"]["openPositions"] is True


@pytest.mark.asyncio
async def test_mixed_paper_and_live_positions_block(db_ready, monkeypatch):
    """One broker-backed trade among paper trades is enough to block PAPER."""
    from app.services.live_preparation import unresolved_live_exposure

    await _insert_live_order(oid="lo-2", trade_id="NIFTY_SHORT_live02")
    _install_runner(monkeypatch, [
        _Trade("NIFTY_SHORT_paper02"),
        _Trade("NIFTY_SHORT_live02"),
    ])

    result = await unresolved_live_exposure("NIFTY")
    assert result["blocked"] is True
    assert "OPEN_LIVE_POSITIONS" in result["reasons"]


@pytest.mark.asyncio
async def test_execution_id_link_alone_blocks_paper(db_ready, monkeypatch):
    """``_link_legs_to_trade`` is best-effort and can fail (LIVE_LINK_ORDER_FAILED),
    leaving live_orders.trade_id NULL on a REAL open broker position. The execution_id
    stamp is the second, independent link — it alone must still prove broker exposure,
    or a real position would be mistaken for paper and its exit fake-closed."""
    import app.services.live_preparation as prep
    from app.services.live_preparation import unresolved_live_exposure

    # Broker order exists with an execution_id, but the trade_id link never landed.
    await _insert_live_order(oid="lo-5", trade_id=None, execution_id="exec-abc")
    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_live05")])

    async def _exec_id(tid):
        return "exec-abc" if tid == "NIFTY_SHORT_live05" else None

    monkeypatch.setattr("db.live_models.get_trade_execution_id", _exec_id)

    result = await unresolved_live_exposure("NIFTY")

    assert prep.has_active_positions("NIFTY") is True
    assert result["blocked"] is True, (
        f"execution_id linkage alone must prove broker exposure. Got: {result}")
    assert "OPEN_LIVE_POSITIONS" in result["reasons"]


# ── 3. Fail-closed behaviour ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_has_active_positions_fails_closed_before_first_refresh(monkeypatch):
    """Startup window: the broker-backed set has never been computed. An active trade
    must be treated as a real position (fail CLOSED), never as paper."""
    import app.services.live_preparation as prep

    prep._broker_backed_trade_ids = None
    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_unknown")])

    assert prep.has_active_positions("NIFTY") is True


@pytest.mark.asyncio
async def test_unreadable_linkage_fails_closed(db_ready, monkeypatch):
    """If the broker linkage cannot be read, every active trade is treated as
    broker-backed — never silently downgraded to paper."""
    import app.services.live_preparation as prep

    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_dberr")])

    async def _boom(_tid):
        raise RuntimeError("db down")

    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _boom)

    backed = await prep.refresh_broker_backed_positions("NIFTY")
    assert backed == {"NIFTY_SHORT_dberr"}
    assert prep.has_active_positions("NIFTY") is True


@pytest.mark.asyncio
async def test_no_active_trades_is_not_exposure(db_ready, monkeypatch):
    """Flat runtime → no position exposure, regardless of history."""
    import app.services.live_preparation as prep

    await _insert_live_order(oid="lo-3", trade_id="NIFTY_SHORT_closed")
    _install_runner(monkeypatch, [])

    await prep.refresh_broker_backed_positions("NIFTY")
    assert prep.has_active_positions("NIFTY") is False


# ── 4. End-to-end: the orchestrator tick must LEAVE PAPER ALONE ──────────────

@pytest_asyncio.fixture
async def orch_isolated(tmp_path, monkeypatch):
    """Orchestrator with its disk store and broker arming isolated (same pattern as
    test_live16_mode_switch_invariant)."""
    import app.services.execution_orchestrator as orch

    monkeypatch.setattr(orch, "_store_path", lambda: tmp_path / "exec_orch.json")
    monkeypatch.setattr(orch, "_arm_live", lambda reason: None)
    monkeypatch.setattr(orch, "_stand_down_live",
                        lambda reason, engage_kill_switch=True: None)
    orch.reset_for_tests()
    yield orch
    orch.reset_for_tests()


@pytest.mark.asyncio
async def test_orchestrator_tick_does_not_escalate_paper_to_live(
        db_ready, orch_isolated, monkeypatch):
    """The production regression, end to end, via the real UI path: the session is LIVE,
    the engine holds a PAPER position, the operator switches to PAPER
    (``request_selected_mode`` — what POST /api/v1/live/execution-mode calls), then the
    orchestrator ticks. SELECTED must be PAPER and must STAY PAPER.

    Before the fix the switch itself was rejected (ModeSwitchRejected) and, once
    persisted, the next tick emitted EXEC_MODE_INVARIANT_HEAL and forced LIVE back."""
    orch = orch_isolated

    # Seed LIVE while flat, as production was.
    _install_runner(monkeypatch, [])
    orch.set_selected_mode("LIVE")
    assert orch.get_selected_mode() == "LIVE"

    # The engine now holds a PAPER position (no live_orders row behind it).
    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_paper03")])

    # Operator clicks PAPER.
    await orch.request_selected_mode("PAPER", index="NIFTY")
    assert orch.get_selected_mode() == "PAPER", (
        "Operator's LIVE→PAPER switch was rejected because a PAPER position was "
        "mistaken for real broker exposure.")

    # And the orchestrator tick must leave it alone.
    await orch.evaluate("NIFTY")

    assert orch.get_selected_mode() == "PAPER", (
        "Orchestrator escalated an operator-selected PAPER session to LIVE while holding "
        "a PAPER position — the 2026-07-14 production bug.")


@pytest.mark.asyncio
async def test_orchestrator_tick_still_heals_real_live_exposure(
        db_ready, orch_isolated, monkeypatch):
    """The heal must still fire for a REAL broker position found while SELECTED=PAPER
    (e.g. restart into a hand-edited PAPER state) — exits must route to the broker."""
    orch = orch_isolated

    await _insert_live_order(oid="lo-4", trade_id="NIFTY_SHORT_live04")

    # Seed PAPER while flat (the sync guard would otherwise reject the seed).
    _install_runner(monkeypatch, [])
    orch.set_selected_mode("PAPER")
    assert orch.get_selected_mode() == "PAPER"

    # Now a real broker-backed position appears in the runtime.
    _install_runner(monkeypatch, [_Trade("NIFTY_SHORT_live04")])

    await orch.evaluate("NIFTY")

    assert orch.get_selected_mode() == "LIVE", (
        "A real open broker position while SELECTED=PAPER must force LIVE routing — "
        "routing its exit to PAPER would fake-close a real position.")
