#!/usr/bin/env python3
"""
SM2A/SM2B — FYERS Symbol Master refresh/transform + active replacement.

Downloads the FYERS public NSE_FO + BSE_FO symbol master CSVs, transforms the
index-option rows into the CompactScrip schema, writes a *generated* file + JSON
report, and validates coverage + auto-strike compatibility for NIFTY / BANKNIFTY
/ SENSEX.

Modes:
  --dry-run         (default)  generate + validate only; never touches active file.
  --replace-active  (SM2B)     after a PASS replacement gate: timestamped backup
                               of the active file → atomic os.replace() → sidecar
                               meta. Never replaces on validation failure.

This script never: reloads the backend cache, restarts the backend, sets up cron,
or touches the engine/config/DB/WS/broker. Backend restart after replacement is
explicit and manual (reported, not performed).

Usage:
    cd pythonbackend
    python3 scripts/refresh_fyers_symbol_master.py --output-dir data/sm-generated --dry-run
    python3 scripts/refresh_fyers_symbol_master.py --output-dir data/sm-generated --replace-active
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

# Make `app` importable when run as a standalone script from pythonbackend/.
_PYBACKEND = Path(__file__).resolve().parents[1]
if str(_PYBACKEND) not in sys.path:
    sys.path.insert(0, str(_PYBACKEND))

from app.models import fyers_symbol_master_transform as fx  # noqa: E402

# Active runtime Symbol Master (the file SM2B replaces).
_ACTIVE = _PYBACKEND / "data" / "sm-extract" / "CompactScrip.csv"
_ACTIVE_META = _ACTIVE.parent / "CompactScrip.meta.json"
_BACKUP_DIR = _PYBACKEND / "data" / "sm-backups"

_MIN_ROW_THRESHOLD = 5000  # below this the generated file is suspect

# Indices that structurally have NO weekly expiries (FYERS confirmed in SM2A).
# For these, missing weeklies is expected — NOT a coverage failure.
_MONTHLY_ONLY_INDICES = {"BANKNIFTY"}

# Auto-strike compatibility probes (from the task spec).
_AUTO_STRIKE_PROBES = [
    ("NIFTY", 23340.0, 23350, [23200, 23300, 23350, 23400, 23500]),
    ("NIFTY", 24340.0, 24350, [24200, 24300, 24350, 24400, 24500]),
]


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _comparison_block(generated_rows: list[dict[str, str]]) -> dict:
    """Read-only coverage diff: generated FYERS vs the current active file."""
    out: dict = {"activeFilePresent": _ACTIVE.is_file()}
    if not _ACTIVE.is_file():
        out["note"] = "active file not found; comparison skipped"
        return out
    cur_rows = fx.parse_compact_rows(str(_ACTIVE))
    out["rowCount"] = {"generatedFyers": len(generated_rows), "active": len(cur_rows)}
    per_index = {}
    for idx in fx.TARGET_INDICES:
        g = fx.coverage_for_index(generated_rows, idx)
        h = fx.coverage_for_index(cur_rows, idx)
        per_index[idx] = {
            "fyers": {"currentWeekly": g["currentWeekly"], "nextWeekly": g["nextWeekly"],
                      "monthly": g["monthly"], "futureWeeklyCount": len(g["futureWeeklies"])},
            "active": {"currentWeekly": h["currentWeekly"], "nextWeekly": h["nextWeekly"],
                       "monthly": h["monthly"], "futureWeeklyCount": len(h["futureWeeklies"])},
        }
    out["perIndex"] = per_index
    return out


def build_and_validate(urls_timeout: int) -> tuple[list[dict[str, str]], dict]:
    """Download + transform + validate. Returns (all_rows, report). Writes nothing here."""
    errors: list[str] = []
    warnings: list[str] = []
    all_rows: list[dict[str, str]] = []
    source_stats = []
    urls_used = []

    for key in ("NSE_FO", "BSE_FO"):
        urls_used.append(fx.FYERS_URLS[key])
        text = fx.download_fyers_csv(key, timeout=urls_timeout)  # raises TransformError
        rows, stats = fx.transform_source(text, key)
        all_rows.extend(rows)
        source_stats.append(stats)

    if not all_rows:
        errors.append("FYERS_TRANSFORM_FAILED")
    if len(all_rows) < _MIN_ROW_THRESHOLD:
        errors.append("GENERATED_FILE_INVALID")
        warnings.append(f"LOW_ROW_COUNT: {len(all_rows)} < {_MIN_ROW_THRESHOLD}")

    indexes: dict = {}
    for idx in fx.TARGET_INDICES:
        cov = fx.coverage_for_index(all_rows, idx)
        indexes[idx] = cov
        for w in cov["warnings"]:
            warnings.append(f"{idx}:{w}")
        if not cov["rowCount"]:
            errors.append(f"INDEX_COVERAGE_MISSING:{idx}")

    auto_checks = []
    for idx, ref, exp_atm, exp_strikes in _AUTO_STRIKE_PROBES:
        chk = fx.auto_strike_check(all_rows, idx, ref)
        chk["expectedAtm"] = exp_atm
        chk["expectedStrikes"] = exp_strikes
        chk["atmMatch"] = (chk.get("atm") == exp_atm)
        chk["strikesMatch"] = ([s["strike"] for s in chk.get("strikes", [])] == exp_strikes)
        auto_checks.append(chk)
        if chk["status"] == "AUTO_STRIKE_SYMBOLS_MISSING":
            warnings.append(f"{idx}:AUTO_STRIKE_SYMBOLS_MISSING@{int(ref)}")
        if not chk["atmMatch"] or not chk["strikesMatch"]:
            errors.append("AUTO_STRIKE_MATH_MISMATCH")

    status = "PASS" if not errors else "FAIL"
    report = {
        "source": "FYERS",
        "downloadedAt": datetime.now(timezone.utc).isoformat(),
        "urls": urls_used,
        "sourceStats": source_stats,
        "rowCount": len(all_rows),
        "indexes": indexes,
        "autoStrikeChecks": auto_checks,
        "comparisonWithActive": _comparison_block(all_rows),
        "validation": {"status": status, "warnings": sorted(set(warnings)), "errors": sorted(set(errors))},
    }
    return all_rows, report


def replacement_gate(report: dict) -> tuple[bool, list[str], list[str]]:
    """Stricter PART-B gate for active replacement. Returns (ok, errors, warnings).

    BANKNIFTY is monthly-only: missing weeklies is NOT a failure (monthly required).
    NIFTY/SENSEX require current+next weekly + monthly, with complete CE/PE on the
    current and next weekly. Both NIFTY auto-strike probes must fully pass.
    """
    errs: list[str] = []
    warns: list[str] = []

    if report["rowCount"] < _MIN_ROW_THRESHOLD:
        errs.append("GENERATED_FILE_INVALID")

    for idx in fx.TARGET_INDICES:
        cov = report["indexes"].get(idx)
        if not cov or not cov["rowCount"]:
            errs.append(f"INDEX_COVERAGE_MISSING:{idx}")
            continue
        if idx in _MONTHLY_ONLY_INDICES:
            if not cov["monthly"]:
                errs.append(f"NO_MONTHLY:{idx}")
            if not cov["currentWeekly"]:
                warns.append(f"{idx}:MONTHLY_ONLY_NO_WEEKLY")
        else:
            if not cov["currentWeekly"]:
                errs.append(f"NO_CURRENT_WEEKLY:{idx}")
            if not cov["nextWeekly"]:
                errs.append(f"NO_NEXT_WEEKLY:{idx}")
            if not cov["monthly"]:
                errs.append(f"NO_MONTHLY:{idx}")
            for sr in cov["strikeRanges"]:
                if sr["type"] in ("CURRENT_WEEKLY", "NEXT_WEEKLY") and not sr["cePeComplete"]:
                    errs.append(f"CE_PE_PAIR_MISMATCH:{idx}:{sr['type']}")
                elif sr["type"] == "MONTHLY" and not sr["cePeComplete"]:
                    warns.append(f"{idx}:MONTHLY_CE_PE_MISMATCH")

    for chk in report["autoStrikeChecks"]:
        if chk["status"] != "PASS" or not chk["atmMatch"] or not chk["strikesMatch"]:
            errs.append(f"AUTO_STRIKE_FAIL:{chk['index']}@{int(chk['ref'])}")

    return (not errs, errs, warns)


def do_replace_active(gen_file: Path, report: dict) -> dict:
    """Backup → atomic replace → sidecar meta. Returns the replacement report dict."""
    replaced_at = datetime.now(timezone.utc).isoformat()
    new_checksum = _sha256(gen_file)
    new_size = gen_file.stat().st_size if gen_file.is_file() else None

    old_size = _ACTIVE.stat().st_size if _ACTIVE.is_file() else None
    old_checksum = _sha256(_ACTIVE)

    rep: dict = {
        "source": "FYERS",
        "downloadedAt": report["downloadedAt"],
        "replacedAt": replaced_at,
        "activePath": str(_ACTIVE),
        "generatedPath": str(gen_file),
        "oldSize": old_size,
        "newSize": new_size,
        "oldChecksum": old_checksum,
        "newChecksum": new_checksum,
        "validationStatus": report["validation"]["status"],
        "warnings": list(report["validation"]["warnings"]),
        "errors": list(report["validation"]["errors"]),
        "backendRestartRequired": True,
        "cacheReloadSupported": False,
    }

    # ── Backup (only if an active file exists) ────────────────────────────────
    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if _ACTIVE.is_file():
        ts = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup_path = _BACKUP_DIR / f"CompactScrip.{ts}.csv"
        shutil.copy2(_ACTIVE, backup_path)
        backup_checksum = _sha256(backup_path)
        if backup_checksum != old_checksum:
            raise RuntimeError(f"BACKUP_VERIFY_FAILED: {backup_path} checksum mismatch")
        rep["backupPath"] = str(backup_path)
        rep["backupChecksum"] = backup_checksum
        rep["backupVerified"] = True
    else:
        rep["backupPath"] = None
        rep["backupVerified"] = False
        rep["warnings"].append("ACTIVE_FILE_MISSING_NO_BACKUP")

    # ── Atomic replace (temp in same dir → os.replace) ────────────────────────
    _ACTIVE.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _ACTIVE.parent / f".CompactScrip.replace.{os.getpid()}.tmp"
    shutil.copy2(gen_file, tmp_path)
    os.replace(tmp_path, _ACTIVE)  # atomic on same filesystem
    rep["activeFileReplaced"] = True
    rep["activeChecksumAfter"] = _sha256(_ACTIVE)

    # ── Sidecar metadata (read-only for health endpoint; parser ignores it) ───
    meta = {
        "source": "FYERS",
        "generatedAt": report["downloadedAt"],
        "replacedAt": replaced_at,
        "sourceUrls": report["urls"],
        "rowCount": report["rowCount"],
        "checksum": rep["activeChecksumAfter"],
    }
    with open(_ACTIVE_META, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    rep["metadataPath"] = str(_ACTIVE_META)

    return rep


def run_refresh(output_dir: str = "data/sm-generated", replace_active: bool = False,
                timeout: int = 60) -> dict:
    """Core refresh: download → transform → validate → (optional) atomic replace.

    Returns the full report dict (no printing, no sys.exit). Importable by the
    monthly wrapper (SM3A). Replacement happens only when replace_active=True AND
    validation + the replacement gate pass. TransformError is captured into a
    FAIL report rather than raised.
    """
    out_dir = (_PYBACKEND / output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    gen_file = out_dir / "fyers_CompactScrip.generated.csv"
    report_file = out_dir / "fyers_symbol_master_report.json"
    replace_report_file = out_dir / "fyers_active_replace_report.json"

    try:
        all_rows, report = build_and_validate(timeout)
    except fx.TransformError as exc:
        return {"source": "FYERS", "mode": "REPLACE_ACTIVE" if replace_active else "DRY_RUN",
                "validation": {"status": "FAIL", "errors": [exc.code], "warnings": []},
                "message": exc.message, "activeFileReplaced": False,
                "backendRestartRequired": False}

    if all_rows:
        fx.write_compact_csv(all_rows, str(gen_file))
    report["generatedFile"] = str(gen_file)
    report["generatedFileSizeBytes"] = gen_file.stat().st_size if gen_file.is_file() else None
    report["generatedChecksum"] = _sha256(gen_file)
    report["activeFileReplaced"] = False
    report["dryRun"] = not replace_active
    report["mode"] = "REPLACE_ACTIVE" if replace_active else "DRY_RUN"

    status = report["validation"]["status"]
    gate_ok, gate_errors, gate_warnings = replacement_gate(report)
    report["replacementGate"] = {"ok": gate_ok, "errors": gate_errors, "warnings": gate_warnings}

    replace_result: dict | None = None
    if replace_active:
        if status != "PASS":
            report["replacementBlocked"] = "VALIDATION_FAILED"
        elif not gate_ok:
            report["replacementBlocked"] = "REPLACEMENT_GATE_FAILED"
        elif not gen_file.is_file():
            report["replacementBlocked"] = "GENERATED_FILE_MISSING"
        else:
            replace_result = do_replace_active(gen_file, report)
            report["activeFileReplaced"] = True
            with open(replace_report_file, "w", encoding="utf-8") as fh:
                json.dump(replace_result, fh, indent=2)

    report["replaceResult"] = replace_result
    report["reportFile"] = str(report_file)
    report["replaceReportFile"] = str(replace_report_file) if replace_result else None
    report["backendRestartRequired"] = bool(replace_result)

    with open(report_file, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    return report


def _print_summary(report: dict) -> None:
    """Print the concise console summary from a run_refresh() report."""
    if "indexes" not in report:  # TransformError early-return shape
        print(json.dumps(report, indent=2))
        return
    replace_result = report.get("replaceResult")
    summary = {
        "status": report["validation"]["status"],
        "mode": report.get("mode"),
        "generatedFile": report.get("generatedFile"),
        "report": report.get("reportFile"),
        "rowCount": report.get("rowCount"),
        "coverage": {idx: {"currentWeekly": report["indexes"][idx]["currentWeekly"],
                           "nextWeekly": report["indexes"][idx]["nextWeekly"],
                           "monthly": report["indexes"][idx]["monthly"],
                           "warnings": report["indexes"][idx]["warnings"]} for idx in fx.TARGET_INDICES},
        "autoStrike": [{"index": c["index"], "ref": c["ref"], "atm": c.get("atm"),
                        "atmMatch": c["atmMatch"], "strikesMatch": c["strikesMatch"],
                        "status": c["status"]} for c in report["autoStrikeChecks"]],
        "replacementGate": report["replacementGate"],
        "activeFileReplaced": report["activeFileReplaced"],
    }
    if report.get("replacementBlocked"):
        summary["replacementBlocked"] = report["replacementBlocked"]
    if replace_result:
        summary["replaceReport"] = report.get("replaceReportFile")
        summary["backupPath"] = replace_result.get("backupPath")
        summary["newChecksum"] = replace_result.get("newChecksum")
        summary["metadataPath"] = replace_result.get("metadataPath")
        summary["backendRestartRequired"] = True
        summary["RESTART_NOTE"] = ("Backend restart required for the running process to load the "
                                   "new Symbol Master (symbol_master.py caches on first load).")
    print(json.dumps(summary, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="FYERS symbol master refresh (SM2A generate / SM2B replace)")
    ap.add_argument("--output-dir", default="data/sm-generated",
                    help="Directory for generated file + reports (relative to pythonbackend/)")
    ap.add_argument("--dry-run", action="store_true", default=True,
                    help="Generate + validate only (default). Never touches active file.")
    ap.add_argument("--replace-active", action="store_true",
                    help="SM2B: replace the active CompactScrip.csv after a PASS gate (backup + atomic).")
    ap.add_argument("--replace", action="store_true", help="(Deprecated) use --replace-active.")
    ap.add_argument("--timeout", type=int, default=60)
    args = ap.parse_args()

    if args.replace and not args.replace_active:
        print(json.dumps({"status": "error", "errorCode": "USE_REPLACE_ACTIVE",
                          "message": "Use --replace-active (SM2B). The old --replace is deprecated."}, indent=2))
        return 2

    report = run_refresh(output_dir=args.output_dir, replace_active=args.replace_active, timeout=args.timeout)
    _print_summary(report)

    status = report["validation"]["status"]
    if args.replace_active and not report.get("activeFileReplaced"):
        return 1
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
