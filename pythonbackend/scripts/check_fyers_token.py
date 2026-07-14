#!/usr/bin/env python3
"""
Pre-market Fyers token check (2026-07-13 P0 follow-up).

Fyers access tokens expire at 06:00 IST daily. Both the 2026-07-10 and
2026-07-13 market-open failures were an expired token at 09:15: WS token-
exchange failed silently inside the SDK, REST failed too, no ticks, forced
entry starved. This script answers ONE question before the open:

    "Will the engine have a live token at 09:15 today?"

Usage (any morning, ideally ~08:30-09:00 IST):
    python3 pythonbackend/scripts/check_fyers_token.py

Exit codes: 0 = token valid through 15:30 IST today
            1 = token missing / expired / expires before market close
On macOS an expired token also fires a desktop notification (best-effort).

Pure stdlib — safe to run without the venv; reads only fyers-token.json.
"""

import base64
import json
import subprocess
import sys
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
TOKEN_FILE = Path(__file__).resolve().parents[1] / "data" / "fyers-token.json"


def token_expiry() -> "datetime | None":
    try:
        tok = json.loads(TOKEN_FILE.read_text()).get("access_token", "")
        if ":" in tok and tok.count(".") < 2:
            tok = tok.split(":", 1)[1]
        parts = tok.split(".")
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        exp = json.loads(base64.urlsafe_b64decode(pad)).get("exp")
        return datetime.fromtimestamp(int(exp), tz=IST) if exp else None
    except Exception:
        return None


def notify_mac(text: str) -> None:
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{text}" with title "TradeKit — Fyers token" sound name "Basso"'],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass


def main() -> int:
    now = datetime.now(IST)
    exp = token_expiry()
    close_today = datetime.combine(now.date(), dtime(15, 30), tzinfo=IST)

    if exp is None:
        msg = f"NO VALID TOKEN FILE at {TOKEN_FILE} — LOGIN REQUIRED before 09:10 IST"
        print(f"❌ {msg}")
        notify_mac(msg)
        return 1
    if exp <= now:
        msg = f"TOKEN EXPIRED at {exp:%Y-%m-%d %H:%M IST} — LOGIN REQUIRED before 09:10 IST"
        print(f"❌ {msg}")
        try:
            has_refresh = bool(json.loads(TOKEN_FILE.read_text()).get("refresh_token"))
        except Exception:
            has_refresh = False
        if has_refresh:
            print("ℹ️  refresh_token stored — the backend auto-refreshes at startup when "
                  "FYERS_PIN is set in .env; verify tokenStatus in /market-data/health")
        notify_mac(msg)
        return 1
    if exp < close_today:
        msg = f"Token expires {exp:%H:%M IST} TODAY, before market close — re-login needed"
        print(f"⚠️  {msg}")
        notify_mac(msg)
        return 1
    print(f"✅ Token valid through {exp:%Y-%m-%d %H:%M IST} — covers today's session")
    return 0


if __name__ == "__main__":
    sys.exit(main())
