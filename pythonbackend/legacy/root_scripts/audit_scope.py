
import asyncio
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

# Setup paths
sys.path.append("pythonbackend")

from app.strategy.validation_engine import get_validation_metrics

async def audit():
    print("STRICT TELEMETRY SCOPE AUDIT")
    print("-" * 60)
    
    IST = ZoneInfo("Asia/Kolkata")
    today = datetime.now(IST).strftime("%Y-%m-%d")
    print(f"Current System Date (IST): {today}")
    
    # 1. Audit NIFTY (which has one trade today in my previous query)
    data = await get_validation_metrics("NIFTY")
    
    print(f"\nAUDIT RESULTS FOR NIFTY:")
    print(f"Today's Trades Counted: {data['summary']['total_trades']}")
    print(f"Integrity Duplicates: {data['integrity']['duplicates']}")
    print(f"Status: {data.get('status', 'OK')}")
    
    # 2. Check the trade details in DB to confirm date
    import aiosqlite
    async with aiosqlite.connect("strategy_data.db") as db:
        async with db.execute("SELECT trade_id, date, source FROM trades WHERE index_name = 'NIFTY'") as cursor:
            rows = await cursor.fetchall()
            print("\nDatabase Contents (NIFTY):")
            for row in rows:
                print(f"TradeID: {row[0]} | Date: {row[1]} | Source: {row[2]}")

if __name__ == "__main__":
    asyncio.run(audit())
