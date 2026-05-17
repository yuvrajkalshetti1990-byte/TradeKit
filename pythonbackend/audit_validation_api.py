
import asyncio
import json
import os
import sys

# Setup paths
sys.path.append("pythonbackend")

from app.strategy.validation_engine import get_validation_metrics

async def audit():
    print("STRICT VALIDATION API CONTRACT AUDIT")
    print("-" * 60)
    
    # Indices to test
    indices = ["NIFTY", "BANKNIFTY", "NON_EXISTENT"]
    
    for idx in indices:
        print(f"\nAUDITING INDEX: {idx}")
        try:
            data = await get_validation_metrics(idx)
            print("Payload Structure:")
            print(json.dumps(data, indent=2))
            
            # Check for expected fields
            expected_summary = ["net_pnl", "win_rate", "profit_factor", "total_trades", "max_drawdown"]
            expected_integrity = ["duplicates", "restarts", "drift_alerts", "stale_data"]
            expected_badges = ["pine_match", "restart_safe", "duplicate_free", "data_healthy"]
            
            print("\nContract Matrix:")
            print(f"{'Field':<20} | {'Present':<10} | {'Type':<10}")
            
            def check_section(section_name, fields, actual_data):
                section = actual_data.get(section_name, {})
                for f in fields:
                    present = f in section
                    val = section.get(f)
                    print(f"{section_name}.{f:<12} | {str(present):<10} | {type(val).__name__}")

            check_section("summary", expected_summary, data)
            check_section("integrity", expected_integrity, data)
            check_section("badges", expected_badges, data)
            
        except Exception as e:
            print(f"Error auditing {idx}: {e}")

if __name__ == "__main__":
    asyncio.run(audit())
