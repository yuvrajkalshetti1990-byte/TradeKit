import asyncio
import sys
import os
import json

# Add project root to path
sys.path.append(os.getcwd())

from app.models.market_model import fetch_market_index_data
from app.routes.api_routes import _to_float

async def trace():
    print("--- TRACING BANKNIFTY FALLBACK ---")
    bn_data = await fetch_market_index_data("NIFTY BANK")
    if bn_data:
        print(f"NSE Scraper Raw Result (Sample): {list(bn_data.keys())[:5]}")
        print(f"lastPrice: {bn_data.get('lastPrice')}")
        print(f"pChange: {bn_data.get('pChange')}")
        
        # Simulating api_routes.py mapping
        payload = {
            "symbol": "BANKNIFTY",
            "price": bn_data.get("lastPrice"),
            "change": round(_to_float(bn_data.get("change")) or 0, 2),
            "changePercent": round(_to_float(bn_data.get("pChange")) or 0, 1),
            "source": "nse"
        }
        print(f"Final Payload: {json.dumps(payload, indent=2)}")
    else:
        print("NSE Scraper returned NONE for BANKNIFTY")

    print("\n--- TRACING VIX FALLBACK ---")
    vix_data = await fetch_market_index_data("INDIA VIX")
    if vix_data:
        print(f"NSE Scraper Raw Result (Sample): {list(vix_data.keys())[:5]}")
        print(f"lastPrice: {vix_data.get('lastPrice')}")
        print(f"pChange: {vix_data.get('pChange')}")
        
        # Simulating api_routes.py mapping
        payload = {
            "symbol": "VIX",
            "price": vix_data.get("lastPrice"),
            "change": round(_to_float(vix_data.get("change")) or 0, 2),
            "changePercent": round(_to_float(vix_data.get("pChange")) or 0, 1),
            "source": "nse"
        }
        print(f"Final Payload: {json.dumps(payload, indent=2)}")
    else:
        print("NSE Scraper returned NONE for VIX")

if __name__ == "__main__":
    asyncio.run(trace())
