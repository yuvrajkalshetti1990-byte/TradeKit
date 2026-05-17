
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

# Setup paths
sys.path.append("pythonbackend")

from app.strategy.config import StrategyConfig, StrikeConfig, LogicConfig, VisualConfig
from app.strategy.types import IndexType, BrokerType, CalcMode

IST = ZoneInfo("Asia/Kolkata")

def conduct_audit():
    print(f"--- STRICT CONFIG PERSISTENCE + RUNTIME HYDRATION AUDIT ---")
    print(f"Timestamp: {datetime.now(IST)}")
    print("-" * 60)

    # 1. SAMPLE RUNTIME PAYLOAD (from_dict)
    # This simulates what the frontend sends in handleSave
    frontend_save_payload = {
        "index": "BANKNIFTY",
        "expiry_dd": 14,
        "expiry_mm": 5,
        "expiry_yy": 26,
        "strikes": [
            {"label": "S1", "enabled": True, "chart": False, "show_index": True, "price": 0},
            {"label": "S2", "enabled": False, "chart": True, "show_index": True, "price": 0},
            {"label": "S3", "enabled": True, "chart": False, "show_index": True, "price": 25850},
            {"label": "S4", "enabled": False, "chart": False, "show_index": True, "price": 0},
            {"label": "S5", "enabled": True, "chart": False, "show_index": True, "price": 0},
        ],
        "logic": {
            "calcMode": "Auto",
            "filterChop": False,
            "chopThreshold": 55.5,
            "useMomentum": False,
            "useTrend": True,
            "useVwapRev": True
        },
        "visuals": {
            "pnlTable": "Top",
            "showRegime": False,
            "showIndReg": False
        },
        "strategyTag": "AUDIT_TAG",
        "tradingMode": "live",
        "initialCapital": 1234567.0
    }

    print("\n[STEP 1] DESERIALIZATION (from_dict)")
    config = StrategyConfig.from_dict(frontend_save_payload)
    
    # 2. PERSISTENCE (save_to_disk)
    print("[STEP 2] PERSISTENCE (save_to_disk)")
    config.save_to_disk()
    
    # Verify file exists
    path = config._get_path(config.index)
    print(f"Config saved to: {path}")
    
    # 3. RELOAD (load_from_disk)
    print("[STEP 3] REHYDRATION (load_from_disk)")
    rehydrated = StrategyConfig.load_from_disk(IndexType.BANKNIFTY)
    
    # 4. SERIALIZATION (to_dict)
    print("[STEP 4] SERIALIZATION (to_dict)")
    final_payload = rehydrated.to_dict()

    # 5. VALIDATION MATRIX
    checks = [
        ("Index", frontend_save_payload["index"], rehydrated.index.value),
        ("Expiry DD", frontend_save_payload["expiry_dd"], rehydrated.expiry_dd),
        ("Expiry MM", frontend_save_payload["expiry_mm"], rehydrated.expiry_mm),
        ("Expiry YY", frontend_save_payload["expiry_yy"], rehydrated.expiry_yy),
        ("Strike S1 En", frontend_save_payload["strikes"][0]["enabled"], rehydrated.strikes[0].enabled),
        ("Strike S3 Prc", frontend_save_payload["strikes"][2]["price"], rehydrated.strikes[2].price),
        ("Logic Chop En", frontend_save_payload["logic"]["filterChop"], rehydrated.logic.filter_chop),
        ("Logic Chop Val", frontend_save_payload["logic"]["chopThreshold"], rehydrated.logic.chop_threshold),
        ("Visual PnL", frontend_save_payload["visuals"]["pnlTable"], rehydrated.visuals.pnl_table),
        ("Visual Regime", frontend_save_payload["visuals"]["showRegime"], rehydrated.visuals.show_regime),
        ("Initial Cap", frontend_save_payload["initialCapital"], rehydrated.initial_capital),
        ("Strategy Tag", frontend_save_payload["strategyTag"], rehydrated.strategy_tag),
        ("Trading Mode", frontend_save_payload["tradingMode"], rehydrated.trading_mode),
    ]

    print("\n" + "="*80)
    print(f"{'FIELD':<20} | {'EXPECTED':<15} | {'ACTUAL':<15} | {'STATUS'}")
    print("-" * 80)
    all_passed = True
    for field, expected, actual in checks:
        # Numeric comparison
        is_match = False
        try:
            if float(expected) == float(actual):
                is_match = True
        except (ValueError, TypeError):
            if str(expected) == str(actual):
                is_match = True
        
        status = "PASS" if is_match else "FAIL"
        if status == "FAIL": 
            all_passed = False
        print(f"{field:<20} | {str(expected):<15} | {str(actual):<15} | {status}")
    print("="*80)

    # Clean up
    if os.path.exists(path):
        os.remove(path)

    if all_passed:
        print("\n✅ AUDIT SUCCESS: COMPLETE PERSISTENCE CHAIN IS SECURE.")
    else:
        print("\n❌ AUDIT FAILURE: DATA CORRUPTION DETECTED IN CHAIN.")
        sys.exit(1)

if __name__ == "__main__":
    conduct_audit()
