
import json
import os
import sys
from dataclasses import asdict

# Setup paths
sys.path.append("pythonbackend")

from app.strategy.config import StrategyConfig, StrikeConfig, LogicConfig, ShortStrategyConfig, LongStrategyConfig
from app.strategy.types import IndexType, BrokerType, CalcMode

def audit_persistence():
    print("STARTING CONFIG PERSISTENCE AUDIT")
    
    # 1. Create a complex config
    original = StrategyConfig(
        index=IndexType.BANKNIFTY,
        broker=BrokerType.FYERS,
        expiry_dd=15,
        expiry_mm=6,
        expiry_yy=26,
        initial_capital=500000.0,
        trading_mode="paper"
    )
    
    # Modify some strikes
    original.strikes[0].enabled = True
    original.strikes[0].price = 25000.0
    original.strikes[4].enabled = True
    
    # Modify logic
    original.logic.filter_chop = False
    original.logic.chop_threshold = 50.0
    
    # 2. Serialize to dict (to_dict)
    data = original.to_dict()
    print("\n[A] Serialized Dict (to_dict):")
    # print(json.dumps(data, indent=2))
    
    # 3. Save to disk (simulated)
    path = "audit_strategy_config.json"
    with open(path, "w") as f:
        json.dump(data, f, indent=4)
    print(f"\n[B] Saved to {path}")
    
    # 4. Reload from dict (from_dict)
    reloaded = StrategyConfig.from_dict(data)
    print("\n[C] Reloaded from Dict (from_dict)")
    
    # 5. Compare fields
    fields_to_check = [
        "index", "broker", "expiry_dd", "expiry_mm", "expiry_yy", "initial_capital", "trading_mode"
    ]
    
    results = []
    for field in fields_to_check:
        orig_val = getattr(original, field)
        rel_val = getattr(reloaded, field)
        passed = (orig_val == rel_val)
        results.append({
            "field": field,
            "original": str(orig_val),
            "reloaded": str(rel_val),
            "status": "PASS" if passed else "FAIL"
        })
        
    # Check strikes
    for i in range(5):
        orig_s = original.strikes[i]
        rel_s = reloaded.strikes[i]
        passed = (orig_s.enabled == rel_s.enabled and orig_s.price == rel_s.price)
        results.append({
            "field": f"strike_{i}_enabled",
            "original": str(orig_s.enabled),
            "reloaded": str(rel_s.enabled),
            "status": "PASS" if passed else "FAIL"
        })
        results.append({
            "field": f"strike_{i}_price",
            "original": str(orig_s.price),
            "reloaded": str(rel_s.price),
            "status": "PASS" if passed else "FAIL"
        })

    # Check Logic
    results.append({
        "field": "logic_filter_chop",
        "original": str(original.logic.filter_chop),
        "reloaded": str(reloaded.logic.filter_chop),
        "status": "PASS" if original.logic.filter_chop == reloaded.logic.filter_chop else "FAIL"
    })
    
    print("\n--- FIELD VALIDATION MATRIX ---")
    print(f"{'FIELD':<25} | {'ORIGINAL':<15} | {'RELOADED':<15} | {'STATUS':<6}")
    print("-" * 70)
    all_passed = True
    for res in results:
        print(f"{res['field']:<25} | {res['original']:<15} | {res['reloaded']:<15} | {res['status']:<6}")
        if res['status'] == "FAIL":
            all_passed = False
            
    if all_passed:
        print("\n✅ BACKEND PERSISTENCE CHAIN PASS")
    else:
        print("\n❌ BACKEND PERSISTENCE CHAIN FAIL")
        
    # Clean up
    if os.path.exists(path):
        os.remove(path)

if __name__ == "__main__":
    audit_persistence()
