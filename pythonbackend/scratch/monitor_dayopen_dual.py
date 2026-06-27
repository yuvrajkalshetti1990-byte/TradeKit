"""
Dual-environment day_open determinism recorder — Session 20 LIVE proof.

Captures per-strike day_open authority state once per SECOND from BOTH:
  - LOCAL   : http://127.0.0.1:8000/api/v1/strategy/status
  - STAGING : ssh root@72.60.202.180 'curl -s localhost:8000/...'  (bypasses nginx
              Basic-auth by hitting the backend on the server's loopback)

Goal: prove that after the Session 20 fix, LOCAL and STAGING resolve IDENTICAL
authoritative day_open per strike/day across the 09:15 open window.

READ-ONLY. No app code imported. No mutation. Does not affect either engine.
SSH is used read-only (a single `curl` per tick); no restart/deploy/config change.

Per tick, for each env, for each strike S1..S5, records:
    { ts, env, strike, day_open, day_open_source, day_open_confirmed,
      open_reliable, day_open_mismatch, close, bar_index, current_time }

Outputs (scratch/logs/):
  - dayopen_dual_YYYYMMDD.jsonl   raw per-(tick,env,strike) rows
  - dayopen_diff_YYYYMMDD.jsonl   rows where LOCAL vs STAGING day_open differ
Console prints a one-line status each tick and flags any divergence immediately.

Usage (start a few seconds before 09:14:50 IST):
    cd pythonbackend
    python scratch/monitor_dayopen_dual.py
    # custom window / index / no-staging:
    python scratch/monitor_dayopen_dual.py --start 09:14:50 --end 09:18:40 --index NIFTY
    python scratch/monitor_dayopen_dual.py --local-only      # skip SSH/staging
    python scratch/monitor_dayopen_dual.py --once            # single capture, then exit
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)

LOCAL_BASE = "http://127.0.0.1:8000"
STAGING_HOST = "root@72.60.202.180"
STAGING_BASE = "http://127.0.0.1:8000"  # backend loopback ON the server (nginx bypass)

STRIKE_ORDER = ("S1", "S2", "S3", "S4", "S5")

# Fields pulled per strike from /strategy/status -> data.strikes[label].
# day_open_confirmed is the authority flag; openReliable is derived from it in the
# snapshot API, so we surface it as a mirror of confirmed for clarity.
_PATH = "/api/v1/strategy/status"


def _prune_old_logs(keep_days: int = 2) -> list[str]:
    """Retention: keep at most `keep_days` distinct dated files per log prefix.
    Date-stamped names (dayopen_dual_YYYYMMDD.jsonl / dayopen_diff_YYYYMMDD.jsonl)
    sort chronologically, so we delete all but the newest `keep_days`. Returns the
    list of removed file names (for the startup log)."""
    removed: list[str] = []
    for prefix in ("dayopen_dual_", "dayopen_diff_"):
        files = sorted(LOG_DIR.glob(f"{prefix}*.jsonl"))
        for old in files[:-keep_days] if len(files) > keep_days else []:
            try:
                old.unlink()
                removed.append(old.name)
            except OSError:
                pass
    return removed


def _fetch_local(index: str) -> dict:
    url = f"{LOCAL_BASE}{_PATH}?index={index}"
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001 — recorder must never crash on a transient
        return {"_fetch_error": f"LOCAL:{e}"}


def _fetch_staging(index: str) -> dict:
    # Single read-only curl on the server loopback; -s silent, bounded timeout.
    remote = f"curl -s -m 4 '{STAGING_BASE}{_PATH}?index={index}'"
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", STAGING_HOST, remote],
            capture_output=True, text=True, timeout=12,
        )
        if out.returncode != 0:
            return {"_fetch_error": f"STAGING_SSH_RC{out.returncode}:{out.stderr.strip()[:120]}"}
        if not out.stdout.strip():
            return {"_fetch_error": "STAGING_EMPTY_RESPONSE"}
        return json.loads(out.stdout)
    except Exception as e:  # noqa: BLE001
        return {"_fetch_error": f"STAGING:{e}"}


def _rows_from_status(snap: dict, env: str, ts: str) -> dict[str, dict]:
    """Return {strike_label: row} for the given env. Empty/err -> {} (fetch_error noted)."""
    if snap.get("_fetch_error"):
        return {}
    data = snap.get("data") or {}
    strikes = data.get("strikes") or {}
    bar_index = data.get("barIndex")
    current_time = data.get("currentTime")
    out: dict[str, dict] = {}
    for lbl in STRIKE_ORDER:
        s = strikes.get(lbl)
        if not isinstance(s, dict):
            continue
        confirmed = s.get("dayOpenConfirmed")
        out[lbl] = {
            "ts": ts,
            "env": env,
            "strike": lbl,
            "strike_price": s.get("strikePrice"),
            "day_open": s.get("dayOpen"),
            "day_open_source": s.get("dayOpenSource"),
            "day_open_confirmed": confirmed,
            "open_reliable": confirmed,  # snapshot API derives openReliable = confirmed
            "day_open_mismatch": s.get("dayOpenMismatch"),
            "close": s.get("close"),
            "bar_index": bar_index,
            "current_time": current_time,
        }
    return out


def _num(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return None


def _diff_rows(local: dict[str, dict], staging: dict[str, dict], ts: str) -> list[dict]:
    """Per-strike LOCAL vs STAGING day_open divergences (numeric, > 0.01)."""
    diffs = []
    for lbl in STRIKE_ORDER:
        lr, sr = local.get(lbl), staging.get(lbl)
        if not lr or not sr:
            continue
        lv, sv = _num(lr["day_open"]), _num(sr["day_open"])
        if lv is None or sv is None:
            continue
        if abs(lv - sv) > 0.01:
            diffs.append({
                "ts": ts, "strike": lbl,
                "local_value": lv, "staging_value": sv, "abs_diff": round(abs(lv - sv), 2),
                "local_source": lr["day_open_source"], "staging_source": sr["day_open_source"],
                "local_confirmed": lr["day_open_confirmed"], "staging_confirmed": sr["day_open_confirmed"],
            })
    return diffs


def _fmt_env(label: str, rows: dict[str, dict], snap: dict) -> str:
    if snap.get("_fetch_error"):
        return f"{label}=ERR({snap['_fetch_error']})"
    if not rows:
        return f"{label}=no-strikes"
    parts = []
    for lbl in STRIKE_ORDER:
        r = rows.get(lbl)
        if not r:
            continue
        v = _num(r["day_open"])
        c = "T" if r["day_open_confirmed"] else "f"
        src = (r["day_open_source"] or "—").replace("_0915", "").replace("BROKER_OPTION_OPEN", "BRK") \
            .replace("LIVE_TICK", "TICK").replace("FINALIZED_CANDLE", "FIN").replace("REST_CANDLE", "REST")
        parts.append(f"{lbl}={v}/{src}/{c}")
    bi = rows.get("S3", {}).get("bar_index")
    return f"{label}[bar{bi}] " + " ".join(parts)


def _in_window(now: datetime, start: str, end: str) -> int:
    """-1 before window, 0 in window, 1 after window."""
    hm = now.strftime("%H:%M:%S")
    if hm < start:
        return -1
    if hm > end:
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(description="Dual-env day_open determinism recorder (read-only).")
    ap.add_argument("--index", default="NIFTY")
    ap.add_argument("--start", default="09:14:50", help="IST HH:MM:SS — begin capturing")
    ap.add_argument("--end", default="09:18:40", help="IST HH:MM:SS — stop capturing")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between ticks")
    ap.add_argument("--local-only", action="store_true", help="skip staging/SSH")
    ap.add_argument("--once", action="store_true", help="single capture then exit (ignores window)")
    args = ap.parse_args()

    # Retention: never keep more than 2 days of recordings.
    _removed = _prune_old_logs(keep_days=2)
    if _removed:
        print(f"Retention: removed {len(_removed)} old log file(s): {', '.join(_removed)}")

    today = datetime.now(IST).strftime("%Y%m%d")
    raw_path = LOG_DIR / f"dayopen_dual_{today}.jsonl"
    diff_path = LOG_DIR / f"dayopen_diff_{today}.jsonl"
    print(f"Raw  -> {raw_path}")
    print(f"Diff -> {diff_path}")
    print(f"Window {args.start}–{args.end} IST  index={args.index}  "
          f"staging={'OFF' if args.local_only else 'ON'}  interval={args.interval}s")
    print("Start a few seconds before the window opens. Ctrl-C to stop.\n")

    raw_f = open(raw_path, "a")
    diff_f = open(diff_path, "a")
    any_diff_seen = False
    waited_msg = False

    try:
        while True:
            now = datetime.now(IST)
            phase = 0 if args.once else _in_window(now, args.start, args.end)
            if phase == -1:
                if not waited_msg:
                    print(f"[{now:%H:%M:%S}] waiting for window start {args.start}…")
                    waited_msg = True
                time.sleep(min(args.interval, 1.0))
                continue
            if phase == 1:
                print(f"\n[{now:%H:%M:%S}] window ended. "
                      f"{'NO DIVERGENCE observed (PASS signal).' if not any_diff_seen else 'DIVERGENCE observed (see diff log).'}")
                break

            ts = now.strftime("%H:%M:%S.%f")[:-3] + " IST"
            local_snap = _fetch_local(args.index)
            local_rows = _rows_from_status(local_snap, "LOCAL", ts)

            if args.local_only:
                staging_snap, staging_rows = {"_skipped": True}, {}
            else:
                staging_snap = _fetch_staging(args.index)
                staging_rows = _rows_from_status(staging_snap, "STAGING", ts)

            # Persist raw rows (one JSON object per env per strike).
            for rows in (local_rows, staging_rows):
                for lbl in STRIKE_ORDER:
                    if lbl in rows:
                        raw_f.write(json.dumps(rows[lbl]) + "\n")
            raw_f.flush()

            # Divergence detection.
            diffs = [] if args.local_only else _diff_rows(local_rows, staging_rows, ts)
            if diffs:
                any_diff_seen = True
                for d in diffs:
                    diff_f.write(json.dumps(d) + "\n")
                diff_f.flush()

            line = f"[{ts}] {_fmt_env('L', local_rows, local_snap)}"
            if not args.local_only:
                line += f" || {_fmt_env('S', staging_rows, staging_snap)}"
            if diffs:
                line += "  ⚠ DIFF:" + ",".join(f"{d['strike']}(L{d['local_value']}≠S{d['staging_value']})" for d in diffs)
            print(line)

            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped (Ctrl-C).")
    finally:
        raw_f.close()
        diff_f.close()
        print(f"\nDONE. Raw: {raw_path}\n      Diff: {diff_path}  "
              f"({'divergences logged' if any_diff_seen else 'no divergences'})")


if __name__ == "__main__":
    main()
