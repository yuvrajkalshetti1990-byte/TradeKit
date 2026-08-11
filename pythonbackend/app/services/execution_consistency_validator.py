"""LIVE-24 (24D) — Execution consistency validator (DETECT-ONLY).

After a LIVE entry ACKs both legs and creates the strategy trades row, this validator
asserts the cross-record invariant holds:

  * the BROKER_ACK timeline event exists for the execution_id,
  * a trades row exists stamped with THIS execution_id,
  * the live_orders legs stamped with THIS execution_id match the SHAPE the trade
    opened — CE+PE for a straddle, exactly one leg for CE_ONLY / PE_ONLY,
  * every leg maps back to the same trade_id (live_orders.trade_id == trade_id).

C6 Phase 3B — the leg count was hardcoded ``len(legs) < 2``. openingTradeMode
(PR #141) made single-leg strategy positions possible, so a CORRECT CE_ONLY entry
writes exactly one live_orders row and was permanently reported inconsistent. No
trade was harmed (this is detect-only), but the signal was destroyed — and an
operator who learns to ignore consistencyOk is how a real inconsistency later gets
missed. The expected count now comes from ``trades.option_type`` via
``position_shape.legs_of_shape``, the same single authority reconciliation and the
exit path use. STRADDLE behaviour is byte-identical: still exactly 2.

The comparison is ``!=`` rather than ``<``, which additionally catches a DUPLICATE
leg (3 rows for a straddle, 2 for a CE_ONLY) — a real defect the old ``< 2`` could
never see.

It is DETECT-ONLY: on a mismatch it raises ``ConsistencyError`` (message prefixed
``CONSISTENCY_ERROR``) and logs an audit line. It NEVER cancels, closes, flattens, or
recovers — the caller (ExecutionService._live_entry) catches it, logs, and surfaces it
in the returned result. The position is real and ACKed; consistency failure is a
tracking defect to be resolved, not a reason to touch the broker.

Fills are NOT checked at entry-ACK time: broker fills are written asynchronously by
the recon/poller path (live_fill_bridge), so they legitimately do not exist yet when
this runs. Only order/trade/timeline presence and mapping are validated here.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class ConsistencyError(Exception):
    """Raised on a detected execution-consistency mismatch. DETECT-ONLY signal."""


def _fail(execution_id: str | None, trade_id: str | None, detail: str) -> "ConsistencyError":
    msg = f"CONSISTENCY_ERROR execution_id={execution_id} trade_id={trade_id} | {detail}"
    logger.error("EXECUTION_CONSISTENCY_MISMATCH | %s", msg)
    return ConsistencyError(msg)


class ExecutionConsistencyValidator:
    async def validate_entry(self, execution_id: str | None, trade_id: str | None) -> None:
        """Validate the post-ACK cross-record invariant. Raises ConsistencyError on any
        mismatch; returns None when consistent. DETECT-ONLY — mutates nothing."""
        if not execution_id:
            raise _fail(execution_id, trade_id, "missing execution_id")
        if not trade_id:
            raise _fail(execution_id, trade_id, "missing trade_id")

        from db.database import get_db_connection
        from db.live_models import get_execution_events

        # 1) BROKER_ACK timeline event must exist for this execution.
        events = await get_execution_events(execution_id)
        if not any(e.get("event_type") == "BROKER_ACK" for e in events):
            raise _fail(execution_id, trade_id, "no BROKER_ACK timeline event")

        async with get_db_connection() as db:
            # 2) trades row exists with matching execution_id. option_type comes from
            #    the SAME row and the SAME query — it is the entry-time contract for
            #    what shape this position holds (C6: trades.option_type is the shape
            #    authority; config is leg-scoped and mutable, so it is never consulted).
            async with db.execute(
                "SELECT execution_id, option_type FROM trades WHERE trade_id = ?",
                (trade_id,)
            ) as cur:
                trow = await cur.fetchone()
            if trow is None:
                raise _fail(execution_id, trade_id, "trades row not found")
            if isinstance(trow, dict):
                t_exec, t_opt = trow.get("execution_id"), trow.get("option_type")
            else:
                t_exec, t_opt = trow[0], trow[1]
            if t_exec != execution_id:
                raise _fail(execution_id, trade_id,
                            f"trades.execution_id={t_exec} != {execution_id}")

            # 3) the live_orders legs stamped with this execution_id match the shape.
            async with db.execute(
                "SELECT id, trade_id FROM live_orders WHERE execution_id = ?", (execution_id,)
            ) as cur:
                legs = [dict(r) if isinstance(r, dict) else {"id": r[0], "trade_id": r[1]}
                        for r in await cur.fetchall()]

        # Expected count from the trade's own shape. An UNRESOLVABLE option_type
        # (legacy NULL, or a value written before OptionType existed) falls back to 2 —
        # the pre-C6 expectation — so no historical trade changes verdict.
        from app.strategy.position_shape import legs_of_shape
        expected = len(legs_of_shape(t_opt)) or 2
        if len(legs) != expected:
            raise _fail(execution_id, trade_id,
                        f"expected {expected} live_orders legs for optionType={t_opt}, "
                        f"found {len(legs)}")

        # 4) mapping valid — every leg links back to this trade_id.
        bad = [str(o.get("id")) for o in legs if o.get("trade_id") != trade_id]
        if bad:
            raise _fail(execution_id, trade_id,
                        f"live_orders legs not linked to trade: {bad}")

        logger.info("EXECUTION_CONSISTENCY_OK | execution_id=%s | trade=%s | "
                    "optionType=%s | legs=%d", execution_id, trade_id, t_opt, len(legs))
