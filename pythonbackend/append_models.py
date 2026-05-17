import asyncio
import json
from datetime import datetime

async def append_functions():
    code_to_append = '''
# ---------------------------------------------------------------------------
# Engine Session & Lifecycle Reconciliation
# ---------------------------------------------------------------------------

async def create_engine_session(session_id: str, index_name: str) -> None:
    """Create a new engine session record."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO engine_sessions (session_id, index_name, started_at) VALUES (?, ?, ?)",
            (session_id, index_name, now_str)
        )
        await db.commit()

async def close_engine_session(session_id: str, termination_type: str) -> None:
    """Close an engine session with a termination type."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            "UPDATE engine_sessions SET ended_at = ?, termination_type = ? WHERE session_id = ?",
            (now_str, termination_type, session_id)
        )
        await db.commit()

async def get_last_engine_session(index_name: str) -> dict | None:
    """Get the last engine session for an index."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM engine_sessions WHERE index_name = ? ORDER BY started_at DESC LIMIT 1",
            (index_name,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return dict(row)
    return None

async def cancel_all_active_trades(index_name: str, exit_reason: str, shutdown_reason: str) -> int:
    """Transition all ACTIVE trades for an index to CANCELLED."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        # First get the count of active trades
        async with db.execute("SELECT COUNT(*) FROM trades WHERE index_name = ? AND status = 'ACTIVE'", (index_name,)) as cursor:
            count = (await cursor.fetchone())[0]
            
        if count > 0:
            await db.execute(
                """
                UPDATE trades 
                SET status = 'CANCELLED', exit_time = ?, exit_reason = ? 
                WHERE index_name = ? AND status = 'ACTIVE'
                """,
                (now_str, exit_reason, index_name)
            )
            # Log this reconciliation
            logger.warning(f"LIFECYCLE RECONCILIATION: Cancelled {count} orphaned ACTIVE trades for {index_name} due to {shutdown_reason}.")
            await db.commit()
            
        return count

async def get_db_active_count(index_name: str, date_str: str = None) -> int:
    """Get the true count of ACTIVE trades from the database."""
    async with get_db_connection() as db:
        query = "SELECT COUNT(*) FROM trades WHERE index_name = ? AND status = 'ACTIVE'"
        params = [index_name]
        if date_str:
            query += " AND date = ?"
            params.append(date_str)
            
        async with db.execute(query, params) as cursor:
            return (await cursor.fetchone())[0]
'''
    with open('pythonbackend/db/models.py', 'a') as f:
        f.write(code_to_append)
        
if __name__ == "__main__":
    asyncio.run(append_functions())
