import asyncio
from datetime import datetime, timedelta
import sys
import os

sys.path.append(os.getcwd())

from app.strategy.utils import MARKET_TZ
from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType, StrikeConfig
from app.strategy.types import StrikeLabel
from app.strategy.strike_state import StrikeState
from unittest.mock import MagicMock, patch

async def audit_session_transition():
    print("\n--- PHASE 7: SESSION TRANSITION AUDIT ---")
    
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

    # 1. Simulate Day 1
    day1 = datetime(2026, 5, 11, 15, 30, tzinfo=MARKET_TZ)
    runner.state.daily.date = "2026-05-11"
    runner.state.daily.short_trades = 5
    
    # Mock candle data for Day 1 (target is 15:29)
    target1 = (day1 - timedelta(minutes=1)).replace(second=0, microsecond=0).isoformat()
    candle1 = {"date": target1, "open": 22000, "high": 22010, "low": 21990, "close": 22005}
    
    with patch("app.models.fyers_model.fetch_symbol_history", return_value=[candle1]):
        target1_dt = datetime.fromisoformat(target1).replace(tzinfo=MARKET_TZ)
        await runner._process_bar(target1_dt)
        print(f"[DAY 1] Date: {runner.state.daily.date}, Trades: {runner.state.daily.short_trades}")
        assert runner.state.daily.short_trades == 5

    # 2. Simulate Day 2 transition (e.g., first bar of next day)
    day2 = datetime(2026, 5, 12, 9, 16, tzinfo=MARKET_TZ) # Process 9:15 candle at 9:16
    target2 = (day2 - timedelta(minutes=1)).replace(second=0, microsecond=0).isoformat()
    candle2 = {"date": target2, "open": 22100, "high": 22110, "low": 22090, "close": 22105}
    
    print("[TRANSITION] Processing first bar of Day 2...")
    with patch("app.models.fyers_model.fetch_symbol_history", return_value=[candle2]):
        target2_dt = datetime.fromisoformat(target2).replace(tzinfo=MARKET_TZ)
        await runner._process_bar(target2_dt)
        
        print(f"[DAY 2] Date: {runner.state.daily.date}, Trades: {runner.state.daily.short_trades}")
        
        # Verify reset
        assert runner.state.daily.date == "2026-05-12"
        assert runner.state.daily.short_trades == 0
        
        # Verify strike-level reset (banked P&L should be 0)
        for label, strike in runner.strikes.items():
            assert strike.banked == 0.0
            assert strike.day_open == 44200 # str_open from candle2 (22100+22100)

    print("\n✅ PHASE 7 AUDIT PASSED: Daily reset and state transition verified.")

if __name__ == "__main__":
    asyncio.run(audit_session_transition())
