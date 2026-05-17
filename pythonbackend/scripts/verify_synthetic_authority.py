import asyncio
import logging
import sys
import os
from datetime import datetime, timedelta

# Add project root to path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.strategy.data_engine import align_and_build_straddle, StrikeCandleSet
from app.strategy.strike_state import StrikeState
from app.strategy.types import StrikeLabel, IndexType, BrokerType
from app.strategy.config import StrategyConfig
from db.models import save_candle_snapshot, get_db_connection

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("SyntheticAuthorityAudit")

async def run_audit():
    """
    PROVE SYNTHETIC AUTHORITY & PERSISTENCE PARITY.
    """
    ts = "2024-05-10T10:00:00"
    strike_price = 22000
    
    # 1. LEG DATA
    ce = {"date": ts, "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 1000}
    pe = {"date": ts, "open": 80.0, "high": 85.0, "low": 75.0, "close": 78.0, "volume": 500}
    
    # 2. RUNTIME GENERATION (Authority Layer)
    logger.info("Step 1: Runtime Generation...")
    runtime_straddle, failed = align_and_build_straddle([ce], [pe], label="S3")
    runtime_candle = runtime_straddle[0]
    
    # 3. PERSISTENCE
    logger.info("Step 2: Persisting Synthetic Candle...")
    straddle_sym = f"STRADDLE:NIFTY:{strike_price}"
    await save_candle_snapshot(straddle_sym, ts, runtime_candle, is_straddle=True)
    
    # 4. RESTART RECOVERY (Fetch from DB)
    logger.info("Step 3: Simulating Restart Recovery...")
    async with get_db_connection() as db:
        async with db.execute("SELECT * FROM candles WHERE symbol = ? AND timestamp = ?", (straddle_sym, ts)) as cursor:
            db_row = await cursor.fetchone()
            db_candle = dict(db_row)
            
    # 5. BINARY COMPARISON
    passed = True
    
    # Check core fields
    fields = ["open", "high", "low", "close", "volume"]
    for f in fields:
        if runtime_candle[f] != db_candle[f]:
            logger.error(f"FAIL: Runtime vs DB mismatch on {f}! Runtime={runtime_candle[f]}, DB={db_candle[f]}")
            passed = False
            
    # Prove Invariants (Pine Script Parity)
    if runtime_candle["open"] != (ce["open"] + pe["open"]):
        logger.error("FAIL: Straddle Open != CE Open + PE Open")
        passed = False
        
    if runtime_candle["high"] != max(runtime_candle["open"], runtime_candle["close"]):
        logger.error("FAIL: Straddle High must be max(open, close) per Pine Parity")
        passed = False

    if passed:
        logger.info("✅ BINARY PROOF COMPLETE: Runtime Synthetic == Restart Synthetic == Pine Ground Truth")
    else:
        logger.error("❌ FAILURE: Synthetic authority breach detected.")
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(run_audit())
