"""
Operational-event audit sink.

Moved verbatim from db/models.py in Phase 3 of the architecture modernization
program to break the fyers_model -> db.models -> broker_registry -> fyers_model
import cycle: token/broker modules log operational events through THIS module,
which depends only on db.database. db.models re-exports the name for
compatibility with existing importers.
"""
from __future__ import annotations

import json
from datetime import datetime

from db.database import get_db_connection


async def save_operational_event(
    event_type: str, index_name: str | None = None, strike_label: str | None = None, 
    message: str | None = None, details: dict | None = None
) -> None:
    """Save an operational event (reset, failure, recovery) to the DB."""
    timestamp = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO operational_events 
            (timestamp, event_type, index_name, strike_label, message, details_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp, event_type, index_name, strike_label, 
                message, json.dumps(details) if details else None
            )
        )
        await db.commit()
