import sys
import os
from datetime import datetime

# Add app to path
sys.path.append(os.getcwd())

from app.strategy.signal_engine import proc_signal, BarData, SignalResult
from app.strategy.regime_engine import classify_price_regime, classify_indicator_regime, classify_trade_type
from app.strategy.types import IndicatorSnapshot, RegimeState

def audit_regime():
    print("=== AUDITING REGIME CLASSIFICATION ===")
    
    # Case 1: BULLISH (Price > Open AND CE Gain >= PE Gain)
    res = classify_price_regime(105, 100, 5, 2)
    print(f"BULLISH Case: {res} | Expected: BULLISH")
    assert res == RegimeState.BULLISH

    # Case 2: BEARISH (Price < Open AND PE Gain > CE Gain)
    res = classify_price_regime(95, 100, 2, 5)
    print(f"BEARISH Case: {res} | Expected: BEARISH")
    assert res == RegimeState.BEARISH

    # Case 3: DECAY (Price < Open AND CE Gain >= PE Gain)
    res = classify_price_regime(95, 100, 5, 2)
    print(f"DECAY Case: {res} | Expected: DECAY")
    assert res == RegimeState.DECAY

    # Case 4: SHORT COV (Price > Open AND PE Gain > CE Gain)
    res = classify_price_regime(105, 100, 2, 5)
    print(f"SHORT COV Case: {res} | Expected: SHORT COV")
    assert res == RegimeState.SHORT_COV

    # Case 5: Boundary Condition (CE Gain == PE Gain, Price < Open)
    res = classify_price_regime(95, 100, 5, 5)
    print(f"BOUNDARY (Equality) Case: {res} | Expected: DECAY")
    assert res == RegimeState.DECAY

    print("✅ REGIME AUDIT PASS\n")

def audit_signals():
    print("=== AUDITING SIGNAL LOGIC ===")
    
    # Setup base data
    bar = BarData(
        o=100.0, c=105.0, h=106.0, l=99.0,
        ema=102.0, vwap=101.0, vwma=100.5,
        rsi=55.0, di_plus=25.0, di_minus=15.0, roc=2.0, chop=45.0,
        prev_ema=101.5, prev_vwap=101.2, prev_vwma=100.8 # No cross yet
    )

    # Case 1: Simple Buy Signal
    res = proc_signal(
        bar=bar, ready=True, enabled=True, in_session=True, 
        use_strict=True, filter_chop=True, chop_limit=61.8,
        use_old_logic=True, use_new_logic=True, use_vwap_reversal=False,
        rev_min_size=5.0, crossover_window=0, t_type="Buy CE", regime="BULLISH",
        vwap_scope_en=False, vwap_scope_me=False, bars_since_cross=None
    )
    print(f"BUY CE Case: buy={res.buy} | Expected: True")
    assert res.buy == True

    # Case 2: Trend Crossover Sell (New Logic)
    # Force a crossunder: prev_ema >= prev_vwap and curr_ema < curr_vwap
    bar_cross = BarData(
        o=100.0, c=95.0, h=101.0, l=94.0,
        ema=98.0, vwap=99.0, vwma=97.0, # curr_ema < vwap
        rsi=35.0, di_plus=15.0, di_minus=25.0, roc=-2.0, chop=45.0,
        prev_ema=100.0, prev_vwap=99.5, # prev_ema > vwap (Cross happened)
        prev_vwma=99.0
    )
    res = proc_signal(
        bar=bar_cross, ready=True, enabled=True, in_session=True, 
        use_strict=True, filter_chop=True, chop_limit=61.8,
        use_old_logic=False, use_new_logic=True, use_vwap_reversal=False,
        rev_min_size=5.0, crossover_window=0, t_type="NoTrade", regime="BEARISH",
        vwap_scope_en=False, vwap_scope_me=False, bars_since_cross=0
    )
    print(f"TREND SELL Case: sell={res.sell} trig={res.trig} | Expected: True, NEW")
    assert res.sell == True
    assert res.trig == "NEW"

    # Case 3: VWAP Reversal (Bull -> Bear reversal)
    # prev_c > prev_o (Green), prev_c > prev_vwap
    # curr_c < curr_o (Red), curr_body >= 5.0
    bar_rev = BarData(
        o=105.0, c=99.0, h=106.0, l=98.0, # Red candle, body = 6.0
        ema=100.0, vwap=101.0, vwma=100.0,
        rsi=45.0, di_plus=20.0, di_minus=20.0, roc=0.0, chop=45.0,
        prev_o=100.0, prev_c=104.0, # Green candle
        prev_vwap=101.0
    )
    res = proc_signal(
        bar=bar_rev, ready=True, enabled=True, in_session=True, 
        use_strict=True, filter_chop=True, chop_limit=61.8,
        use_old_logic=True, use_new_logic=True, use_vwap_reversal=True,
        rev_min_size=5.0, crossover_window=0, t_type="Buy PE", regime="BEARISH",
        vwap_scope_en=False, vwap_scope_me=False, bars_since_cross=None
    )
    print(f"VWAP REV Case: sell={res.sell} trig={res.trig} | Expected: True, VWAP.REV")
    assert res.sell == True
    assert res.trig == "VWAP.REV"

    print("✅ SIGNAL AUDIT PASS\n")

if __name__ == "__main__":
    try:
        audit_regime()
        audit_signals()
        print("🎉 ALL SEMANTIC PARITY TESTS PASSED")
    except AssertionError as e:
        print(f"❌ PARITY DIVERGENCE DETECTED")
        sys.exit(1)
    except Exception as e:
        print(f"💥 ERROR DURING AUDIT: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
