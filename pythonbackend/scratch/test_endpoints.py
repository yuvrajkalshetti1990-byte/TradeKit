import asyncio
import httpx
import json

async def test_endpoints():
    async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
        print("Testing BANKNIFTY Price...")
        try:
            res_bn = await client.get("/api/v1/market/banknifty-price")
            print(f"BANKNIFTY Status: {res_bn.status_code}")
            print(f"BANKNIFTY Payload: {json.dumps(res_bn.json(), indent=2)}")
        except Exception as e:
            print(f"BANKNIFTY Error: {e}")

        print("\nTesting VIX Price...")
        try:
            res_vix = await client.get("/api/v1/market/vix-price")
            print(f"VIX Status: {res_vix.status_code}")
            print(f"VIX Payload: {json.dumps(res_vix.json(), indent=2)}")
        except Exception as e:
            print(f"VIX Error: {e}")

if __name__ == "__main__":
    asyncio.run(test_endpoints())
