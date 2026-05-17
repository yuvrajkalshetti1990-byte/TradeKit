from datetime import datetime, time
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("Asia/Kolkata")

def is_valid_market_session(timestamp: datetime) -> bool:
    """
    Check if a given timestamp falls within the valid market session hours.
    Temporary logic: 09:15 to 15:30 IST.
    Isolated for future replacement by a robust session-calendar engine.
    """
    # Ensure timestamp is in MARKET_TZ
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=MARKET_TZ)
    else:
        timestamp = timestamp.astimezone(MARKET_TZ)
        
    session_start = time(9, 15)
    session_end = time(15, 30)
    
    current_time = timestamp.time()
    
    # Also check for weekends (Saturday=5, Sunday=6)
    if timestamp.weekday() >= 5:
        return False
        
    return session_start <= current_time <= session_end
