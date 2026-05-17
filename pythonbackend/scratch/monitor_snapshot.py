"""
Runtime snapshot monitor — P0 live market validation.

Polls /api/v1/strategy/table-snapshot every 5 minutes.
Logs to: scratch/logs/snapshot_YYYYMMDD.jsonl

Run before market open (09:10 IST) and leave running until 15:35.
No app code imported. Read-only. Does not affect engine.

Usage:
    cd pythonbackend
    python scratch/monitor_snapshot.py
"""

import json
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
API_URL = "http://localhost:8000/api/v1/strategy/table-snapshot?index=NIFTY"
POLL_INTERVAL_SEC = 300  # 5 minutes
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)

# Tracks which strikes have had indicators populated at least once this session.
# Key: strike label. Value: True once any indicator field was seen non-blank.
_indicators_ever_populated: dict[str, bool] = {}

# Key indicator fields that must stay populated once populated.
_INDICATOR_FIELDS = ("rsi", "regime", "tType", "lead", "atr")


def _fetch() -> dict:
    try:
        with urllib.request.urlopen(API_URL, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"_fetch_error": str(e)}


def _count_populated(strikes: list) -> int:
    return sum(
        1 for s in strikes
        if s.get("ltp") not in (None, 0, "--") and s.get("ltp") != ""
    )


def _indicators_populated(strike_row: dict) -> bool:
    return any(
        strike_row.get(f) not in (None, "--", "", 0)
        for f in _INDICATOR_FIELDS
    )


def _extract(snap: dict, fetched_at: str) -> dict:
    data = snap.get("data") or {}
    strikes = data.get("strikes") or []
    last_bar_ts = data.get("lastBarTs")

    row = {
        "fetched_at":       fetched_at,
        "status":           snap.get("status"),
        "snapshotTs":       data.get("snapshotTs") or snap.get("last_snapshot_ts"),
        "lastBarTs":        last_bar_ts,
        "dataFreshSec":     data.get("dataFreshSec"),
        "heartbeatAt":      data.get("heartbeatAt"),
        "barIndex":         data.get("barIndex"),
        "niftySpot":        data.get("niftySpot"),
        "rows_total":       len(strikes),
        "rows_populated":   _count_populated(strikes),
        "fetch_error":      snap.get("_fetch_error"),
    }

    # Row-level checks
    alerts = []
    labels_seen = set()
    for s in strikes:
        lbl = s.get("label", "?")
        if lbl in labels_seen:
            alerts.append(f"DUPLICATE_ROW:{lbl}")
        labels_seen.add(lbl)
        if s.get("ltp") in (None, 0, "--", ""):
            alerts.append(f"BLANK_LTP:{lbl}")

        # Indicator disappearance: was populated, now blank
        now_populated = _indicators_populated(s)
        if _indicators_ever_populated.get(lbl) and not now_populated:
            alerts.append(f"INDICATOR_DISAPPEARED:{lbl}  lastBarTs={last_bar_ts}")
        if now_populated:
            _indicators_ever_populated[lbl] = True

    if row["rows_total"] > 0 and row["rows_populated"] < row["rows_total"]:
        alerts.append(f"PARTIAL_ROWS:{row['rows_populated']}/{row['rows_total']}")
    if row["dataFreshSec"] is not None and row["dataFreshSec"] > 360:
        alerts.append(f"STALE:{row['dataFreshSec']}s")
    if row["status"] not in ("success", "last_session"):
        alerts.append(f"BAD_STATUS:{row['status']}")

    row["alerts"] = alerts
    return row


def _fmt(row: dict) -> str:
    alerts = f"  ALERTS={row['alerts']}" if row["alerts"] else ""
    return (
        f"[{row['fetched_at']}] status={row['status']}"
        f"  snap={row['snapshotTs']}"
        f"  lastBar={row['lastBarTs']}"
        f"  fresh={row['dataFreshSec']}s"
        f"  bar#={row['barIndex']}"
        f"  rows={row['rows_populated']}/{row['rows_total']}"
        f"  nifty={row['niftySpot']}"
        f"{alerts}"
    )


def main():
    today = datetime.now(IST).strftime("%Y%m%d")
    log_path = LOG_DIR / f"snapshot_{today}.jsonl"
    print(f"Logging to {log_path}")
    print(f"Polling every {POLL_INTERVAL_SEC}s. Ctrl-C to stop.\n")

    while True:
        now_ist = datetime.now(IST)
        fetched_at = now_ist.strftime("%H:%M:%S IST")
        snap = _fetch()
        row = _extract(snap, fetched_at)

        print(_fmt(row))

        with open(log_path, "a") as f:
            f.write(json.dumps(row) + "\n")

        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
