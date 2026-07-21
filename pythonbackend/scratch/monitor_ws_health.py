"""Read-only WS / tick-feed health timeline sampler (2026-07-21 P0 investigation).

Non-invasive by construction: only issues GET requests against the local,
public /api/v1/market-data/health endpoint (no auth header required — GET
requests outside /api/v1/broker are public, see app/middleware/api_auth.py)
and tails the existing pm2 backend log file. Never imports the app, never
touches the running trading-backend process, never restarts anything, never
writes any request/config that could mutate state.

Purpose: correlate every watchdog WS reconnect with the health samples
immediately before/after it, to localize the first pipeline boundary where
tick data stops progressing during a stale episode:

    Fyers WS connection -> frame received -> frame parsed -> tick enqueued ->
    tick dequeued/processed -> strike tick cache updated -> freshness gate

Known observability gaps (report, do not work around):
  - _tick_queue depth (asyncio.Queue.qsize()) is computed live in
    strategy_runner.py but not exposed in the health payload. Only visible
    as a point-in-time value embedded in a TICK_QUEUE_DROP log line, which
    this script captures verbatim when one occurs.
  - _dropped_tick_count is an in-memory cumulative counter but is not
    exposed in the health payload either.
  - There is no "ticks processed/dequeued" counter anywhere in the pipeline
    (distinct from ws.framesReceived at the WS layer) — a genuine absence,
    not just a missing exposure. Cannot be worked around by this script.

Usage:
    python3 monitor_ws_health.py [--interval 30] [--index NIFTY] [--until 15:35]

Writes one JSON line per sample to scratch/logs/ws_health_monitor_<date>.jsonl,
including any correlated raw WS_*/TICK_* log lines captured since the last
sample. Ctrl-C or --until stops it; safe to re-run (appends).
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HEALTH_URL_TMPL = "http://127.0.0.1:8000/api/v1/market-data/health?index={index}"
PM2_LOG_PATH = Path("/root/.pm2/logs/trading-backend-out.log")
LOG_MARKER_PREFIXES = ("WS_", "TICK_")


def fetch_health(index: str) -> dict:
    url = HEALTH_URL_TMPL.format(index=index)
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 — local, http, GET only
        return json.loads(resp.read().decode())


def tail_new_lines(path: Path, last_pos: int) -> tuple[list[str], int]:
    if not path.exists():
        return [], last_pos
    size = path.stat().st_size
    if size < last_pos:
        last_pos = 0  # log rotated — resume from current end, don't replay stale content
    lines: list[str] = []
    with path.open("r", errors="replace") as f:
        f.seek(last_pos)
        for line in f:
            if any(m in line for m in LOG_MARKER_PREFIXES):
                lines.append(line.rstrip("\n"))
        last_pos = f.tell()
    return lines, last_pos


def summarize(payload: dict) -> dict:
    d = payload.get("data", payload)
    ws = d.get("ws", {}) or {}
    tf = d.get("tickFeed", {}) or {}
    ticks = d.get("ticks", {}) or {}
    subs = d.get("subscriptions", {}) or {}
    return {
        "wsConnected": ws.get("connected"),
        "wsReconnectCount": ws.get("reconnectCount"),
        "wsLastConnectAt": ws.get("lastConnectAt"),
        "wsLastReconnectAt": ws.get("lastReconnectAt"),
        "wsLastReconnectReason": ws.get("lastReconnectReason"),
        "wsLastDisconnectAt": ws.get("lastDisconnectAt"),
        "wsLastError": ws.get("lastError"),
        "framesReceived": ws.get("framesReceived"),
        "framesFiltered": ws.get("framesFiltered"),
        "enqueueErrorCount": ws.get("enqueueErrorCount"),
        "subscribedCount": ws.get("subscribedCount"),
        "tickFeedAllSymbolsStale": tf.get("allSymbolsStale"),
        "tickFeedWorstAgeSec": tf.get("worstTickAgeSec"),
        "ticksIsStale": ticks.get("isStale"),
        "ticksWorstAgeSec": ticks.get("worstTickAgeSec"),
        "ticksStaleSymbols": ticks.get("staleSymbols"),
        "tickAgeSecBySymbol": ticks.get("tickAgeSecBySymbol"),
        "subscribedSymbolCount": len(subs.get("subscribedSymbols") or []),
        "missingSymbols": subs.get("missingSymbols"),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--index", default="NIFTY")
    ap.add_argument("--until", default=None, help="stop at local HH:MM, e.g. 15:35")
    args = ap.parse_args()

    out_dir = Path(__file__).resolve().parent / "logs"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"ws_health_monitor_{datetime.now():%Y%m%d}.jsonl"

    prev_frames = None
    log_pos = PM2_LOG_PATH.stat().st_size if PM2_LOG_PATH.exists() else 0
    print(f"WS health monitor started — sampling every {args.interval}s — "
          f"writing to {out_path}", flush=True)

    while True:
        now = datetime.now().astimezone()
        if args.until:
            hh, mm = (int(x) for x in args.until.split(":"))
            stop_at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now >= stop_at:
                print("Reached --until time, stopping.", flush=True)
                break

        try:
            payload = fetch_health(args.index)
            sample = summarize(payload)
            frames = sample.get("framesReceived")
            sample["framesReceivedDelta"] = (
                None if prev_frames is None or frames is None else frames - prev_frames)
            prev_frames = frames if frames is not None else prev_frames
            sample["ok"] = True
        except Exception as exc:  # noqa: BLE001 — the monitor must never crash mid-session
            sample = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        log_lines, log_pos = tail_new_lines(PM2_LOG_PATH, log_pos)
        record = {"sampledAt": now.isoformat(), **sample, "correlatedLogLines": log_lines}

        with out_path.open("a") as f:
            f.write(json.dumps(record) + "\n")

        if log_lines:
            print(f"[{now:%H:%M:%S}] {len(log_lines)} correlated WS_/TICK_ log line(s)",
                  flush=True)

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
