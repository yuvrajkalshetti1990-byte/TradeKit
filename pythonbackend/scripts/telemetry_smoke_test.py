import sys
import os
from pathlib import Path

# Add project root to path
sys.path.append(str(Path(__file__).parent.parent))

from app.strategy.schemas import ValidationTelemetryResponse

def run_smoke_test():
    print("Running Telemetry Schema Smoke Test...")
    
    # 1. Test Default Serialization
    resp = ValidationTelemetryResponse()
    data = resp.serialize()
    
    expected_summary_keys = [
        "net_pnl", "win_rate", "profit_factor", "signal_trades_today",
        "active_signal_trades", "closed_signal_trades", "cancelled_signal_trades",
        "max_drawdown", "invariant_breach"
    ]
    
    for key in expected_summary_keys:
        if key not in data["summary"]:
            print(f"FAILED: Missing key '{key}' in summary")
            sys.exit(1)
            
    print("SUCCESS: All mandatory summary keys present in default response.")
    
    # 2. Test status mapping
    resp.status = "No data"
    data = resp.serialize()
    if data["status"] != "No data":
        print("FAILED: Status mapping failed")
        sys.exit(1)
        
    print("SUCCESS: Status mapping verified.")
    print("Telemetry Schema Smoke Test PASSED!")

if __name__ == "__main__":
    run_smoke_test()
