"""Shared helper: seed the LIVE entry that an exit is closing (2026-07-14 P0).

The phantom-exit guard (``exit_position_proof``) refuses an EXIT when this system
never opened a position in that instrument this session — the exact condition that let
the 14:30 time-exit send real BUY orders for a position that was never opened.

Exit-path tests exercise OTHER contracts (concurrency exemption, risk exemption,
duplicate suppression, execution-id handling). Their fixtures predate the guard and
never seeded an entry, so the position they "close" never existed. This helper makes
those fixtures physically realistic without weakening the guard.
"""

from __future__ import annotations

import uuid


async def seed_live_entry(broker_symbol: str, *, exit_side: str = "BUY",
                          qty: int = 65, account: str = "acct1") -> str:
    """Insert a FILLED entry order opposing ``exit_side`` for ``broker_symbol``.

    A BUY exit covers a SELL (short) entry; a SELL exit closes a BUY (long) entry.
    """
    import db.live_models as lm

    entry_side = "SELL" if exit_side.upper() == "BUY" else "BUY"
    oid = f"SEED-{uuid.uuid4().hex[:8]}"
    await lm.insert_live_order({
        "id": oid,
        "status": "CREATED",
        "execution_broker": "ZERODHA",
        "execution_account_id": account,
        "broker_symbol": broker_symbol,
        "broker_order_id": f"B-{oid}",
        "order_side": entry_side,
        "transaction_type": entry_side,
        "correlation_id": f"seed-entry-{oid}",
        "requested_qty": qty,
    })
    await lm.update_live_order_status(oid, "FILLED", enforce_transition=False)
    return oid
