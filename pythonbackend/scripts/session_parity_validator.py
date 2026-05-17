import asyncio
import json
import logging
import sys
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from copy import deepcopy

# Setup paths
sys.path.append(os.getcwd())

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.config import StrategyConfig, IndexType, BrokerType, StrikeConfig
from app.strategy.strike_state import StrikeState
from app.strategy.types import StrikeLabel, TradeSource, IndicatorSnapshot
from app.strategy.hashing import compute_execution_hash, get_strategy_state_snapshot
from app.strategy.utils import MARKET_TZ

# Setup logging to file for audit trail
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler("session_audit.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("ParityValidator")

class SessionParityValidator:
    def __init__(self, scenario_path: str):
        with open(scenario_path, "r") as f:
            self.scenario = json.load(f)
        
        self.config = StrategyConfig(
            index=IndexType.NIFTY,
            broker=BrokerType.FYERS,
            trading_mode="paper"
        )
        self.runner = StrategyRunner(self.config)
        self.audit_records = []
        self.divergences = []

    async def run_continuous(self):
        """Replay the full session continuously."""
        logger.info(f"--- STARTING CONTINUOUS SESSION AUDIT: {self.scenario['name']} ---")
        self.runner.reset_state()
        
        # Inject strike configs
        for label_str in self.scenario["strikes"]:
            label = StrikeLabel(label_str)
            self.runner.strikes[label].strike_price = 22000 # dummy
        
        bars = self.scenario["strikes"]["S3"]
        for i, candle in enumerate(bars):
            ts = datetime.fromisoformat(candle["date"])
            
            # Prepare multi-strike data for this bar
            bar_data = {}
            for label_str, candles in self.scenario["strikes"].items():
                bar_data[StrikeLabel(label_str)] = candles[i]
            
            # Process bar
            exec_hash = await self.runner._process_bar(ts, bar_data)
            
            # Record snapshot
            snapshot = get_strategy_state_snapshot(self.runner.state, self.runner.strikes)
            self.audit_records.append({
                "bar": i,
                "ts": ts.isoformat(),
                "hash": exec_hash,
                "snapshot": deepcopy(snapshot)
            })
            
            if i % 50 == 0:
                logger.info(f"Processed bar {i}/{len(bars)} | Hash: {exec_hash[:8]}")

    async def run_with_restarts(self):
        """Replay session with simulated restarts and rehydration."""
        logger.info(f"--- STARTING RESTART RECOVERY AUDIT ---")
        runner_restart = StrategyRunner(self.config)
        runner_restart.reset_state()
        
        bars = self.scenario["strikes"]["S3"]
        continuous_hashes = [r["hash"] for r in self.audit_records]
        
        # Initial state save (bar -1)
        saved_strike_states = {label: strike.to_dict() for label, strike in runner_restart.strikes.items()}
        saved_strategy_state = {
            "bar_index": runner_restart.state.bar_index,
            "regime": runner_restart.state.regime,
            "directional_state": runner_restart.state.directional_state,
            "current_time": runner_restart.state.current_time
        }

        for i in range(len(bars)):
            ts = datetime.fromisoformat(bars[i]["date"])
            bar_data = {StrikeLabel(l): c[i] for l, c in self.scenario["strikes"].items()}
            
            # Simulate Crash at Bar 100, 200, 300
            if i in [100, 200, 300]:
                logger.warning(f"SIMULATING ENGINE CRASH @ bar {i}")
                # Rehydrate from the state saved AFTER bar i-1
                runner_restart = StrategyRunner(self.config)
                
                # Rehydrate StrategyState
                runner_restart.state.bar_index = saved_strategy_state["bar_index"]
                runner_restart.state.regime = saved_strategy_state["regime"]
                runner_restart.state.directional_state = saved_strategy_state["directional_state"]
                runner_restart.state.current_time = saved_strategy_state["current_time"]

                for label_str, state_dict in saved_strike_states.items():
                    label = StrikeLabel(label_str)
                    runner_restart.strikes[label] = StrikeState.from_dict(state_dict)
                logger.info("ENGINE RESTARTED AND REHYDRATED FROM PREVIOUS BAR STATE.")

            exec_hash = await runner_restart._process_bar(ts, bar_data)
            
            # Save state AFTER processing bar i
            saved_strike_states = {label: strike.to_dict() for label, strike in runner_restart.strikes.items()}
            saved_strategy_state = {
                "bar_index": runner_restart.state.bar_index,
                "regime": runner_restart.state.regime,
                "directional_state": runner_restart.state.directional_state,
                "current_time": runner_restart.state.current_time
            }
            
            # Compare with continuous run
            if exec_hash != self.audit_records[i]["hash"]:
                logger.error(f"DIVERGENCE DETECTED @ bar {i} ({ts})")
                logger.error(f"  Continuous: {self.audit_records[i]['hash']}")
                logger.error(f"  Restart:    {exec_hash}")
                self.divergences.append({
                    "bar": i,
                    "ts": ts.isoformat(),
                    "type": "RESTART_DIVERGENCE",
                    "continuous": self.audit_records[i]["snapshot"],
                    "restart": get_strategy_state_snapshot(runner_restart.state, runner_restart.strikes)
                })
            
        if not self.divergences:
            logger.info("✅ RESTART RECOVERY PARITY: 100%")

    def generate_report(self):
        report = {
            "session_name": self.scenario["name"],
            "total_bars": len(self.audit_records),
            "mismatch_count": len(self.divergences),
            "parity_percentage": (1 - len(self.divergences)/len(self.audit_records)) * 100 if self.audit_records else 0,
            "first_divergence": self.divergences[0]["ts"] if self.divergences else None,
            "divergences": self.divergences
        }
        
        with open("full_session_parity_results.json", "w") as f:
            json.dump(report, f, indent=2, default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o))
        
        logger.info(f"Report generated: full_session_parity_results.json")

async def main():
    validator = SessionParityValidator("data/golden_scenarios/trending_day.json")
    await validator.run_continuous()
    await validator.run_with_restarts()
    validator.generate_report()

if __name__ == "__main__":
    asyncio.run(main())
