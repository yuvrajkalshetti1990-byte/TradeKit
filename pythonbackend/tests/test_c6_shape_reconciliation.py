"""C6 Phase 2 — shape-aware LIVE reconciliation, end to end.

Exercises the real `reconcile_live_state` + `build_expected_positions` against a real
(temp) DB for the ten lifecycle scenarios, SHORT and LONG independently, across
STRADDLE / CE_ONLY / PE_ONLY.

All offline. No broker call, no mutation, LIVE stays disabled, and the C6
SINGLE_LEG_LIVE_BLOCKED entry guard is never touched.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.adapters import live_reconciliation as rec
from app.services import live_lifecycle_runtime as llr

CE = "NIFTY2660223450CE"
PE = "NIFTY2660223450PE"
LOT = 65
QTY = 6 * LOT  # 390


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "shape.db")
    await dbase.init_db()
    return dbase


# ── fixtures: a strategy trade + the LIVE orders that opened it ──────────────

async def _trade(trade_id: str, option_type: str, direction: str = "SHORT",
                 *, status: str = "ACTIVE", origin: str = "SIGNAL",
                 label: str = "S3") -> None:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO trades (trade_id, index_name, strike_label, strike_price, "
            "direction, option_type, entry_price, lots, lot_size, status, origin_type, date) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (trade_id, "NIFTY", label, 23450.0, direction, option_type, 100.0,
             6, LOT, status, origin, "2026-08-11"))
        await db.commit()


async def _order(trade_id: str, symbol: str, txn: str, filled: int,
                 *, oid: str | None = None) -> None:
    from db.live_models import insert_live_order
    await insert_live_order({
        "trade_id": trade_id, "execution_broker": "ZERODHA", "broker_symbol": symbol,
        "transaction_type": txn, "order_side": txn, "requested_qty": filled,
        "filled_qty": filled, "status": "FILLED",
        "broker_order_id": oid or f"O_{trade_id}_{symbol[-2:]}_{txn}",
    })


def _pos(symbol: str, net_qty: int):
    return rec.SimulatedBrokerPosition(broker_symbol=symbol, net_qty=net_qty,
                                       avg_price=100.0, product_type="MIS")


async def _report(positions, *, positions_checked=True):
    expected = await llr.build_expected_positions()
    return await rec.reconcile_live_state([], [], positions,
                                          positions_checked=positions_checked,
                                          expected_positions=expected)


def _shape_types(report) -> set[str]:
    return {m["type"] for m in report.mismatches if m["type"].startswith("SHAPE_")}


# ── opening-side sign: SHORT opens SELL, LONG opens BUY ─────────────────────
def _opens(direction: str) -> tuple[str, int]:
    return ("SELL", -QTY) if direction == "SHORT" else ("BUY", QTY)


# ═══ 1. Initial LIVE entry / 3. clean reconciliation ════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["SHORT", "LONG"])
async def test_straddle_clean(db_ready, direction):
    txn, signed = _opens(direction)
    await _trade("T1", "STR", direction)
    await _order("T1", CE, txn, QTY)
    await _order("T1", PE, txn, QTY)
    r = await _report([_pos(CE, signed), _pos(PE, signed)])
    assert _shape_types(r) == set()
    assert any(m.get("type") == "MATCHED_POSITION_SHAPE" for m in r.matches)


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["SHORT", "LONG"])
@pytest.mark.parametrize("opt,sym", [("CE", CE), ("PE", PE)])
async def test_single_leg_clean_is_not_read_as_broker_flat(db_ready, direction, opt, sym):
    """THE regression this whole phase exists for.

    The retired Fyers chain evaluated `not ce_pos or not pe_pos` and wiped engine state
    for a CE_ONLY position that was still open at the broker. Shape-aware
    reconciliation must call this CLEAN."""
    txn, signed = _opens(direction)
    await _trade("T1", opt, direction)
    await _order("T1", sym, txn, QTY)
    r = await _report([_pos(sym, signed)])
    assert _shape_types(r) == set()
    # Nothing SHAPE-related blocks. (The fixture inserts DB orders with no matching
    # simulated broker orderbook, so DB_ACTIVE_BROKER_MISSING is expected noise here —
    # that is the pre-existing order-book check, not a shape verdict.)
    assert not [b for b in r.blockingReasons if b.startswith("SHAPE_")]
    assert any(m.get("type") == "MATCHED_POSITION_SHAPE" for m in r.matches)


# ═══ 5. Partial / missing leg ═══════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["SHORT", "LONG"])
async def test_straddle_missing_pe_leg(db_ready, direction):
    txn, signed = _opens(direction)
    await _trade("T1", "STR", direction)
    await _order("T1", CE, txn, QTY)
    await _order("T1", PE, txn, QTY)
    r = await _report([_pos(CE, signed)])          # PE gone at broker
    assert "SHAPE_MISSING_EXPECTED_LEG" in _shape_types(r)
    assert r.overallStatus == "RECONCILIATION_REQUIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("opt,sym", [("CE", CE), ("PE", PE)])
async def test_single_leg_vanished_is_detected(db_ready, opt, sym):
    """The failure the `and`-guarded LONG branch could never see."""
    await _trade("T1", opt, "LONG")
    await _order("T1", sym, "BUY", QTY)
    r = await _report([])                           # broker flat, we think we're open
    assert "SHAPE_MISSING_EXPECTED_LEG" in _shape_types(r)


# ═══ 6. Unexpected leg ══════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["SHORT", "LONG"])
async def test_ce_only_with_a_phantom_pe_leg(db_ready, direction):
    txn, signed = _opens(direction)
    await _trade("T1", "CE", direction)
    await _order("T1", CE, txn, QTY)
    # The trade submitted a PE opening order too — so PE is inside this trade's
    # footprint — but option_type says CE_ONLY. The held PE is unexpected exposure.
    await _order("T1", PE, txn, QTY)
    r = await _report([_pos(CE, signed), _pos(PE, signed)])
    assert "SHAPE_UNEXPECTED_LEG" in _shape_types(r)
    assert r.overallStatus == "RECONCILIATION_REQUIRED"


# ═══ WRONG_POSITION_SHAPE ═══════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_wrong_position_shape(db_ready):
    """Expected CE, broker holds PE — both a missing and an unexpected leg."""
    await _trade("T1", "CE", "SHORT")
    await _order("T1", CE, "SELL", QTY)
    await _order("T1", PE, "SELL", QTY)   # so PE is in the trade's symbol map
    r = await _report([_pos(PE, -QTY)])
    assert "SHAPE_WRONG_POSITION_SHAPE" in _shape_types(r)


# ═══ 7. Quantity mismatch — BLOCKING when strategy-owned ════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["SHORT", "LONG"])
async def test_quantity_mismatch_is_blocking_for_strategy_owned(db_ready, direction):
    txn, signed = _opens(direction)
    await _trade("T1", "CE", direction)
    await _order("T1", CE, txn, QTY)
    half = signed // 2
    r = await _report([_pos(CE, half)])
    assert "SHAPE_QUANTITY_MISMATCH" in _shape_types(r)
    assert "SHAPE_QUANTITY_MISMATCH" in r.blockingReasons
    assert r.overallStatus == "RECONCILIATION_REQUIRED"
    m = next(m for m in r.mismatches if m["type"] == "SHAPE_QUANTITY_MISMATCH")
    assert m["severity"] == "BLOCKING"


@pytest.mark.asyncio
async def test_quantity_mismatch_stays_warn_for_unowned_symbol(db_ready):
    """An operator's own position must not block the strategy: the per-symbol
    POSITION_QTY_MISMATCH keeps its WARN severity."""
    from db.live_models import insert_broker_fill
    await insert_broker_fill({
        "broker": "ZERODHA", "broker_symbol": "SOMEOTHER25000CE",
        "transaction_type": "SELL", "fill_qty": 65, "fill_price": 100.0,
        "broker_order_id": "OX", "broker_fill_id": "FX", "source": "BROKER"})
    r = await _report([_pos("SOMEOTHER25000CE", -130)])
    m = next(m for m in r.mismatches if m["type"] == "POSITION_QTY_MISMATCH")
    assert m["severity"] == "WARN"
    assert not _shape_types(r)


# ═══ 8. Manual broker position ══════════════════════════════════════════════

@pytest.mark.asyncio
async def test_manual_broker_position_is_not_a_shape_defect(db_ready):
    """A position with no DB ownership is BROKER_POSITION_DB_MISSING (existing,
    BLOCKING) — it must not be reclassified as a shape defect against some trade."""
    await _trade("T1", "CE", "SHORT")
    await _order("T1", CE, "SELL", QTY)
    r = await _report([_pos(CE, -QTY), _pos("MANUAL25000PE", -65)])
    assert "BROKER_POSITION_DB_MISSING" in {m["type"] for m in r.mismatches}
    assert not _shape_types(r), "the CE_ONLY trade itself is clean"


# ═══ 9. Exit and subsequent flat state ══════════════════════════════════════

@pytest.mark.asyncio
async def test_closed_trade_creates_no_expectation(db_ready):
    await _trade("T1", "CE", "SHORT", status="CLOSED")
    await _order("T1", CE, "SELL", QTY)
    assert await llr.build_expected_positions() == []
    r = await _report([])
    assert not _shape_types(r)


@pytest.mark.asyncio
async def test_flat_everywhere_is_clean(db_ready):
    r = await _report([])
    assert not _shape_types(r)
    assert r.overallStatus == "OK"


# ═══ 4. Restart / rehydration ═══════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("opt,sym", [("STR", None), ("CE", CE), ("PE", PE)])
async def test_expectation_is_restart_stable(db_ready, opt, sym):
    """The ledger is derived from persisted rows only — no runtime state — so it is
    identical before and after a restart by construction. Proven by building it twice
    with nothing in memory between."""
    await _trade("T1", opt, "SHORT")
    if opt == "STR":
        await _order("T1", CE, "SELL", QTY)
        await _order("T1", PE, "SELL", QTY)
    else:
        await _order("T1", sym, "SELL", QTY)
    first = await llr.build_expected_positions()
    second = await llr.build_expected_positions()
    assert first == second
    assert first[0].option_type == opt
    assert sorted(first[0].legs) == (["CE", "PE"] if opt == "STR" else [opt])


# ═══ 10. Per-strike lots ════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_expected_qty_is_per_trade_not_per_config(db_ready):
    """Two strikes, different sizes, from the ORDERS — never from config."""
    await _trade("T_S3", "CE", "SHORT", label="S3")
    await _order("T_S3", CE, "SELL", 6 * LOT)
    await _trade("T_S1", "CE", "SHORT", label="S1")
    await _order("T_S1", CE, "SELL", 4 * LOT, oid="O_S1")
    by_label = {p.strike_label: p for p in await llr.build_expected_positions()}
    assert by_label["S3"].legs["CE"] == -6 * LOT
    assert by_label["S1"].legs["CE"] == -4 * LOT


@pytest.mark.asyncio
async def test_config_lot_change_cannot_move_the_expectation(db_ready, monkeypatch):
    """Editing a per-strike lot override mid-session must NOT re-size an OPEN position.

    This is the invariant that forced expected-qty onto broker-fill truth: config is
    mutable, the trade's fills are not."""
    await _trade("T1", "CE", "SHORT")
    await _order("T1", CE, "SELL", 6 * LOT)
    before = (await llr.build_expected_positions())[0].legs["CE"]

    import app.strategy.config as cfg
    monkeypatch.setattr(cfg, "resolve_lots", lambda *a, **k: 99, raising=False)
    after = (await llr.build_expected_positions())[0].legs["CE"]
    assert before == after == -6 * LOT


