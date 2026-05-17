import asyncio
import sqlite3
from pathlib import Path
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent.parent.parent / "strategy_data.db"

async def migrate():
    if not DB_PATH.exists():
        logger.error(f"Database not found at {DB_PATH}")
        return

    import aiosqlite
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        
        logger.info("Starting heuristic-based telemetry migration...")
        
        # 1. Update origin_type
        # Default to UNKNOWN first to avoid fabrication
        await db.execute("UPDATE trades SET origin_type = 'UNKNOWN'")
        
        # TEST heuristics
        await db.execute("UPDATE trades SET origin_type = 'TEST' WHERE source = 'TEST' OR trade_id LIKE 'AUDIT_%' OR source = 'REPLAY'")
        
        # SIGNAL heuristics (most LIVE trades are SIGNAL)
        await db.execute("UPDATE trades SET origin_type = 'SIGNAL' WHERE source = 'LIVE' AND trade_id NOT LIKE 'AUDIT_%'")
        
        # RECOVERY/SYSTEM heuristics
        # If exit_reason is ENGINE_STOP, it's a system-handled event, but origin is likely SIGNAL.
        # We'll stick to the user's heuristic: "engine-stop orphan rows -> RECOVERY or SYSTEM"
        # I'll use SYSTEM for these.
        await db.execute("UPDATE trades SET origin_type = 'SYSTEM' WHERE exit_reason = 'ENGINE_STOP'")
        
        # 2. Update resolution_type
        # NULL for ACTIVE
        await db.execute("UPDATE trades SET resolution_type = NULL WHERE status = 'ACTIVE'")
        
        # CLOSED for CLOSED
        await db.execute("UPDATE trades SET resolution_type = 'CLOSED' WHERE status = 'CLOSED'")
        
        # CANCELLED_BY_ENGINE_STOP for ENGINE_STOP
        await db.execute("UPDATE trades SET resolution_type = 'CANCELLED_BY_ENGINE_STOP' WHERE status = 'CANCELLED' AND exit_reason = 'ENGINE_STOP'")
        
        # Default CANCELLED for others
        await db.execute("UPDATE trades SET resolution_type = 'FORCE_CLEANUP' WHERE status = 'CANCELLED' AND resolution_type IS NULL")
        
        await db.commit()
        
        # 3. Final Audit
        async with db.execute("SELECT origin_type, COUNT(*) FROM trades GROUP BY origin_type") as cursor:
            origins = await cursor.fetchall()
            logger.info("Migration Result - Origins:")
            for row in origins:
                logger.info(f"  {row[0]}: {row[1]}")
                
        async with db.execute("SELECT resolution_type, COUNT(*) FROM trades GROUP BY resolution_type") as cursor:
            resolutions = await cursor.fetchall()
            logger.info("Migration Result - Resolutions:")
            for row in resolutions:
                logger.info(f"  {row[0] if row[0] else 'OPEN'}: {row[1]}")

if __name__ == "__main__":
    asyncio.run(migrate())
