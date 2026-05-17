import asyncio
import logging
import sys
import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

# Add project root to path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig
from app.strategy.types import IndexType, BrokerType, StrikeLabel
from app.strategy.strike_state import StrikeState

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("RehydrationAudit")

async def run_audit():
    """
    Test 1: Persistence Integrity
    Test 2: Rehydration Parity
    """
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="paper"
    )
    
    runner = StrategyRunner(config)
    
    # 1. Manually seed a strike with session state
    strike = runner.strikes[StrikeLabel.S3]
    strike.day_open = 22000.50
    strike.ce_day_open = 150.25
    strike.pe_day_open = 130.75
    strike.indicators.rsi = 55.5
    
    from app.strategy.types import RecursiveState
    strike.indicators.recursive_state = RecursiveState(
        rsi_avg_gain=10.5,
        rsi_avg_loss=5.2,
        adx_rma=25.0
    )
    
    logger.info("Step 1: Saving state to DB...")
    from db.models import save_strike_state
    await save_strike_state(strike.strike_price, strike.to_dict())
    
    # 2. Simulate Crash (Clear Runner State)
    logger.info("Step 2: Simulating crash (clearing memory)...")
    runner.strikes[StrikeLabel.S3] = StrikeState(label=StrikeLabel.S3, strike_price=strike.strike_price)
    
    # 3. Rehydrate
    logger.info("Step 3: Rehydrating from DB...")
    # Force CRASH_RECOVERY mode for testing
    runner.startup_classification = "CRASH_RECOVERY"
    await runner._sync_strike_state_from_db()
    
    # 4. Verification
    rehydrated = runner.strikes[StrikeLabel.S3]
    
    passed = True
    if rehydrated.day_open != 22000.50:
        logger.error(f"FAIL: day_open mismatch. Expected 22000.50, got {rehydrated.day_open}")
        passed = False
    if rehydrated.ce_day_open != 150.25:
        logger.error(f"FAIL: ce_day_open mismatch. Expected 150.25, got {rehydrated.ce_day_open}")
        passed = False
    if rehydrated.indicators.recursive_state.rsi_avg_gain != 10.5:
        logger.error(f"FAIL: recursive_state mismatch. Got {rehydrated.indicators.recursive_state}")
        passed = False
        
    if passed:
        logger.info("✅ SUCCESS: State rehydration parity verified.")
    else:
        logger.error("❌ FAILURE: State rehydration divergence detected.")
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(run_audit())
