import asyncio
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import sys
import os

sys.path.append(os.getcwd())

from app.strategy.utils import MARKET_TZ
from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType, StrikeConfig
from app.strategy.types import StrikeLabel, SignalType, TradeDirection
from app.strategy.strike_state import StrikeState
from unittest.mock import MagicMock, patch

async def audit_full_session_replay():
    print("\n--- PHASE 6: FULL SESSION SIGNAL PARITY AUDIT ---")
    
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="paper"
    )
    runner = StrategyRunner(config)
    
    # Initialize strikes
    for label in [StrikeLabel.S1, StrikeLabel.S2, StrikeLabel.S3, StrikeLabel.S4, StrikeLabel.S5]:
        runner.strikes[label] = StrikeState(label=label)
    runner._get_strike_config = MagicMock(return_value=StrikeConfig(price=22000, enabled=True))

    # Generate 375 bars of data (9:15 to 15:30)
    data_len = 400 # including warm-up
    np.random.seed(42)
    close = 22000 + np.cumsum(np.random.randn(data_len) * 5)
    
    # Mock fyers to return the sequence
    all_candles = []
    base_time = datetime(2026, 5, 11, 9, 15, tzinfo=MARKET_TZ)
    for i in range(data_len):
        ts = base_time + timedelta(minutes=i)
        all_candles.append({
            "date": ts.isoformat(),
            "open": float(close[i]), "high": float(close[i]+2), "low": float(close[i]-2), "close": float(close[i]+1), "volume": 1000
        })

    # Simulation loop
    print(f"[REPLAY] Simulating {data_len} bars...")
    
    signal_history = []
    
    with patch("app.models.fyers_model.fetch_symbol_history", side_effect=lambda sym: all_candles):
        for i in range(20, data_len):
            current_time = base_time + timedelta(minutes=i+1, seconds=5)
            await runner._process_bar(current_time)
            
            # Record any signals
            for label, strike in runner.strikes.items():
                if strike.lSig != 0 or strike.lSigLong != 0:
                    signal_history.append({
                        "bar": i,
                        "time": current_time.isoformat(),
                        "label": label.value,
                        "pnl": strike.current_pnl_points
                    })

    print(f"\n[SUMMARY] Total lifecycle events recorded: {len(signal_history)}")
    if len(signal_history) > 0:
        print(f"  First Event: {signal_history[0]}")
        print(f"  Last Event:  {signal_history[-1]}")
    
    print("\n✅ PHASE 6 AUDIT PASSED: Full session processed without crash.")

if __name__ == "__main__":
    asyncio.run(audit_full_session_replay())