# ═══ PAPER isolation + fail-closed ══════════════════════════════════════════

@pytest.mark.asyncio
async def test_paper_trade_is_skipped_not_flagged(db_ready):
    """A PAPER trade has no live_orders row. It must be SKIPPED — flagging it UNKNOWN
    would block LIVE submits forever on any box that had ever paper-traded."""
    await _trade("T_PAPER", "CE", "SHORT")
    assert await llr.build_expected_positions() == []
    r = await _report([])
    assert not _shape_types(r)


@pytest.mark.asyncio
async def test_manual_origin_trade_is_excluded(db_ready):
    await _trade("T_MAN", "CE", "SHORT", origin="MANUAL")
    await _order("T_MAN", CE, "SELL", QTY)
    assert await llr.build_expected_positions() == []


@pytest.mark.asyncio
async def test_unfetched_position_book_is_unknown_not_flat(db_ready):
    """`positions_checked=False` means the book was never fetched. Reading that as
    'broker flat' is precisely what made the retired chain destructive."""
    await _trade("T1", "CE", "SHORT")
    await _order("T1", CE, "SELL", QTY)
    r = await _report([], positions_checked=False)
    assert "SHAPE_UNKNOWN" in _shape_types(r)
    assert r.overallStatus == "RECONCILIATION_REQUIRED"


