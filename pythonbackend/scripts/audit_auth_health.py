import asyncio
import os
import sys
from datetime import datetime

sys.path.append(os.getcwd())
from db.database import get_db_connection

async def audit_auth_health():
    print("--- AUTHENTICATION FLOW AUDIT ---")
    async with get_db_connection() as db:
        async with db.execute("""
            SELECT event_type, severity, message, timestamp 
            FROM operational_events 
            WHERE event_type IN ('AUTH_FAILURE', 'CLOUDFLARE_BLOCK')
            ORDER BY timestamp DESC
            LIMIT 20
        """) as cursor:
            events = await cursor.fetchall()
            
        if not events:
            print("✅ No auth failures or Cloudflare blocks detected in recent logs.")
            return

        print(f"{'TIMESTAMP':<20} | {'EVENT':<20} | {'SEVERITY':<10} | {'MESSAGE'}")
        print("-" * 100)
        for ts, event, sev, msg in events:
            print(f"{ts:<20} | {event:<20} | {sev:<10} | {msg}")

if __name__ == "__main__":
    asyncio.run(audit_auth_health())
