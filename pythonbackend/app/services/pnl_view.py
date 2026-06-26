"""SPEC-3 T3 — strategy P&L / trades read-view orchestration.

These services own the *assembly* of the dashboard P&L read views (`/pnl` and
`/trades`): runner lookup, DB load, the index/LIVE/today filter, per-row DTO
mapping, and the no-runner envelopes. The route handlers in strategy_routes.py
become thin HTTP adapters (validate index → call view → wrap in the standard
`{"status": "success", "data": ...}` envelope).

Pure row/summary shaping lives in app/services/trade_dto.py (SPEC-3 T2); this
module composes those builders with the runtime/DB reads. Behaviour is
contract-gated by:
  - tests/characterization/test_api_contracts.py            (narrow / no-runner)
  - tests/characterization/test_api_contracts_populated.py  (full / registered runner)

Verbatim extraction — the filter rules, the (currently unused) `active` query
param passthrough, and the operational log line are preserved exactly.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.services.trade_dto import build_pnl_dto, build_trade_dto, empty_pnl_dto
from app.strategy.types import IndexType

logger = logging.getLogger(__name__)


async def get_trades_view(idx: IndexType, active: bool | None = None) -> dict[str, Any]:
    """Assemble the /trades data block for an index.

    Returns {"trades": [...]} — the route wraps it in the success envelope.
    Filters DB trades to source==LIVE AND entry_time on today's date for the
    given index. `active` is accepted for API parity but, as in the original
    route, is not applied to filtering.
    """
    from app.strategy.strategy_runner import get_runner
    from db.models import load_trade_history

    runner = get_runner(idx)
    if runner is None:
        return {"trades": []}

    trades: list[dict] = []
    # We are moving away from in-memory arrays as the source of truth for the API.
    # The database is queried directly for both ACTIVE and CLOSED trades.
    db_trades = await load_trade_history()

    today_str = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")

    active_count = 0
    closed_count = 0

    for row in db_trades:
        # Check index match
        if row["index_name"] != idx.value:
            continue
        # Enforce LIVE filtering
        if row.get("source") != "LIVE":
            continue
        # Enforce TODAY filtering (must match entry_time)
        entry_t = row.get("entry_time", "")
        if not entry_t.startswith(today_str):
            continue

        # Include both ACTIVE and CLOSED trades from DB
        is_active = (row["status"] == "ACTIVE")
        if is_active:
            active_count += 1
        else:
            closed_count += 1

        trades.append(build_trade_dto(row, is_active))

    memory_active = len([t for t in runner.state.active_trades if t.is_active])
    logger.info(
        f"API /trades | DB Active: {active_count} | Memory Active: {memory_active} | "
        f"DB Closed: {closed_count} | Response Total: {len(trades)}"
    )

    return {"trades": trades}


def get_pnl_view(idx: IndexType) -> dict[str, Any]:
    """Assemble the /pnl data block for an index.

    Returns the no-runner empty block when the engine is not running, else the
    populated account + daily P&L summary. The route wraps it in the envelope.
    """
    from app.strategy.strategy_runner import get_runner

    runner = get_runner(idx)
    if runner is None:
        return empty_pnl_dto()

    return build_pnl_dto(
        runner.state.account,
        runner.state.daily,
        len(runner.state.closed_trades),
        len([t for t in runner.state.active_trades if t.is_active]),
    )
