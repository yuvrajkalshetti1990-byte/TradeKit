import asyncio
import logging
import sys
import os
from datetime import datetime, timedelta

# Add project root to path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.strategy.data_engine import align_and_build_straddle
from app.strategy.types import StrikeLabel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("SyntheticAudit")

def create_mock_candle(ts, close):
    return {
        "date": ts,
        "open": close - 1,
        "high": close + 1,
        "low": close - 2,
        "close": close,
        "volume": 100
    }

async def run_audit():
    """
    PROVE SYNTHETIC DETERMINISM.
    """
    ts = "2024-05-10T09:15:00"
    
    # Leg data
    ce = create_mock_candle(ts, 100.0)
    pe = create_mock_candle(ts, 80.0)
    
    # 1. Runtime Generation
    runtime_straddle = align_and_build_straddle([ce], [pe], label="S3")
    s1 = runtime_straddle[0]
    
    # 2. Replay Generation (Same legs)
    replay_straddle = align_and_build_straddle([ce], [pe], label="S3")
    s2 = replay_straddle[0]
    
    # 3. Verification of Core Invariants
    passed = True
    
    # Invariant: o = ceO + peO
    expected_open = ce["open"] + pe["open"]
    if s1["open"] != expected_open:
        logger.error(f"FAIL: Open mismatch. Expected {expected_open}, got {s1['open']}")
        passed = False
        
    # Invariant: c = ceC + peC
    expected_close = ce["close"] + pe["close"]
    if s1["close"] != expected_close:
        logger.error(f"FAIL: Close mismatch. Expected {expected_close}, got {s1['close']}")
        passed = False
        
    # Invariant: h = max(o, c)
    expected_high = max(s1["open"], s1["close"])
    if s1["high"] != expected_high:
        logger.error(f"FAIL: High mismatch. Expected {expected_high}, got {s1['high']}")
        passed = False
        
    # Invariant: Determinism
    if s1 != s2:
        logger.error("FAIL: Non-deterministic generation! Runtime != Replay")
        passed = False

    # 4. Alignment Failure Proof
    logger.info("Verifying Alignment Failure Handling...")
    fail_straddle = align_and_build_straddle([ce], [], label="S3")
    if len(fail_straddle) != 0:
        logger.error("FAIL: Silent reconstruction allowed for missing leg!")
        passed = False
    else:
        logger.info("✅ SUCCESS: Missing leg correctly handled (fail-closed).")

    if passed:
        logger.info("✅ BINARY PROOF COMPLETE: Synthetic candle generation is deterministic.")
    else:
        logger.error("❌ FAILURE: Synthetic determinism breach detected.")
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(run_audit())
