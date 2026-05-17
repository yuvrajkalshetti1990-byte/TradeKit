import json
import numpy as np
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("Asia/Kolkata")

def generate_trending_day():
    data_len = 375
    np.random.seed(42)
    
    # Generate a strong bullish trend
    base_price = 22000
    trend = np.linspace(0, 500, data_len)
    noise = np.random.randn(data_len) * 5
    prices = base_price + trend + noise
    
    scenario = {
        "name": "Trending Bullish Day",
        "index": "NIFTY",
        "date": "2026-05-11",
        "strikes": {}
    }
    
    # S3 (ATM) at 22000
    strike_price = 22000
    base_time = datetime(2026, 5, 11, 9, 15, tzinfo=MARKET_TZ)
    
    candles = []
    for i in range(data_len):
        ts = base_time + timedelta(minutes=i)
        p = float(prices[i])
        candles.append({
            "date": ts.isoformat(),
            "open": p,
            "high": p + 2,
            "low": p - 2,
            "close": p + 1,
            "ce_open": p/2, "ce_close": (p+1)/2,
            "pe_open": p/2, "pe_close": (p-1)/2
        })
    
    scenario["strikes"]["S3"] = candles
    
    with open("data/golden_scenarios/trending_day.json", "w") as f:
        json.dump(scenario, f, indent=2)
    print("Generated data/golden_scenarios/trending_day.json")

if __name__ == "__main__":
    generate_trending_day()
