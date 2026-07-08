import sqlite3
import os
import asyncio
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

# Ensure we can import from the app
sys.path.append("pythonbackend")

DB_PATH = "strategy_data.db"

def setup_test_db():
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Create trades table (Matching real schema from database.py)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            trade_id TEXT PRIMARY KEY,
            index_name TEXT NOT NULL,
            strike_label TEXT NOT NULL,
            strike_price REAL NOT NULL,
            direction TEXT NOT NULL,
            option_type TEXT NOT NULL,
            entry_price REAL NOT NULL,
            entry_time TEXT,
            exit_price REAL,
            exit_time TEXT,
            exit_reason TEXT,
            lots INTEGER NOT NULL,
            realized_pnl REAL,
            status TEXT NOT NULL,
            current_price REAL,
            highest_high REAL,
            lowest_low REAL,
            sl_safe INTEGER DEFAULT 0,
            trailing_sl_active INTEGER DEFAULT 0,
            trailing_sl_level REAL,
            floating_pnl REAL,
            date TEXT,
            prev_regime TEXT,
            execution_score REAL,
            source TEXT DEFAULT 'LIVE',
            is_replay INTEGER DEFAULT 0,
            signal_type TEXT DEFAULT 'TREND'
        )
    """)
    
    # Insert a trade from YESTERDAY
    yesterday_date = "2024-05-09"
    cursor.execute("""
        INSERT INTO trades (trade_id, index_name, strike_label, strike_price, direction, option_type, entry_price, lots, status, date, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, ("OLD_TRADE_1", "NIFTY", "S3", 25800.0, "SHORT", "CE", 100.0, 1, "ACTIVE", yesterday_date, "LIVE"))
    
    # Insert a trade from TODAY
    IST = ZoneInfo("Asia/Kolkata")
    today_date = datetime.now(IST).strftime("%Y-%m-%d")
    cursor.execute("""
        INSERT INTO trades (trade_id, index_name, strike_label, strike_price, direction, option_type, entry_price, lots, status, date, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, ("NEW_TRADE_1", "NIFTY", "S3", 25800.0, "SHORT", "CE", 100.0, 1, "ACTIVE", today_date, "LIVE"))
    
    conn.commit()
    conn.close()

async def test_rehydration():
    from db.models import load_active_trades
    
    IST = ZoneInfo("Asia/Kolkata")
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    
    print(f"Testing rehydration for date: {today_str}")
    
    # This should only return NEW_TRADE_1 because it filters by date
    trades = await load_active_trades("NIFTY", today_str)
    
    print(f"Loaded {len(trades)} active trades.")
    for t in trades:
        print(f" - Trade ID: {t.trade_id} | Date: {today_str}")
    
    ids = [t.trade_id for t in trades]
    
    if "OLD_TRADE_1" in ids:
        print("❌ FAILURE: Yesterday's trade was rehydrated!")
        sys.exit(1)
    elif "NEW_TRADE_1" not in ids:
        print("❌ FAILURE: Today's trade was NOT rehydrated!")
        sys.exit(1)
    else:
        print("✅ SUCCESS: Only today's trades were rehydrated.")

if __name__ == "__main__":
    setup_test_db()
    try:
        asyncio.run(test_rehydration())
    finally:
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
