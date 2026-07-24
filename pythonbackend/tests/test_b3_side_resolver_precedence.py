"""Project B3 (foundation) — authoritative strategy-side resolver precedence.

Pins the precedence hierarchy and its NON-OVERRIDE guarantee, the precondition for the
rest of B3 (side-aware adoption/recovery, per-side gate switch, A6 removal):

    DB_ORDER_LINKAGE > PERSISTED_FILL_SIDE > SYMBOL_OWNERSHIP > ORPHAN_FAILCLOSED

Higher-precedence evidence must ALWAYS win: a lower-precedence signal present alongside
a higher one can never override, narrow, or contradict it. An ambiguous symbol (owned by
both sides) is not attributable by symbol and falls through to the fail-closed orphan.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.live_reconciliation import (  # noqa: E402
    build_side_attribution_index, resolve_strategy_side,
    SIDE_SRC_DB_ORDER, SIDE_SRC_PERSISTED_FILL, SIDE_SRC_SYMBOL, SIDE_SRC_ORPHAN,
)


def _idx(orders, fills):
    return build_side_attribution_index(orders, fills)


def test_db_order_linkage_is_highest_and_cannot_be_overridden():
    # Order BO1 is SHORT by DB linkage; the SAME symbol is owned by LONG, and a fill
    # row for BO1 says LONG. DB order linkage must win — lower sources never override.
    orders = [{"broker_order_id": "BO1", "broker_symbol": "SYM", "strategy_side": "SHORT"}]
    fills = [
        {"broker_order_id": "BO1", "broker_symbol": "SYM", "strategy_side": "LONG"},
        {"broker_order_id": "BOX", "broker_symbol": "SYM", "strategy_side": "LONG"},
    ]
    o, f, s = _idx(orders, fills)
    sides, src = resolve_strategy_side(
        broker_order_id="BO1", broker_symbol="SYM",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"SHORT"}
    assert src == SIDE_SRC_DB_ORDER


def test_persisted_fill_side_beats_symbol_ownership():
    # No live_orders linkage for BO2, but its fill carries SHORT; the symbol is owned by
    # LONG. Fill side (precedence 2) must beat symbol ownership (precedence 3).
    orders = [{"broker_order_id": "BOL", "broker_symbol": "SYM", "strategy_side": "LONG"}]
    fills = [{"broker_order_id": "BO2", "broker_symbol": "SYM", "strategy_side": "SHORT"}]
    o, f, s = _idx(orders, fills)
    sides, src = resolve_strategy_side(
        broker_order_id="BO2", broker_symbol="SYM",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"SHORT"}
    assert src == SIDE_SRC_PERSISTED_FILL


def test_symbol_ownership_used_only_when_unambiguous():
    # No order/fill linkage; symbol owned by exactly one side → attribute by symbol.
    orders = [{"broker_order_id": "BOA", "broker_symbol": "CE1", "strategy_side": "LONG"}]
    fills = []
    o, f, s = _idx(orders, fills)
    sides, src = resolve_strategy_side(
        broker_order_id="UNKNOWN", broker_symbol="CE1",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"LONG"}
    assert src == SIDE_SRC_SYMBOL


def test_ambiguous_symbol_falls_through_to_orphan_both():
    # Symbol owned by BOTH sides (manual overlap) → NOT attributable by symbol → orphan.
    orders = [
        {"broker_order_id": "BOA", "broker_symbol": "SHARED", "strategy_side": "SHORT"},
        {"broker_order_id": "BOB", "broker_symbol": "SHARED", "strategy_side": "LONG"},
    ]
    o, f, s = _idx(orders, [])
    sides, src = resolve_strategy_side(
        broker_order_id="UNKNOWN", broker_symbol="SHARED",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"SHORT", "LONG"}
    assert src == SIDE_SRC_ORPHAN


def test_no_evidence_is_failclosed_orphan_both():
    o, f, s = _idx([], [])
    sides, src = resolve_strategy_side(
        broker_order_id="NOPE", broker_symbol="NONE",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"SHORT", "LONG"}
    assert src == SIDE_SRC_ORPHAN


def test_null_side_rows_never_manufacture_attribution():
    # Rows without strategy_side (pre-B1 / account-only) must not attribute anything.
    orders = [{"broker_order_id": "BO", "broker_symbol": "SYM", "strategy_side": None}]
    fills = [{"broker_order_id": "BO", "broker_symbol": "SYM", "strategy_side": None}]
    o, f, s = _idx(orders, fills)
    assert o == {} and f == {} and s == {}
    sides, src = resolve_strategy_side(
        broker_order_id="BO", broker_symbol="SYM",
        order_side_by_oid=o, fill_side_by_oid=f, symbol_owners=s)
    assert sides == {"SHORT", "LONG"}
    assert src == SIDE_SRC_ORPHAN
