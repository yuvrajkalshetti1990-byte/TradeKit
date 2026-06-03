#!/usr/bin/env python3
"""
SM3A — Monthly / on-demand FYERS Symbol Master refresh wrapper.

Safe operational wrapper around scripts/refresh_fyers_symbol_master.run_refresh().
Intended for MONTHLY use (after monthly expiry) or manual on-demand refresh when
the symbol-master health endpoint reports insufficient coverage.

It NEVER:
  - runs on a daily schedule (no polling here)
  - installs cron / systemd (a template is provided under deploy/cron, not installed)
  - restarts the backend (prints the restart requirement only)
  - touches StrategyRunner / engine / config / WS / DB / broker / trading logic

Replacement is gated by a runtime-safety preflight: refuses while the engine is
running, while active manual/QTP trades exist, during the risky trading window
(09:00–15:45 IST), or when backend safety cannot be determined — unless
--force-window is given (which overrides only the soft window/unknown blocks,
never a running engine or active trades).

Usage:
    cd pythonbackend
    python3 scripts/monthly_refresh_symbol_master.py --dry-run
    python3 scripts/monthly_refresh_symbol_master.py --replace-active
    python3 scripts/monthly_refresh_symbol_master.py --replace-active --force-window
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

_PYBACKEND = Path(__file__).resolve().parents[1]
if str(_PYBACKEND) not in sys.path:
    sys.path.insert(0, str(_PYBACKEND))

from scripts.refresh_fyers_symbol_master import run_refresh  # noqa: E402

_IST = ZoneInfo("Asia/Kolkata")
_BACKEND_BASE = "http://127.0.0.1:8000"
_INDICES = ("NIFTY", "BANKNIFTY", "SENSEX")

# Risky trading window — refuse replacement unless --force-window.
_WINDOW_START = time(9, 0, 0)
_WINDOW_END = time(15, 45, 0)

_LOG_DIR = _PYBACKEND / "logs"
_LOG_FILE = _LOG_DIR / "symbol_master_monthly_refresh.log"

_RESTART_NOTE = (
    "Backend restart required because symbol_master.py caches the loaded Symbol Master.\n"
    "Restart only when no active trading session is running."
)


def _get_json(path: str, timeout: int = 4) -> dict | None:
    try:
        req = urllib.request.Request(f"{_BACKEND_BASE}{path}", headers={"User-Agent": "sm-monthly/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (localhost)
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 — unreachable backend handled by caller
        return None


def runtime_safety_preflight(force_window: bool) -> dict:
    """Probe local backend for engine/active-trade state + trading window.

    Returns a dict with: reachable, hardBlocks[], softBlocks[], ok (bool), detail{}.
    Hard blocks (never overridable): ENGINE_RUNNING, ACTIVE_MANUAL_TRADE.
    Soft blocks (overridable by --force-window): TRADING_WINDOW_ACTIVE, RUNTIME_SAFETY_UNKNOWN.
    """
    now_ist = datetime.now(_IST)
    hard: list[str] = []
    soft: list[str] = []
    detail: dict = {"nowIst": now_ist.isoformat(), "perIndex": {}}

    # Trading-window check (independent of backend reachability).
    in_window = (now_ist.weekday() < 5) and (_WINDOW_START <= now_ist.time() <= _WINDOW_END)
    if in_window:
        soft.append("TRADING_WINDOW_ACTIVE")

    reachable = False
    for idx in _INDICES:
        st = _get_json(f"/api/v1/strategy/status?index={idx}")
        mt = _get_json(f"/api/v1/manual-trades?index={idx}")
        per: dict = {}
        if st is not None:
            reachable = True
            data = st.get("data", {}) or {}
            engine_running = bool(data.get("engineRunning"))
            per["engineRunning"] = engine_running
            if engine_running and "ENGINE_RUNNING" not in hard:
                hard.append("ENGINE_RUNNING")
        if mt is not None:
            reachable = True
            active = (mt.get("data", {}) or {}).get("trades", []) or []
            per["activeManualTrades"] = len(active)
            if active and "ACTIVE_MANUAL_TRADE" not in hard:
                hard.append("ACTIVE_MANUAL_TRADE")
        detail["perIndex"][idx] = per

    if not reachable:
        # Backend down → cannot confirm engine/trade safety.
        soft.append("RUNTIME_SAFETY_UNKNOWN")
    detail["reachable"] = reachable

    # ACTIVE_STRATEGY_TRADE is covered by ENGINE_RUNNING (no live strategy trade
    # can exist when the engine is stopped); /status exposes no per-trade count.
    detail["note"] = ("ACTIVE_STRATEGY_TRADE not separately exposed by /status; "
                      "covered by the ENGINE_RUNNING hard block.")

    blocking_soft = [b for b in soft if not force_window]
    ok = (not hard) and (not blocking_soft)
    return {
        "reachable": reachable,
        "hardBlocks": hard,
        "softBlocks": soft,
        "forceWindow": force_window,
        "ok": ok,
        "blockedReasons": hard + blocking_soft,
        "detail": detail,
    }


def _append_log(record: dict) -> None:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(_LOG_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="SM3A monthly/on-demand FYERS symbol master refresh wrapper")
    ap.add_argument("--dry-run", action="store_true", default=True,
                    help="Generate + validate only (default). Never replaces the active file.")
    ap.add_argument("--replace-active", action="store_true",
                    help="Replace active CompactScrip.csv after validation + runtime-safety PASS.")
    ap.add_argument("--force-window", action="store_true",
                    help="Override the soft TRADING_WINDOW_ACTIVE / RUNTIME_SAFETY_UNKNOWN blocks only.")
    ap.add_argument("--output-dir", default="data/sm-generated")
    ap.add_argument("--timeout", type=int, default=60)
    args = ap.parse_args()

    started = datetime.now(_IST)
    want_replace = args.replace_active

    # ── 1. Runtime safety preflight (only enforced for replacement) ───────────
    safety = runtime_safety_preflight(args.force_window) if want_replace else {
        "ok": True, "hardBlocks": [], "softBlocks": [], "blockedReasons": [],
        "reachable": None, "detail": {"note": "dry-run: safety preflight skipped"},
    }
    effective_replace = want_replace and safety["ok"]

    # ── 2. Run FYERS download/transform/validation (+ replace if effective) ───
    report = run_refresh(output_dir=args.output_dir, replace_active=effective_replace, timeout=args.timeout)

    finished = datetime.now(_IST)
    validation_status = report.get("validation", {}).get("status", "UNKNOWN")
    replaced = bool(report.get("activeFileReplaced"))

    blocked_reasons: list[str] = []
    if want_replace and not safety["ok"]:
        blocked_reasons = safety["blockedReasons"]
    if want_replace and validation_status != "PASS" and "VALIDATION_FAILED" not in blocked_reasons:
        blocked_reasons.append("VALIDATION_FAILED")
    if report.get("replacementBlocked"):
        blocked_reasons.append(report["replacementBlocked"])

    replace_result = report.get("replaceResult") or {}
    record = {
        "runStartedAt": started.isoformat(),
        "runFinishedAt": finished.isoformat(),
        "mode": "REPLACE_ACTIVE" if want_replace else "DRY_RUN",
        "source": "FYERS",
        "validationStatus": validation_status,
        "generatedFile": report.get("generatedFile"),
        "activeFilePath": str(_PYBACKEND / "data" / "sm-extract" / "CompactScrip.csv"),
        "replacementPerformed": replaced,
        "backendRestartRequired": replaced,
        "runtimeSafety": {
            "ok": safety["ok"], "reachable": safety.get("reachable"),
            "hardBlocks": safety.get("hardBlocks", []), "softBlocks": safety.get("softBlocks", []),
            "forceWindow": args.force_window, "detail": safety.get("detail"),
        },
        "blockedReasons": sorted(set(blocked_reasons)),
        "oldChecksum": replace_result.get("oldChecksum"),
        "newChecksum": replace_result.get("newChecksum"),
        "backupPath": replace_result.get("backupPath"),
        "warnings": report.get("validation", {}).get("warnings", []),
        "errors": report.get("validation", {}).get("errors", []),
    }
    _append_log(record)

    print(json.dumps(record, indent=2))
    if replaced:
        print("\n" + _RESTART_NOTE)
    elif want_replace:
        print(f"\nReplacement NOT performed. Reasons: {record['blockedReasons']}")

    # Exit code: 0 if dry-run validated PASS, or replacement performed.
    if want_replace and not replaced:
        return 1
    return 0 if validation_status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
