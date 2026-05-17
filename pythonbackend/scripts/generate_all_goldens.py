import json
import numpy as np
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import os

MARKET_TZ = ZoneInfo("Asia/Kolkata")

def generate_scenario(name, filename, price_generator, date="2026-05-11"):
    data_len = 375
    prices = price_generator(data_len)
    
    scenario = {
        "name": name,
        "index": "NIFTY",
        "date": date,
        "strikes": {}
    }
    
    base_time = datetime.fromisoformat(date).replace(hour=9, minute=15, tzinfo=MARKET_TZ)
    
    candles = []
    for i in range(data_len):
        ts = base_time + timedelta(minutes=i)
        p = float(prices[i])
        candles.append({
            "date": ts.isoformat(),
            "open": p, "high": p + 2, "low": p - 2, "close": p + 1,
            "ce_open": p/2, "ce_close": (p+1)/2,
            "pe_open": p/2, "pe_close": (p-1)/2
        })
    
    scenario["strikes"]["S3"] = candles
    
    os.makedirs("data/golden_scenarios", exist_ok=True)
    path = f"data/golden_scenarios/{filename}.json"
    with open(path, "w") as f:
        json.dump(scenario, f, indent=2)
    print(f"Generated {path}")

# Generators
def gen_sideways(n):
    np.random.seed(43)
    return 22000 + np.random.randn(n) * 10

def gen_gap_up(n):
    # Base 22000, but first candle opens at 22200
    np.random.seed(44)
    return 22200 + np.linspace(0, 100, n) + np.random.randn(n) * 5

def gen_high_vol(n):
    np.random.seed(45)
    return 22000 + np.cumsum(np.random.randn(n) * 30)

if __name__ == "__main__":
    generate_scenario("Sideways Day", "sideways_day", gen_sideways)
    generate_scenario("Gap Up Day", "gap_up_day", gen_gap_up)
    generate_scenario("High Volatility Day", "high_vol_day", gen_high_vol)
