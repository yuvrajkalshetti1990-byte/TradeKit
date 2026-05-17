from datetime import datetime
from zoneinfo import ZoneInfo
import sys

sys.path.append("pythonbackend")
from app.models.market_model import is_market_open

def test_market_hours():
    IST = ZoneInfo("Asia/Kolkata")
    now = datetime.now(IST)
    print(f"Current IST Time: {now}")
    print(f"Is Market Open Now? {is_market_open()}")
    
    # Manual verification of logic
    weekday = now.weekday()
    hour = now.hour
    minute = now.minute
    
    is_weekend = weekday > 4
    is_working_hours = False
    
    if not is_weekend:
        current_minutes = hour * 60 + minute
        start_minutes = 9 * 60 + 15
        end_minutes = 15 * 60 + 30
        is_working_hours = start_minutes <= current_minutes <= end_minutes
        
    expected = not is_weekend and is_working_hours
    print(f"Expected: {expected}")
    
    if is_market_open() == expected:
        print("✅ Market Open logic matches expected behavior for current time.")
    else:
        print("❌ Market Open logic MISMATCH!")

if __name__ == "__main__":
    test_market_hours()
