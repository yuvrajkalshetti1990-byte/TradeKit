import asyncio
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure we can import from app
import sys
sys.path.append(os.getcwd())

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType
from app.models import fyers_model

async def test_invalid_token():
    print("\n[TEST] Invalid Token Audit")
    
    # Setup dummy config
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="live"
    )
    
    runner = StrategyRunner(config)
    
    # Mock fyers instance to return None (no token)
    with patch("app.models.fyers_model.get_fyers_instance", return_value=None):
        try:
            await runner.start()
            print("❌ FAILURE: Engine started without token!")
        except RuntimeError as e:
            print(f"✅ SUCCESS: Caught expected error: {e}")
            assert not runner.state.engine_running, "Engine state leaked to running=true"
            assert runner._task is None, "Polling task was created despite failure"

async def test_expired_token():
    print("\n[TEST] Expired Token Audit")
    
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="live"
    )
    runner = StrategyRunner(config)
    
    # Mock fyers instance to return a dummy model that fails profile fetch
    mock_fyers = MagicMock()
    mock_fyers.get_profile.return_value = {"s": "error", "code": -17, "message": "Token expired"}
    
    with patch("app.models.fyers_model.get_fyers_instance", return_value=mock_fyers):
        try:
            await runner.start()
            print("❌ FAILURE: Engine started with expired token!")
        except RuntimeError as e:
            print(f"✅ SUCCESS: Caught expected error: {e}")
            assert "Broker authentication failed" in str(e)
            assert not runner.state.engine_running, "Engine state leaked to running=true"
            assert runner._task is None, "Warmup task was leaked"

async def main():
    print("--- AUTH FLOW AUDIT ---")
    await test_invalid_token()
    await test_expired_token()
    print("\n--- AUDIT COMPLETE ---")

if __name__ == "__main__":
    asyncio.run(main())
