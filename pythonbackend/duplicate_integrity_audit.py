import asyncio
import sqlite3
import os
import sys
import uuid
import math
from datetime import datetime
from zoneinfo import ZoneInfo

# Setup paths
sys.path.append("pythonbackend")

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig
from app.strategy.types import IndexType, StrikeLabel, TradeSource, TradeDirection
from app.strategy.signal_engine import SignalResult
from app.strategy.entry_engine import can_enter_long, can_enter_short
from db.database import init_db, get_db_connection
from db.models import load_active_trades, save_trade

IST = ZoneInfo("Asia/Kolkata")

async def setup_test_env():
    import db.database
    print(f"DEBUG: db.database.DB_PATH = {db.database.DB_PATH.absolute()}")
    print(f"DEBUG: Current CWD = {os.getcwd()}")
    if os.path.exists(db.database.DB_PATH):
        os.remove(db.database.DB_PATH)
    await init_db()
    # Double check table exists
    async with get_db_connection() as conn:
        cursor = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trades'")
        table = await cursor.fetchone()
        print(f"DEBUG: Table 'trades' exists: {bool(table)}")
        if not table:
            raise RuntimeError("FAILED TO CREATE TRADES TABLE")

def log_test(name, result, evidence):
    status = "PASS" if result else "FAIL"
    print(f"\n{'='*50}")
    print(f"TEST: {name}")
    print(f"RESULT: {status}")
    print(f"EVIDENCE:\n{evidence}")
    print(f"{'='*50}")
    if not result:
        sys.exit(1)

async def test_1_same_candle_duplicate():
    """
    Scenario: Two consecutive entry evaluations for the same strike/direction.
    """
    config = StrategyConfig(index=IndexType.NIFTY)
    runner = StrategyRunner(config)
    label = StrikeLabel.S3
    strike = runner.strikes[label]
    strike.close = 25000.0
    strike.day_open = 24900.0
    
    # Mock signal
    signal = SignalResult(buy=True, sell=False, trig="TEST_LONG")
    
    # 1st Entry
    from app.strategy.strategy_runner import BarData
    bar = BarData(o=24900, h=25100, l=24800, c=25000, ema=24800, vwap=24800, vwma=24800, rsi=60, di_plus=25, di_minus=15, roc=1, chop=20)
    
    await runner._execute_entry(label, signal, TradeSource.LIVE, datetime.now(IST), bar)
    
    # Immediately check if second entry is allowed
    allowed, reason = can_enter_long(
        close=strike.close, ema=bar.ema, vwma=bar.vwma, vwap=bar.vwap,
        t_type="Buy CE", regime="BULLISH",
        lSig=strike.lSig, lSigLong=strike.lSigLong, cnt_long=strike.cnt_long,
        long_en=True, strike_en=True, max_long_trades=0,
        restrict_scope=False, scope_allowed=True, use_strict_long=False,
        in_session=True, can_long_start=True, current_time=datetime.now(IST)
    )
    
    evidence = (
        f"Initial lSigLong: {strike.lSigLong}\n"
        f"Second entry allowed: {allowed}\n"
        f"Rejection reason: {reason}"
    )
    
    log_test("SAME-CANDLE DUPLICATE TEST", not allowed and reason == "already_in_long", evidence)

async def test_2_restart_mid_active():
    """
    Scenario: ACTIVE trade exists in DB, engine restarts.
    """
    await setup_test_env()
    
    # Insert a trade into DB manually
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    conn = sqlite3.connect("strategy_data.db")
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO trades (trade_id, index_name, strike_label, strike_price, direction, option_type, entry_price, lots, status, date, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, ("RESTART_TEST_1", "NIFTY", "S3", 25000.0, "LONG", "STR", 100.0, 1, "ACTIVE", today_str, "LIVE"))
    conn.commit()
    conn.close()
    
    config = StrategyConfig(index=IndexType.NIFTY)
    runner = StrategyRunner(config)
    
    # Hydrate from DB
    await runner._sync_strike_state_from_db()
    
    strike = runner.strikes[StrikeLabel.S3]
    
    # Check if entry is blocked
    allowed, reason = can_enter_long(
        close=25000.0, ema=24800, vwma=24800, vwap=24800,
        t_type="Buy CE", regime="BULLISH",
        lSig=strike.lSig, lSigLong=strike.lSigLong, cnt_long=strike.cnt_long,
        long_en=True, strike_en=True, max_long_trades=0,
        restrict_scope=False, scope_allowed=True, use_strict_long=False,
        in_session=True, can_long_start=True, current_time=datetime.now(IST)
    )
    
    evidence = (
        f"Rehydrated lSigLong: {strike.lSigLong}\n"
        f"Rehydrated Trade ID: {strike.current_trade_id}\n"
        f"Entry allowed: {allowed}\n"
        f"Rejection reason: {reason}"
    )
    
    log_test("RESTART MID-ACTIVE POSITION", not allowed and reason == "already_in_long", evidence)

