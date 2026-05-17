import asyncio
import os
import sys
from datetime import datetime
import uuid

# Ensure we can import from app
sys.path.append(os.getcwd())

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType
from app.strategy.types import OptionType, TradeDirection, SignalType, StrikeLabel, TradeOrigin
from db.database import init_db, get_db_connection
from db.models import save_trade, create_engine_session, get_db_active_count
from unittest.mock import MagicMock, patch

async def setup_orphan_state():
    """Injects an orphaned ACTIVE trade and an unclean session into the DB."""
    print("[SETUP] Injecting orphaned state...")
    today = datetime.now().strftime("%Y-%m-%d")
    session_id = f"CRASHED_{uuid.uuid4().hex[:4]}"
    
    # 1. Create a dummy trade object
    from app.strategy.types import TradeState
    trade = TradeState(
        trade_id="NIFTY_ORPHAN_123",
        index=IndexType.NIFTY,
        strike_label=StrikeLabel.S3,
        strike_price=22000.0,
        option_type=OptionType.CE,
        direction=TradeDirection.SHORT,
        signal_type=SignalType.TREND,
        entry_price=100.0,
        entry_time=datetime.now(),
        lots=1,
        origin_type=TradeOrigin.SIGNAL,
        created_session_id=session_id
    )
    
    # 2. Save it as ACTIVE
    await save_trade(trade, status="ACTIVE", date_str=today)
    
    # 3. Create a session that has NO ended_at (simulating crash)
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO engine_sessions (session_id, index_name, started_at) VALUES (?, ?, ?)",
            (session_id, "NIFTY", datetime.now().isoformat())
        )
        await db.commit()
    
    print(f"✅ Injected active trade {trade.trade_id} in session {session_id}")
    return session_id

async def test_crash_recovery():
    print("\n--- PHASE 3: DESTRUCTIVE RECOVERY AUDIT ---")
    
    # Clear existing state for test
    async with get_db_connection() as db:
        await db.execute("DELETE FROM trades WHERE trade_id = 'NIFTY_ORPHAN_123'")
        await db.execute("DELETE FROM engine_sessions WHERE session_id LIKE 'CRASHED_%'")
        await db.commit()
    
    old_session_id = await setup_orphan_state()
    
    # Verify DB has 1 active trade
    count = await get_db_active_count("NIFTY")
    assert count == 1, f"Expected 1 active trade, found {count}"
    
    # Setup runner
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="paper"
    )
    runner = StrategyRunner(config)
    
    # Mock broker to avoid real API calls
    mock_fyers = MagicMock()
    mock_fyers.get_profile.return_value = {"s": "ok", "data": {"name": "Audit Test"}}
    mock_fyers.positions.return_value = {"s": "ok", "netPositions": []}
    
    print("[RUN] Starting engine recovery...")
    with patch("app.models.fyers_model.get_fyers_instance", return_value=mock_fyers), \
         patch("app.strategy.strategy_runner.fetch_all_strikes", return_value={}), \
         patch("app.strategy.strategy_runner.fetch_strike_candles", return_value=MagicMock()):
        
        # Start the engine (this should trigger reconciliation)
        # We wrap in timeout because we don't want the polling loop to run forever
        try:
            await asyncio.wait_for(runner.start(), timeout=2.0)
        except asyncio.TimeoutError:
            print("[RUN] Engine started and polling. Stopping for verification.")
        
    # VERIFICATION
    print("\n[VERIFY] Post-recovery state check...")
    
    # 1. Active count in DB should be 0
    new_count = await get_db_active_count("NIFTY")
    print(f"Active trades in DB: {new_count}")
    
    # 2. Check the orphaned trade status
    async with get_db_connection() as db:
        async with db.execute("SELECT status, resolution_type, exit_reason FROM trades WHERE trade_id = 'NIFTY_ORPHAN_123'") as cursor:
            row = await cursor.fetchone()
            print(f"Orphan Trade Final State: status={row[0]}, resolution={row[1]}, reason={row[2]}")
            assert row[0] == "CANCELLED", "Trade was not cancelled"
            assert row[1] == "CANCELLED_BY_RECOVERY", "Wrong resolution type"
            assert row[2] == "ENGINE_CRASH_RECOVERY", "Wrong exit reason"

    # 3. Check audit events
    async with get_db_connection() as db:
        async with db.execute("SELECT event_type, new_status FROM trade_audit_events WHERE trade_id = 'NIFTY_ORPHAN_123'") as cursor:
            events = await cursor.fetchall()
            print(f"Audit Events Found: {len(events)}")
            assert any(e[0] == "SYSTEM_CANCELLATION" for e in events), "No cancellation event found"

    print("\n✅ PHASE 3 AUDIT PASSED: Deterministic Crash Recovery Verified.")

if __name__ == "__main__":
    asyncio.run(test_crash_recovery())
