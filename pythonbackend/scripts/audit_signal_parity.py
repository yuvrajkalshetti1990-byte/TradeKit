import math
from typing import Any, List, Dict
import os
import sys

# Ensure we can import from app
sys.path.append(os.getcwd())

from app.strategy.indicators import compute_all_indicators
from app.strategy.signal_engine import proc_signal, BarData
from app.strategy.types import StrikeLabel

def shadow_rma(values: List[float], length: int) -> List[float | None]:
    """Shadow implementation of Pine's ta.rma"""
    alpha = 1.0 / length
    res = [None] * len(values)
    
    # Pine seeds RMA with SMA of first 'length' bars
    sum_vals = 0.0
    for i in range(length):
        sum_vals += values[i]
    
    res[length - 1] = sum_vals / length
    
    for i in range(length, len(values)):
        res[i] = alpha * values[i] + (1 - alpha) * res[i-1]
        
    return res

def shadow_rsi(closes: List[float], length: int) -> List[float | None]:
    """Shadow implementation of Pine's ta.rsi"""
    gains = [0.0] * len(closes)
    losses = [0.0] * len(closes)
    
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i-1]
        gains[i] = max(diff, 0)
        losses[i] = max(-diff, 0)
        
    avg_gain = shadow_rma(gains, length)
    avg_loss = shadow_rma(losses, length)
    
    rsi = [None] * len(closes)
    for i in range(len(closes)):
        if avg_gain[i] is None or avg_loss[i] is None:
            continue
        if avg_loss[i] == 0:
            rsi[i] = 100
        else:
            rs = avg_gain[i] / avg_loss[i]
            rsi[i] = 100 - (100 / (1 + rs))
    return rsi

def generate_test_data(n=200) -> List[Dict[str, Any]]:
    """Generates synthetic candles for parity testing."""
    candles = []
    base_price = 10000.0 # Use NIFTY-like price
    for i in range(n):
        # 1. Warmup (bars 0-50) - flat
        if i < 50:
            price = base_price
        # 2. Bull run (bars 51-100)
        elif i < 100:
            price = base_price + (i - 50) * 10
        # 3. Bear drop (bars 101-150)
        elif i < 150:
            price = candles[-1]['close'] - 15
        # 4. Choppy (bars 151-200)
        else:
            price = candles[-1]['close'] + (5 if i % 2 == 0 else -5)
            
        candles.append({
            "timestamp": f"2026-05-10T09:{i//60:02d}:{i%60:02d}Z",
            "open": price - 0.5,
            "high": price + 1.0,
            "low": price - 1.0,
            "close": price,
            "volume": 1000,
            "c_volume_total": 1000 * (i + 1)
        })
    return candles

def run_audit():
    print("--- SIGNAL PARITY AUDIT ---")
    data = generate_test_data(200)
    
    # 1. Run Production Indicators
    prod_results = compute_all_indicators(data)
    
    # 2. Run Shadow Indicators (RSI test)
    closes = [c['close'] for c in data]
    shadow_rsi_vals = shadow_rsi(closes, 14)
    
    # 3. Compare RSI
    print("\n[STEP 1] RSI Parity Check")
    mismatches = 0
    for i in range(50, 200): # Start after warmup
        p = prod_results['rsi'][i]
        s = shadow_rsi_vals[i]
        if p is None or s is None:
            continue
        if abs(p - s) > 0.0001:
            print(f"❌ RSI Mismatch at bar {i}: Prod={p:.4f}, Shadow={s:.4f}")
            mismatches += 1
    
    if mismatches == 0:
        print("✅ RSI Parity: 100%")
    
    # 4. Signal Logic Trace
    print("\n[STEP 2] Signal Logic Trace (Bar 80 - Bull Run)")
    # Prepare BarData for bar 80
    bar_idx = 80
    curr = data[bar_idx]
    prev = data[bar_idx - 1]
    
    bar_data = BarData(
        o=curr['open'], c=curr['close'], h=curr['high'], l=curr['low'],
        ema=prod_results['ema'][bar_idx],
        vwap=prod_results['vwap'][bar_idx],
        vwma=prod_results['vwma'][bar_idx],
        rsi=prod_results['rsi'][bar_idx],
        di_plus=prod_results['plus_di'][bar_idx],
        di_minus=prod_results['minus_di'][bar_idx],
        roc=prod_results['roc'][bar_idx],
        chop=prod_results['chop'][bar_idx],
        prev_o=prev['open'], prev_c=prev['close'],
        prev_ema=prod_results['ema'][bar_idx-1],
        prev_vwap=prod_results['vwap'][bar_idx-1],
        prev_vwma=prod_results['vwma'][bar_idx-1]
    )
    
    # Pine Rule (Buy): (strict: close>EMA AND (close>VWAP OR close>VWMA)) + RSI>40 + DI+>DI- + ROC>0
    # Our data at bar 30 is in a bull run, should be BUY
    res = proc_signal(
        bar=bar_data, ready=True, enabled=True, in_session=True,
        use_strict=True, filter_chop=True, chop_limit=61.8,
        use_old_logic=True, use_new_logic=True, use_vwap_reversal=False,
        rev_min_size=5.0, crossover_window=0, t_type="NoTrade", regime="—",
        vwap_scope_en=False, vwap_scope_me=False, bars_since_cross=None
    )
    
    print(f"Bar {bar_idx} Signals: Buy={res.buy}, Sell={res.sell}, Trig={res.trig}")
    
    # Manual Binary Validation based on data properties
    # At bar 30: price is rising, RSI > 40, DI+ > DI-, ROC > 0, price > EMA/VWAP/VWMA
    expected_buy = True
    if res.buy == expected_buy:
        print(f"✅ Signal Parity: Expected Buy={expected_buy}, Actual={res.buy}")
    else:
        print(f"❌ Signal Mismatch: Expected Buy={expected_buy}, Actual={res.buy}")

    print("\n--- AUDIT COMPLETE ---")

if __name__ == "__main__":
    run_audit()