async def test_3_async_race_simulation():
    """
    Scenario: Simulate overlapping calls to execute entry.
    """
    config = StrategyConfig(index=IndexType.NIFTY)
    runner = StrategyRunner(config)
    label = StrikeLabel.S3
    signal = SignalResult(buy=True, sell=False, trig="RACE_TEST")
    from app.strategy.strategy_runner import BarData
    bar = BarData(o=24900, h=25100, l=24800, c=25000, ema=24800, vwap=24800, vwma=24800, rsi=60, di_plus=25, di_minus=15, roc=1, chop=20)

    # We simulate a race by calling _execute_entry twice simultaneously
    # Since it updates lSigLong synchronously at the START of the method,
    # even with await record_trade_entry, the second call will see the updated lSigLong.
    
    async def entry_task(name):
        # We need to simulate the check-then-execute flow
        allowed, reason = can_enter_long(
            close=25000.0, ema=24800, vwma=24800, vwap=24800,
            t_type="Buy CE", regime="BULLISH",
            lSig=runner.strikes[label].lSig, lSigLong=runner.strikes[label].lSigLong, cnt_long=runner.strikes[label].cnt_long,
            long_en=True, strike_en=True, max_long_trades=0,
            restrict_scope=False, scope_allowed=True, use_strict_long=False,
            in_session=True, can_long_start=True, current_time=datetime.now(IST)
        )
        if allowed:
            await runner._execute_entry(label, signal, TradeSource.LIVE, datetime.now(IST), bar)
            return True, "SUCCESS"
        return False, reason

    results = await asyncio.gather(entry_task("T1"), entry_task("T2"))
    
    evidence = (
        f"Task 1 result: {results[0]}\n"
        f"Task 2 result: {results[1]}\n"
        f"Strike lSigLong: {runner.strikes[label].lSigLong}\n"
        f"Active trade count: {len(runner.state.active_trades)}"
    )
    
    # Only one should succeed
    success_count = len([r for r in results if r[0]])
    log_test("POLLING/ASYNC RACE TEST", success_count == 1, evidence)

async def test_4_ledger_strike_consistency():
    """
    Scenario: Verify StrikeState matches Raw Ledger.
    """
    await setup_test_env()
    config = StrategyConfig(index=IndexType.NIFTY)
    runner = StrategyRunner(config)
    label = StrikeLabel.S3
    strike = runner.strikes[label]
    
    # 1. Start a trade
    signal = SignalResult(buy=False, sell=True, trig="LEDGER_TEST")
    from app.strategy.strategy_runner import BarData
    bar = BarData(o=25000, h=25100, l=24900, c=25050, ema=25100, vwap=25100, vwma=25100, rsi=40, di_plus=15, di_minus=25, roc=-1, chop=20)
    await runner._execute_entry(label, signal, TradeSource.LIVE, datetime.now(IST), bar)
    
    # 2. Verify consistency
    db_trades = await load_active_trades("NIFTY", datetime.now(IST).strftime("%Y-%m-%d"))
    
    evidence = (
        f"Strike lSig: {strike.lSig} (Expected: -1)\n"
        f"Strike current_trade_id: {strike.current_trade_id}\n"
        f"DB Active Trades: {len(db_trades)}\n"
        f"Memory Active Trades: {len(runner.state.active_trades)}\n"
    )
    
    is_consistent = (
        strike.lSig == -1 and
        len(db_trades) == 1 and
        len(runner.state.active_trades) == 1 and
        db_trades[0].trade_id == strike.current_trade_id
    )
    
    log_test("RAW LEDGER vs STRIKE TABLE CONSISTENCY", is_consistent, evidence)

async def run_all_tests():
    print(f"STARTING CRITICAL DUPLICATE INTEGRITY AUDIT - {datetime.now(IST)}")
    await setup_test_env()
    await test_1_same_candle_duplicate()
    await test_2_restart_mid_active()
    await test_3_async_race_simulation()
    await test_4_ledger_strike_consistency()
    print("\n✅ ALL INTEGRITY TESTS PASSED. SYSTEM IS SAFE TO LOCK & PUSH.")

if __name__ == "__main__":
    asyncio.run(run_all_tests())
