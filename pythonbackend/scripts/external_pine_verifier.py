import pandas as pd
import json
import logging
from datetime import datetime
import argparse
from typing import Dict, List, Any

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("ExternalVerifier")

class ExternalPineVerifier:
    """
    Compares Python engine audit logs against external TradingView CSV exports.
    """
    
    def __init__(self, tv_csv_path: str, audit_json_path: str):
        self.tv_csv_path = tv_csv_path
        self.audit_json_path = audit_json_path
        self.precision = 4
        
    def run_audit(self):
        logger.info(f"Loading TradingView Ground Truth: {self.tv_csv_path}")
        tv_df = pd.read_csv(self.tv_csv_path)
        
        logger.info(f"Loading Python Engine Audit: {self.audit_json_path}")
        with open(self.audit_json_path, 'r') as f:
            audit_data = json.load(f)
            
        # Standardize timestamps
        # TradingView usually exports as 'time' or 'Time'
        time_col = 'time' if 'time' in tv_df.columns else 'Time'
        tv_df[time_col] = pd.to_datetime(tv_df[time_col])
        
        mismatches = []
        total_bars = 0
        
        # Mapping for indicator columns (Customize based on TV Export)
        # Assuming TV export has columns named exactly like our indicators or mapped here
        INDICATOR_MAP = {
            "Supertrend": "supertrend",
            "ATR": "atr",
            "VWMA": "vwma",
            "ROC": "roc",
            "CHOP": "chop",
            "ADX": "adx"
        }
        
        for i, row in tv_df.iterrows():
            ts = row[time_col].isoformat()
            total_bars += 1
            
            # Find matching bar in audit
            audit_bar = next((b for b in audit_data if b["timestamp"] == ts), None)
            
            if not audit_bar:
                logger.warning(f"MISSING_BAR: No Python audit found for timestamp {ts}")
                continue
                
            # Compare OHLC
            for col in ['open', 'high', 'low', 'close']:
                tv_val = round(float(row[col.capitalize()]), 2)
                py_val = round(float(audit_bar["ohlc"][col[0]]), 2)
                if abs(tv_val - py_val) > 0.01:
                    mismatches.append({
                        "ts": ts,
                        "type": "OHLC_DIVERGENCE",
                        "field": col,
                        "tv": tv_val,
                        "py": py_val
                    })

            # Compare Indicators
            for tv_col, py_key in INDICATOR_MAP.items():
                if tv_col in row:
                    tv_val = round(float(row[tv_col]), self.precision)
                    py_val = round(float(audit_bar["indicators"].get(py_key, 0)), self.precision)
                    
                    if abs(tv_val - py_val) > 0.001:
                        mismatches.append({
                            "ts": ts,
                            "type": "INDICATOR_DIVERGENCE",
                            "field": py_key,
                            "tv": tv_val,
                            "py": py_val
                        })
            
            # Compare Regime
            if "Regime" in row:
                if row["Regime"] != audit_bar["regime"]:
                    mismatches.append({
                        "ts": ts,
                        "type": "REGIME_DIVERGENCE",
                        "tv": row["Regime"],
                        "py": audit_bar["regime"]
                    })
                    
            # Compare Signals
            if "Signal" in row:
                if row["Signal"] != audit_bar["signal"]:
                    mismatches.append({
                        "ts": ts,
                        "type": "SIGNAL_DIVERGENCE",
                        "tv": row["Signal"],
                        "py": audit_bar["signal"]
                    })

        self._report(mismatches, total_bars)

    def _report(self, mismatches: List[Dict], total_bars: int):
        parity_count = total_bars - len(mismatches)
        parity_pct = (parity_count / total_bars) * 100 if total_bars > 0 else 0
        
        print("\n" + "="*50)
        print("EXTERNAL PINE VERIFICATION REPORT")
        print("="*50)
        print(f"Total Bars Evaluated: {total_bars}")
        print(f"Mismatches Detected:  {len(mismatches)}")
        print(f"Parity Percentage:    {parity_pct:.2f}%")
        print("="*50)
        
        if mismatches:
            print("\nFirst 5 Divergences:")
            for m in mismatches[:5]:
                print(f"[{m['ts']}] {m['type']} | Field: {m.get('field', 'N/A')} | TV: {m['tv']} | PY: {m['py']}")
        else:
            print("\n✅ PERFECT PARITY ACHIEVED AGAINST EXTERNAL GROUND TRUTH.")
        print("="*50 + "\n")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="External Pine Verifier")
    parser.add_argument("--tv", required=True, help="Path to TradingView CSV export")
    parser.add_argument("--audit", required=True, help="Path to Python audit JSON")
    args = parser.parse_args()
    
    verifier = ExternalPineVerifier(args.tv, args.audit)
    verifier.run_audit()
