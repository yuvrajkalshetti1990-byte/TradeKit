import asyncio
import os
import sys

# Ensure we can import from app
sys.path.append(os.getcwd())

from db.database import get_db_connection
from app.strategy.types import TradeOrigin, TradeResolution

async def migrate_historical_trades():
    print("--- HISTORICAL TRADE MIGRATION ---")
    
    async with get_db_connection() as db:
        # 1. Default all to SIGNAL if NULL (Safe fallback)
        await db.execute("UPDATE trades SET origin_type = 'SIGNAL' WHERE origin_type IS NULL")
        
        # 2. Identify TEST trades
        # - source = 'TEST'
        # - trade_id starts with 'AUDIT_'
        # - trade_id starts with 'TEST_'
        await db.execute("""
            UPDATE trades SET origin_type = 'TEST' 
            WHERE source = 'TEST' 
            OR trade_id LIKE 'AUDIT_%' 
            OR trade_id LIKE 'TEST_%'
        """)
        
        # 3. Identify RECOVERY trades (orphans that were cancelled)
        # These usually have exit_reason like 'ENGINE_STOP' or were cancelled without an operator action
        await db.execute("""
            UPDATE trades SET origin_type = 'RECOVERY'
            WHERE exit_reason IN ('ENGINE_STOP', 'ENGINE_CRASH_RECOVERY', 'MANUAL_CLEANUP')
            AND origin_type = 'SIGNAL'
        """)
        
        # 4. Set resolution_type based on status
        await db.execute("""
            UPDATE trades SET resolution_type = 'CLOSED' 
            WHERE status = 'CLOSED' AND resolution_type IS NULL
        """)
        
        await db.execute("""
            UPDATE trades SET resolution_type = 'CANCELLED_BY_ENGINE_STOP' 
            WHERE status = 'CANCELLED' AND exit_reason = 'ENGINE_STOP' AND resolution_type IS NULL
        """)
        
        await db.execute("""
            UPDATE trades SET resolution_type = 'CANCELLED_BY_RECOVERY' 
            WHERE status = 'CANCELLED' AND exit_reason = 'ENGINE_CRASH_RECOVERY' AND resolution_type IS NULL
        """)
        
        # 5. Handle ambiguous rows
        # If still SIGNAL but reason is weird, set to UNKNOWN
        # (This is a safety catch)
        
        await db.commit()
        
        # Verification counts
        async with db.execute("SELECT origin_type, COUNT(*) FROM trades GROUP BY origin_type") as cursor:
            rows = await cursor.fetchall()
            print("\nMigration Results (Origin Type):")
            for row in rows:
                print(f"  {row[0]}: {row[1]}")

        async with db.execute("SELECT resolution_type, COUNT(*) FROM trades GROUP BY resolution_type") as cursor:
            rows = await cursor.fetchall()
            print("\nMigration Results (Resolution Type):")
            for row in rows:
                print(f"  {row[0]}: {row[1]}")

    print("\n✅ MIGRATION COMPLETE.")

if __name__ == "__main__":
    asyncio.run(migrate_historical_trades())
