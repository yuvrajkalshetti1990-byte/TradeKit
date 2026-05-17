import asyncio
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.append(os.getcwd())

from db.database import get_db_connection
from app.strategy.strategy_runner import get_runner
from app.strategy.types import IndexType
from app.models import indicator_model

MARKET_TZ = ZoneInfo("Asia/Kolkata")

async def forensic_audit(timestamp_iso: str, index_name: str = "NIFTY"):
    print(f"--- FORENSIC PARITY AUDIT: {timestamp_iso} [{index_name}] ---")
    
    # 1. Pull Engine State from Database (Audit Log)
    async with get_db_connection() as db:
        # Get the audit event for this specific timestamp
        async with db.execute("""
            SELECT event_type, metadata, timestamp 
            FROM trade_audit_events 
            WHERE timestamp LIKE ? 
            ORDER BY timestamp DESC LIMIT 1
        """, (f"{timestamp_iso}%",)) as cursor:
            audit_row = await cursor.fetchone()

    # 2. Pull Current Live Table State (Simulation)
    # We'll simulate what the API does
    from app.routes.api_routes import nifty_strikes
    # Note: This is complex to run as a script due to Request context, 
    # so we'll simulate the logic directly.
    
    print("\n[PART 1: ENGINE STATE (DB AUDIT)]")
    if audit_row:
        meta = json.loads(audit_row[1])
        print(f"Engine Regime: {meta.get('regime')}")
        print(f"Engine Indicators: {meta.get('indicators')}")
        print(f"Engine Day Open: CE={meta.get('ce_day_open')}, PE={meta.get('pe_day_open')}")
    else:
        print("❌ No DB audit log found for this timestamp.")

    print("\n[PART 2: FORMULA PATH AUDIT]")
    # Dump formulas used for indicators
    print("EMA Length:", indicator_model.EMA_LENGTH)
    print("VWMA Length:", indicator_model.VWMA_LENGTH)
    print("ROC Length:", indicator_model.ROC_LENGTH)
    print("ADX Calculation: Wilder's RMA on DX series")
    
    print("\n[PART 3: SESSION BASELINE SYNC]")
    runner = get_runner(IndexType(index_name))
    if runner:
        print(f"Live Runner Session ID: {runner.session_id}")
        print(f"Live Runner Day Open (Straddle): {runner.state.day_open}")
        for label, strike in runner.strikes.items():
            print(f"Strike {strike.strike_price}: CE_Open={strike.ce_day_open}, PE_Open={strike.pe_day_open}")
    else:
        print("❌ Engine is not currently running in memory.")

    print("\n--- AUDIT COMPLETE ---")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/forensic_parity_audit.py <TIMESTAMP_ISO>")
        sys.exit(1)
    
    ts = sys.argv[1]
    asyncio.run(forensic_audit(ts))
