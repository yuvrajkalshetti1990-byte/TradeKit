import asyncio
import json
import hashlib
from datetime import datetime
import sys
import os

sys.path.append(os.getcwd())

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType, StrikeConfig
from app.strategy.types import StrikeLabel
from app.strategy.utils import MARKET_TZ

async def certify_scenario(scenario_path):
    with open(scenario_path, "r") as f:
        scenario = json.load(f)
        
    print(f"\n[CERTIFY] Scenario: {scenario['name']}")
    
    config = StrategyConfig(
        index=IndexType.NIFTY,
        broker=BrokerType.FYERS,
        trading_mode="paper"
    )
    runner = StrategyRunner(config)
    
    # Pre-populate strikes based on scenario
    for label_str in scenario["strikes"]:
        label = StrikeLabel(label_str)
        runner._get_strike_config = lambda l, p=22000: StrikeConfig(price=p, enabled=True)
        
    results = []
    
    # Process bars
    candles_count = len(next(iter(scenario["strikes"].values())))
    for i in range(candles_count):
        target_time_str = next(iter(scenario["strikes"].values()))[i]["date"]
        target_time = datetime.fromisoformat(target_time_str)
        
        # Inject data for this bar
        bar_data = {}
        for label_str, candles in scenario["strikes"].items():
            bar_data[StrikeLabel(label_str)] = candles[i]
            
        execution_hash = await runner._process_bar(target_time, bar_data)
        results.append({
            "time": target_time_str,
            "hash": execution_hash
        })
        
    return results

async def main():
    print("--- PARITY CERTIFICATION SUITE ---")
    
    import glob
    scenarios = glob.glob("data/golden_scenarios/*.json")
    report = {
        "certified_at": datetime.now().isoformat(),
        "scenarios": {}
    }
    
    for s in scenarios:
        hashes = await certify_scenario(s)
        report["scenarios"][s] = hashes
        
    with open("certification_report.json", "w") as f:
        json.dump(report, f, indent=2)
        
    print("\n✅ CERTIFICATION COMPLETE: certification_report.json generated.")

if __name__ == "__main__":
    asyncio.run(main())