# ═══ 11. SHORT / LONG independence ══════════════════════════════════════════

@pytest.mark.asyncio
async def test_per_side_attribution_of_shape_defects(db_ready):
    """A shape defect on the SHORT trade must be attributed to SHORT."""
    await _trade("T_S", "CE", "SHORT", label="S3")
    await _order("T_S", CE, "SELL", QTY)
    r = await _report([])                     # CE missing at broker
    assert "SHAPE_MISSING_EXPECTED_LEG" in _shape_types(r)
    assert "SHAPE_MISSING_EXPECTED_LEG" in r.perSideBlockingReasons["SHORT"]


# ═══ regression: the additive contract ══════════════════════════════════════

@pytest.mark.asyncio
async def test_expected_positions_none_is_byte_identical(db_ready):
    """The I1 gate: omitting expected_positions reproduces the pre-C6 report exactly."""
    await _trade("T1", "CE", "SHORT")
    await _order("T1", CE, "SELL", QTY)
    positions = [_pos(CE, -QTY)]

    legacy = await rec.reconcile_live_state([], [], positions, positions_checked=True)
    explicit_none = await rec.reconcile_live_state([], [], positions,
                                                   positions_checked=True,
                                                   expected_positions=None)
    a, b = legacy.to_dict(), explicit_none.to_dict()
    a.pop("checkedAt"), b.pop("checkedAt")
    assert a == b
    assert not any(t.startswith("SHAPE_") for t in {m["type"] for m in legacy.mismatches})


@pytest.mark.asyncio
async def test_empty_ledger_adds_nothing(db_ready):
    positions = [_pos(CE, -QTY)]
    a = await rec.reconcile_live_state([], [], positions, positions_checked=True)
    b = await rec.reconcile_live_state([], [], positions, positions_checked=True,
                                       expected_positions=[])
    da, dbb = a.to_dict(), b.to_dict()
    da.pop("checkedAt"), dbb.pop("checkedAt")
    assert da == dbb
