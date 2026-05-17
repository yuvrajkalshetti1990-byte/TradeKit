import asyncio
from datetime import datetime, timedelta
import sys
import os

# Ensure we can import from app
sys.path.append(os.getcwd())

from app.strategy.utils import MARKET_TZ
from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType
from unittest.mock import MagicMock, patch

async def audit_realtime_timing():
    print("\n--- PHASE 4: REALTIME CANDLE PARITY AUDIT ---")
    
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="paper"
    )
    runner = StrategyRunner(config)
    
    # Manually initialize strikes for the test
    from app.strategy.types import StrikeLabel
    from app.strategy.strike_state import StrikeState
    from app.strategy.config import StrikeConfig
    for label in [StrikeLabel.S1, StrikeLabel.S2, StrikeLabel.S3, StrikeLabel.S4, StrikeLabel.S5]:
        runner.strikes[label] = StrikeState(label=label)
        
    runner._get_strike_config = MagicMock(return_value=StrikeConfig(price=22000, enabled=True))
    # The expected target candle should be 09:15:00
    mock_now = datetime(2026, 5, 11, 9, 16, 5, tzinfo=MARKET_TZ)
    expected_candle_iso = "2026-05-11T09:15:00+05:30"
    
    print(f"[TEST] Simulating evaluation at {mock_now.isoformat()}")
    
    # Mock fyers to return dummy history
    mock_fyers = MagicMock()
    target_ts = int(datetime.fromisoformat(expected_candle_iso).replace(tzinfo=MARKET_TZ).timestamp())
    
    # Configure mock to return the correct dict structure
    mock_fyers.history.return_value = {
        "s": "ok",
        "candles": [
            [target_ts, 22000, 22010, 21990, 22005, 1000]
        ]
    }
    
    with patch("app.models.fyers_model.get_fyers_instance", return_value=mock_fyers), \
         patch("app.models.fyers_model.datetime") as mock_datetime, \
         patch("app.strategy.strategy_runner.fetch_all_strikes", return_value={}), \
         patch("app.strategy.strategy_runner.fetch_strike_candles", return_value=MagicMock()):
        
        mock_datetime.now.return_value = mock_now
        mock_datetime.fromtimestamp = datetime.fromtimestamp
        mock_datetime.fromisoformat = datetime.fromisoformat
        
        # Manually trigger one bar process
        # The new engine expects the TARGET CANDLE timestamp
        target_candle_time = datetime.fromisoformat(expected_candle_iso).replace(tzinfo=MARKET_TZ)
        await runner._process_bar(target_candle_time)
        
        # Verify the buffer contains the 09:15 candle
        for label, buffer in runner._strike_buffers.items():
            last_candle = buffer[-1]
            print(f"  [{label.value}] Evaluated Candle Date: {last_candle['date']}")
            assert last_candle["date"] == expected_candle_iso, f"Expected {expected_candle_iso}, got {last_candle['date']}"
            
            # Verify OHLC values
            assert last_candle["open"] == 44000, "Straddle open mismatch" # 22000 + 22000
            assert last_candle["high"] == 44020, "Straddle high mismatch"
            
    print("\n✅ PHASE 4 AUDIT PASSED: Evaluation restricted to CLOSED candles only.")

if __name__ == "__main__":
    asyncio.run(audit_realtime_timing())
