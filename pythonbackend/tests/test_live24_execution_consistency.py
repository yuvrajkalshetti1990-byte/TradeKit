"""LIVE-24 — Execution-consistency tests (single boundary, execution identity,
timeline, broker-ACK ownership, validator, recovery, transient auto-unblock).

All offline; no real broker call; throwaway DB. Mirrors the mocking pattern of
test_live_execution_phase2.py — the LIVE submit gate chain is opened by monkeypatch
so each entry reaches a fake ACK adapter, and heavy seams (readiness, resolver) are
stubbed so execution_id threading and DB truth are exercised for real.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl
from app.adapters import zerodha_live_adapter as zla
from app.adapters.models import OrderResult
from app.services.execution_service import ExecutionService
from app.services import execution_state as est


# ── DB + gate fixtures ───────────────────────────────────────────────────────
@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live24.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    for v, x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                 ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(v, x)
    return dbase


@pytest.fixture(autouse=True)
def _open_gates(monkeypatch):
    ks.reset_for_tests()
    rl.reset_all_limiters()
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


# ── Fakes ────────────────────────────────────────────────────────────────────
class _Strike:
    strike_price = 23300.0
    ce_close = 70.0
    pe_close = 65.0
    is_long = False


class _IdxCfg:
    lot_size = 65


class _Lots:
    lots = 1


class _Index:
    value = "NIFTY"


class _Config:
    index = _Index()
    expiry_yy, expiry_mm, expiry_dd = 26, 6, 9
    long = _Lots()
    short = _Lots()
    index_config = _IdxCfg()


async def _insert_trade_row(trade_id: str) -> None:
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        await db.execute(
            """INSERT INTO trades (trade_id, index_name, strike_label, strike_price,
               direction, option_type, entry_price, lots, status, source)
               VALUES (?, 'NIFTY', 'S3', 23300.0, 'SHORT', 'STR', 135.0, 1, 'ACTIVE', 'LIVE')""",
            (trade_id,))
        await db.commit()


class _PaperAdapter:
    """Fake trade-row creator. accepted controls success; raises optionally."""

    def __init__(self, accepted=True, trade_id="T1"):
        self.accepted = accepted
        self.trade_id = trade_id
        self.called = False

    async def open_strategy_trade(self, **kw):
        self.called = True
        if not self.accepted:
            return OrderResult(accepted=False, error_code="GUARD_B_REJECTED",
                               broker="PAPER", message="rejected")
        await _insert_trade_row(self.trade_id)
        return OrderResult(accepted=True, order_id=self.trade_id, status="FILLED",
                           broker="PAPER", raw={"trade_id": self.trade_id})


class _AckAdapter:
    """Send adapter returning a per-call status sequence (default all ACKNOWLEDGED)."""

    def __init__(self, statuses=None):
        self._statuses = list(statuses or [])
        self.calls = []

    async def place_order(self, request):
        self.calls.append(("place", request))
        status = self._statuses.pop(0) if self._statuses else "ACKNOWLEDGED"
        return {"brokerOrderId": f"Z{len(self.calls)}", "status": status}

    async def cancel_order(self, boid):
        self.calls.append(("cancel", boid))
        return {"cancelled": True}


class _Runner:
    def __init__(self, paper):
        self.config = _Config()
        self.strikes = {"S3": _Strike()}
        self.paper_execution_adapter = paper


def _service(paper, send, monkeypatch):
    svc = ExecutionService(_Runner(paper), live_send_adapter=send)

    async def _ready(is_forced_entry: bool = False):
        return True, []

    monkeypatch.setattr(svc, "_readiness_ok", _ready)
    monkeypatch.setattr(svc, "_exit_readiness_ok", lambda: _ready())
    class _Ref:
        def __init__(self, opt: str):
            self.tradingsymbol = f"NSE:NIFTY{opt}"
            self.lot_size = 65
    monkeypatch.setattr(svc, "_resolve_instrument",
                        lambda opt, strike: _Ref(opt))
    return svc


async def _live_orders():
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT id, trade_id, execution_id FROM live_orders") as c:
            return [dict(r) for r in await c.fetchall()]


async def _trades():
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT trade_id, execution_id, status FROM trades") as c:
            return [dict(r) for r in await c.fetchall()]


async def _events(execution_id):
    from db.live_models import get_execution_events
    return await get_execution_events(execution_id)


# ════════════ Scenario 1 — both legs ACK → one trade, one execution_id ════════
@pytest.mark.asyncio
async def test_both_legs_ack_single_trade_shared_execution_id(db_ready, monkeypatch):
    paper = _PaperAdapter(accepted=True, trade_id="T1")
    send = _AckAdapter()  # both legs ACKNOWLEDGED
    svc = _service(paper, send, monkeypatch)

    res = await svc._live_entry(label="S3", current_time="0915")
    assert res.accepted is True

    trades = await _trades()
    assert len(trades) == 1
    exec_id = trades[0]["execution_id"]
    assert exec_id  # stamped

    orders = await _live_orders()
    assert len(orders) == 2
    assert all(o["execution_id"] == exec_id for o in orders)
    assert all(o["trade_id"] == "T1" for o in orders)  # legs linked

    ev = await _events(exec_id)
    types = [e["event_type"] for e in ev]
    assert {"REQUESTED", "READY", "BROKER_ACK", "TRADE_CREATED", "POSITION_OPEN"} <= set(types)
    assert types.count("BROKER_SUBMIT") == 2
    assert all(e["execution_id"] == exec_id for e in ev)


# ════════════ Scenario 2 — one leg REJECTED → no trade, no TRADE_CREATED ══════
@pytest.mark.asyncio
async def test_one_leg_rejected_no_trade_row(db_ready, monkeypatch):
    paper = _PaperAdapter(accepted=True, trade_id="T2")
    send = _AckAdapter(statuses=["ACKNOWLEDGED", "REJECTED"])  # PE rejected
    svc = _service(paper, send, monkeypatch)

    res = await svc._live_entry(label="S3", current_time="0915")
    assert res.accepted is False

    assert await _trades() == []          # no position row created
    assert paper.called is False          # open_strategy_trade never reached

    # timeline exists (REQUESTED + submits) but NO trade/ack lifecycle events.
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT event_type FROM execution_events") as c:
            types = {r[0] for r in await c.fetchall()}
    assert "REQUESTED" in types
    assert "TRADE_CREATED" not in types
    assert "BROKER_ACK" not in types
    assert "POSITION_OPEN" not in types


# ════════════ Scenario 3 — ACK ok but trade-row fails → flatten fires ═════════
@pytest.mark.asyncio
async def test_ack_then_trade_row_failure_flattens(db_ready, monkeypatch):
    paper = _PaperAdapter(accepted=False, trade_id="T3")  # trade row rejected
    send = _AckAdapter()  # both legs ACK
    svc = _service(paper, send, monkeypatch)

    res = await svc._live_entry(label="S3", current_time="0915")
    assert res.accepted is False
    assert res.raw.get("reconciliationRequired") is True
    assert res.raw.get("halted") is True

    assert await _trades() == []  # no orphan trade row
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT event_type FROM execution_events") as c:
            types = {r[0] for r in await c.fetchall()}
    assert "BROKER_ACK" in types            # legs were acknowledged
    assert "TRADE_CREATED" not in types     # but no trade created
    # cancel attempted on both acknowledged legs (flatten)
    assert any(k == "cancel" for k, _ in send.calls)


@pytest.mark.asyncio
async def test_validator_detects_missing_legs(db_ready):
    """24D validator DETECT-ONLY: trade + BROKER_ACK exist but legs are missing."""
    from app.services.execution_consistency_validator import (
        ExecutionConsistencyValidator, ConsistencyError,
    )
    from db.live_models import emit_execution_event, set_trade_execution_id
    eid = "execabc123"
    await _insert_trade_row("TV")
    await set_trade_execution_id("TV", eid)
    await emit_execution_event(eid, "BROKER_ACK", {"legs": ["CE", "PE"]})
    with pytest.raises(ConsistencyError) as e:
        await ExecutionConsistencyValidator().validate_entry(eid, "TV")
    assert str(e.value).startswith("CONSISTENCY_ERROR")


# ── C6 Phase 3B — the expected leg count is shape-derived, not hardcoded 2 ────
#
# This block supersedes the implicit "always 2" contract the test above encoded.
# openingTradeMode made single-leg positions possible, so a CORRECT CE_ONLY entry
# writes ONE live_orders row; under `len(legs) < 2` it was permanently reported
# inconsistent. Expected count now comes from trades.option_type via
# position_shape.legs_of_shape. STRADDLE is unchanged: still exactly 2.

async def _insert_trade_row_shaped(trade_id: str, option_type: str) -> None:
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        await db.execute(
            """INSERT INTO trades (trade_id, index_name, strike_label, strike_price,
               direction, option_type, entry_price, lots, status, source)
               VALUES (?, 'NIFTY', 'S3', 23300.0, 'SHORT', ?, 135.0, 1, 'ACTIVE', 'LIVE')""",
            (trade_id, option_type))
        await db.commit()


async def _seed_legs(execution_id: str, trade_id: str, legs: list[str]) -> None:
    from db.live_models import insert_live_order
    for leg in legs:
        await insert_live_order({
            "trade_id": trade_id, "execution_id": execution_id,
            "execution_broker": "ZERODHA", "broker_symbol": f"NIFTY23300{leg}",
            "transaction_type": "SELL", "order_side": "SELL",
            "requested_qty": 65, "filled_qty": 65, "status": "FILLED",
            "broker_order_id": f"B-{execution_id}-{leg}",
        })


async def _validate(execution_id: str, trade_id: str, option_type: str,
                    legs: list[str]) -> None:
    from app.services.execution_consistency_validator import ExecutionConsistencyValidator
    from db.live_models import emit_execution_event, set_trade_execution_id
    await _insert_trade_row_shaped(trade_id, option_type)
    await set_trade_execution_id(trade_id, execution_id)
    await emit_execution_event(execution_id, "BROKER_ACK", {"legs": legs})
    await _seed_legs(execution_id, trade_id, legs)
    await ExecutionConsistencyValidator().validate_entry(execution_id, trade_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("option_type,legs", [
    ("STR", ["CE", "PE"]),          # unchanged — the byte-for-byte control
    ("CE", ["CE"]),
    ("PE", ["PE"]),
])
async def test_validator_accepts_the_shape_the_trade_opened(db_ready, option_type, legs):
    await _validate(f"exec-ok-{option_type}", f"TOK{option_type}", option_type, legs)


@pytest.mark.asyncio
@pytest.mark.parametrize("option_type,legs,why", [
    ("STR", ["CE"], "straddle missing a leg — the original defect, still caught"),
    ("STR", [], "straddle with no legs at all"),
    ("CE", [], "single-leg trade with no leg"),
    # `!=` catches these; the old `< 2` could not see any of them
    ("CE", ["CE", "PE"], "single-leg trade with a duplicate/extra leg"),
    ("PE", ["CE", "PE"], "single-leg trade with a duplicate/extra leg"),
    ("STR", ["CE", "PE", "CE"], "straddle with a duplicate leg"),
])
async def test_validator_rejects_a_wrong_leg_count(db_ready, option_type, legs, why):
    from app.services.execution_consistency_validator import ConsistencyError
    tid = f"TBAD{option_type}{len(legs)}"
    with pytest.raises(ConsistencyError) as e:
        await _validate(f"exec-bad-{tid}", tid, option_type, legs)
    assert str(e.value).startswith("CONSISTENCY_ERROR")
    assert f"optionType={option_type}" in str(e.value), why


@pytest.mark.asyncio
async def test_validator_legacy_null_option_type_still_expects_two(db_ready):
    """A pre-C6 row with an unresolvable option_type keeps the old expectation, so no
    historical trade changes verdict."""
    from app.services.execution_consistency_validator import ConsistencyError
    import db.database as dbase
    from db.live_models import emit_execution_event, set_trade_execution_id
    from app.services.execution_consistency_validator import ExecutionConsistencyValidator

    eid, tid = "exec-legacy", "TLEGACY"
    async with dbase.get_db_connection() as db:
        await db.execute(
            """INSERT INTO trades (trade_id, index_name, strike_label, strike_price,
               direction, option_type, entry_price, lots, status, source)
               VALUES (?, 'NIFTY', 'S3', 23300.0, 'SHORT', '', 135.0, 1, 'ACTIVE', 'LIVE')""",
            (tid,))
        await db.commit()
    await set_trade_execution_id(tid, eid)
    await emit_execution_event(eid, "BROKER_ACK", {"legs": ["CE", "PE"]})
    await _seed_legs(eid, tid, ["CE"])
    with pytest.raises(ConsistencyError) as e:
        await ExecutionConsistencyValidator().validate_entry(eid, tid)
    assert "expected 2 live_orders legs" in str(e.value)

    await _seed_legs(eid, tid, ["PE"])          # now 2 legs → legacy expectation met
    await ExecutionConsistencyValidator().validate_entry(eid, tid)


@pytest.mark.asyncio
async def test_validator_still_checks_leg_to_trade_mapping(db_ready):
    """Shape awareness must not weaken the mapping check."""
    from app.services.execution_consistency_validator import (
        ExecutionConsistencyValidator, ConsistencyError,
    )
    from db.live_models import emit_execution_event, set_trade_execution_id
    eid, tid = "exec-map", "TMAP"
    await _insert_trade_row_shaped(tid, "CE")
    await set_trade_execution_id(tid, eid)
    await emit_execution_event(eid, "BROKER_ACK", {"legs": ["CE"]})
    await _seed_legs(eid, "SOMEONE_ELSE", ["CE"])   # right count, wrong trade linkage
    with pytest.raises(ConsistencyError) as e:
        await ExecutionConsistencyValidator().validate_entry(eid, tid)
    assert "not linked to trade" in str(e.value)


@pytest.mark.asyncio
async def test_validator_remains_detect_only(db_ready):
    """No mutation on failure: the trade row and its legs are untouched."""
    from app.services.execution_consistency_validator import (
        ExecutionConsistencyValidator, ConsistencyError,
    )
    from db.live_models import emit_execution_event, set_trade_execution_id
    import db.database as dbase
    eid, tid = "exec-detect", "TDET"
    await _insert_trade_row_shaped(tid, "STR")
    await set_trade_execution_id(tid, eid)
    await emit_execution_event(eid, "BROKER_ACK", {"legs": ["CE", "PE"]})
    await _seed_legs(eid, tid, ["CE"])
    with pytest.raises(ConsistencyError):
        await ExecutionConsistencyValidator().validate_entry(eid, tid)
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT status FROM trades WHERE trade_id = ?", (tid,)) as c:
            assert (await c.fetchone())[0] == "ACTIVE"
        async with db.execute(
                "SELECT COUNT(*) FROM live_orders WHERE execution_id = ?", (eid,)) as c:
            assert (await c.fetchone())[0] == 1


# ════════════ Scenario 4 — broker-truth recovery ═════════════════════════════
@pytest.mark.asyncio
async def test_truth_recovery_broker_and_local_orphan(db_ready):
    from app.services.execution_truth_recovery import recover_from_reconciliation
    from db.live_models import insert_live_order

    # Seed a local trade + its live_orders leg so LOCAL_ORPHAN can be mapped/marked.
    await _insert_trade_row("TL")
    await insert_live_order({
        "id": "LO1", "execution_broker": "ZERODHA", "broker_symbol": "NIFTYCE",
        "trade_id": "TL", "order_side": "SELL", "status": "ACKNOWLEDGED",
        "requested_qty": 65,
    })

    report = {
        "mismatches": [
            {"type": "POSITION_BROKER_ORPHAN", "brokerSymbol": "NIFTYPE",
             "brokerOrderId": "BRK9", "brokerQty": 65},
            {"type": "POSITION_LOCAL_ORPHAN", "brokerSymbol": "NIFTYCE",
             "expectedQty": 65},
        ]
    }
    positions = [{"broker_symbol": "NIFTYPE", "net_qty": -65, "avg_price": 68.0}]
    out = await recover_from_reconciliation(
        report, broker_positions=positions, force=True)
    assert out["broker_orphans"] == 1
    assert out["local_orphans"] == 1

    # BROKER_ORPHAN → new live_orders row stamped with a recovery execution_id.
    recov_eid = out["execution_ids"][0]
    orders = await _live_orders()
    recov = [o for o in orders if o["execution_id"] == recov_eid]
    assert recov and recov[0]["execution_id"] == recov_eid
    ev = await _events(recov_eid)
    assert any(e["event_type"] == "RECONCILED" for e in ev)

    # LOCAL_ORPHAN → trade marked ORPHANED + FAILED event.
    trades = {t["trade_id"]: t for t in await _trades()}
    assert trades["TL"]["status"] == "ORPHANED"
    tl_eid = trades["TL"]["execution_id"]  # may be None (legacy) → recovery mints one
    # a FAILED execution event was emitted (under the trade's eid or a minted one)
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM execution_events WHERE event_type='FAILED'") as c:
            assert (await c.fetchone())[0] >= 1


# ════════════ Scenario 5 — transient 403 block → auto-unblock ═════════════════
@pytest.mark.asyncio
async def test_transient_block_auto_unblocks_no_order_submitted(db_ready):
    from app.services import live_lifecycle_runtime as rt

    await rt.mark_block("Kite 403 FORBIDDEN capability fetch failed", rt.CLASS_TRANSIENT)
    gate = await rt.is_new_live_submit_blocked()
    assert gate["blocked"] is True

    out = await rt.auto_unblock_transient_if_healthy(
        health_check=lambda: {"tradingOk": True})
    assert out["unblocked"] is True

    gate2 = await rt.is_new_live_submit_blocked()
    assert gate2["blocked"] is False  # future submits allowed; nothing replayed


@pytest.mark.asyncio
async def test_permanent_block_not_auto_unblocked(db_ready):
    from app.services import live_lifecycle_runtime as rt

    await rt.mark_block("UNKNOWN_ORDER_PRESENT in-flight", rt.CLASS_PERMANENT)
    out = await rt.auto_unblock_transient_if_healthy(
        health_check=lambda: {"tradingOk": True})
    assert out["unblocked"] is False
    assert (await rt.is_new_live_submit_blocked())["blocked"] is True


# ════════════ execution_state transition-map unit tests ══════════════════════
def test_execution_state_transition_map():
    S = est.ExecutionState
    assert est.is_valid_execution_transition(None, S.ENTRY_REQUESTED)
    assert not est.is_valid_execution_transition(None, S.POSITION_OPEN)
    # forward chain
    assert est.is_valid_execution_transition(S.ENTRY_REQUESTED, S.BROKER_SUBMITTING)
    assert est.is_valid_execution_transition(S.BROKER_SUBMITTING, S.BROKER_ACKNOWLEDGED)
    assert est.is_valid_execution_transition(S.BROKER_ACKNOWLEDGED, S.POSITION_OPEN)
    assert est.is_valid_execution_transition(S.POSITION_OPEN, S.POSITION_CLOSING)
    assert est.is_valid_execution_transition(S.POSITION_CLOSING, S.POSITION_CLOSED)
    assert est.is_valid_execution_transition(S.POSITION_CLOSED, S.RECONCILED)
    # every non-terminal → FAILED
    for s in (S.ENTRY_REQUESTED, S.BROKER_SUBMITTING, S.BROKER_ACKNOWLEDGED,
              S.POSITION_OPEN, S.POSITION_CLOSING, S.POSITION_CLOSED):
        assert est.is_valid_execution_transition(s, S.FAILED)
    # RECONCILED reachable from FAILED (broker-truth recovery) but terminal otherwise
    assert est.is_valid_execution_transition(S.FAILED, S.RECONCILED)
    assert not est.is_valid_execution_transition(S.RECONCILED, S.POSITION_OPEN)
    # invalid backward / string coercion
    assert not est.is_valid_execution_transition(S.POSITION_OPEN, S.ENTRY_REQUESTED)
    assert est.is_valid_execution_transition("POSITION_CLOSED", "RECONCILED")
    assert not est.is_valid_execution_transition("NOPE", S.FAILED)


def test_execution_state_validate_raises():
    with pytest.raises(est.InvalidExecutionTransition):
        est.validate_execution_transition(est.ExecutionState.RECONCILED,
                                          est.ExecutionState.POSITION_OPEN)


# ════════════ restart-during-execution + execution_id stability ══════════════
@pytest.mark.asyncio
async def test_restart_during_execution_exit_reuses_execution_id(db_ready, monkeypatch):
    """Entry on service instance 1 → simulated engine restart (brand-new runner +
    ExecutionService, all in-memory state gone, DB persists) → exit on instance 2.
    The exit must READ BACK the entry's execution_id from the trades row — never
    mint a new one — and stamp it on the exit legs and EXIT_* timeline events."""
    paper = _PaperAdapter(accepted=True, trade_id="TR1")
    svc1 = _service(paper, _AckAdapter(), monkeypatch)
    res = await svc1._live_entry(label="S3", current_time="0915")
    assert res.accepted is True
    entry_eid = (await _trades())[0]["execution_id"]
    assert entry_eid

    # ── restart: new runner + new service; nothing carried over in memory ──
    svc2 = _service(_PaperAdapter(accepted=True, trade_id="UNUSED"),
                    _AckAdapter(), monkeypatch)
    res2 = await svc2._live_exit(label="S3", trade_id="TR1",
                                 exit_time="1010", exit_reason="TEST_EXIT")
    assert res2.accepted is True

    # execution_id stable: all 4 legs (2 entry + 2 exit) share the entry's eid.
    orders = await _live_orders()
    assert len(orders) == 4
    assert {o["execution_id"] for o in orders} == {entry_eid}

    # timeline continues under the SAME eid across the restart boundary.
    ev = await _events(entry_eid)
    types = [e["event_type"] for e in ev]
    assert "EXIT_REQUESTED" in types and "EXIT_ACK" in types
    # no second execution_id was ever minted (whole table scoped to one eid).
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute(
            "SELECT DISTINCT execution_id FROM execution_events") as c:
            eids = {r[0] for r in await c.fetchall()}
    assert eids == {entry_eid}


@pytest.mark.asyncio
async def test_exit_legacy_null_execution_id_proceeds(db_ready, monkeypatch):
    """Pre-LIVE-24 trade (execution_id NULL): exit proceeds (never fails, never
    regenerates an eid) and simply has no execution timeline."""
    await _insert_trade_row("TLEG")  # no execution_id stamped
    # 2026-07-14 P0 — a LIVE exit needs a real entry to close (phantom-exit guard).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry("NSE:NIFTYCE", exit_side="BUY", trade_id="TLEG")
    await seed_live_entry("NSE:NIFTYPE", exit_side="BUY", trade_id="TLEG")
    svc = _service(_PaperAdapter(), _AckAdapter(), monkeypatch)
    res = await svc._live_exit(label="S3", trade_id="TLEG",
                               exit_time="1011", exit_reason="LEGACY_EXIT")
    assert res.accepted is True
    trades = {t["trade_id"]: t for t in await _trades()}
    assert trades["TLEG"]["execution_id"] is None  # still NULL — not regenerated
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT COUNT(*) FROM execution_events") as c:
            assert (await c.fetchone())[0] == 0  # no eventless-eid rows written


# ════════════ emit_execution_event idempotency ═══════════════════════════════
@pytest.mark.asyncio
async def test_emit_execution_event_idempotency(db_ready):
    from db.live_models import emit_execution_event, get_execution_events
    eid = "idem123"
    r1 = await emit_execution_event(eid, "BROKER_ACK", {"n": 1})
    r2 = await emit_execution_event(eid, "BROKER_ACK", {"n": 2})  # unique → skipped
    assert r1 is not None and r2 is None
    # per-leg / per-attempt events are NOT unique
    await emit_execution_event(eid, "BROKER_SUBMIT", {"leg": "CE"}, unique=False)
    await emit_execution_event(eid, "BROKER_SUBMIT", {"leg": "PE"}, unique=False)
    ev = await get_execution_events(eid)
    assert sum(1 for e in ev if e["event_type"] == "BROKER_ACK") == 1
    assert sum(1 for e in ev if e["event_type"] == "BROKER_SUBMIT") == 2
    assert await emit_execution_event(None, "REQUESTED") is None  # no execution_id
