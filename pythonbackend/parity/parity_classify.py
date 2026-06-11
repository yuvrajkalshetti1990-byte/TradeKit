"""
Parity mismatch classifier — wraps the existing certified diff tools and
classifies every mismatch against parity/divergence_registry.yaml.

This module does NOT recompute indicators and does NOT modify
parity_diff.py / tv_parity_diff.py — it post-processes their row output.

    BUG          — mismatch matched a registry entry classified BUG
    WHITELISTED  — mismatch matched an approved intentional-divergence entry
    UNCLASSIFIED — mismatch matched no active entry (needs root cause)

Usage
-----
From the pythonbackend/ directory:

    # Authoritative: TradingView export vs Python engine
    python -m parity.parity_classify --tv tv_export.csv [--ce ce.csv --pe pe.csv]

    # Internal regression: reference_pine vs incremental engine
    python -m parity.parity_classify --csv straddle.csv

    # With strategy config (activates condition-gated registry entries)
    python -m parity.parity_classify --tv tv_export.csv --config data/strategy_config_nifty.json

    # Custom registry / output
    python -m parity.parity_classify --csv c.csv --registry parity/divergence_registry.yaml --out report.json

Output: machine-readable JSON report (--out, default parity_classified_report.json)
plus a human summary on stdout.

EXIT CODES
----------
    0 — zero BUG and zero UNCLASSIFIED mismatches (phase success criterion)
    1 — one or more BUG mismatches
    2 — zero BUG but one or more UNCLASSIFIED mismatches
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Optional

import yaml

_HERE         = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

DEFAULT_REGISTRY = os.path.join(_HERE, "divergence_registry.yaml")

VALID_CLASSIFICATIONS = {"BUG", "WHITELISTED", "UNCLASSIFIED"}
VALID_OPS             = {"truthy", "eq", "ne"}

# Mismatch statuses per tool (matches each tool's --failures-only semantics)
MISMATCH_STATUSES = {
    "tv":       {"FAIL", "PY_NA"},
    "internal": {"FAIL", "LIVE_NA"},
}


# ---------------------------------------------------------------------------
# Registry loading / validation
# ---------------------------------------------------------------------------

def load_registry(path: str = DEFAULT_REGISTRY) -> dict:
    with open(path, encoding="utf-8") as f:
        reg = yaml.safe_load(f)
    if not isinstance(reg, dict) or "entries" not in reg:
        raise ValueError(f"Registry malformed (no top-level 'entries'): {path}")

    seen_ids: set[str] = set()
    for e in reg["entries"]:
        eid = e.get("id")
        if not eid or eid in seen_ids:
            raise ValueError(f"Registry entry missing/duplicate id: {e!r}")
        seen_ids.add(eid)

        cls = e.get("classification")
        if cls not in VALID_CLASSIFICATIONS:
            raise ValueError(f"{eid}: invalid classification {cls!r}")
        if cls == "WHITELISTED" and not (e.get("approved_by") and e.get("approved_on")):
            raise ValueError(f"{eid}: WHITELISTED requires approved_by + approved_on")

        match = e.get("match")
        if match is not None:
            if not match.get("fields"):
                raise ValueError(f"{eid}: match present but no fields listed")
            for cond in match.get("conditions") or []:
                if cond.get("op") not in VALID_OPS:
                    raise ValueError(f"{eid}: invalid condition op {cond.get('op')!r}")
                if not cond.get("path"):
                    raise ValueError(f"{eid}: condition missing path")
    return reg


# ---------------------------------------------------------------------------
# Condition evaluation against a strategy config JSON
# ---------------------------------------------------------------------------

def _config_lookup(config: Optional[dict], dotted: str) -> Any:
    node: Any = config
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _conditions_hold(entry_match: dict, config: Optional[dict]) -> bool:
    """ALL conditions must hold. Entries with conditions are inactive without a config."""
    conditions = entry_match.get("conditions") or []
    if not conditions:
        return True
    if config is None:
        return False
    for cond in conditions:
        val = _config_lookup(config, cond["path"])
        op  = cond["op"]
        if op == "truthy" and not val:
            return False
        if op == "eq" and val != cond.get("value"):
            return False
        if op == "ne" and (val is None or val == cond.get("value")):
            return False
    return True


_TIME_RE = re.compile(r"(\d{2}:\d{2}(?::\d{2})?)")


def _in_time_window(timestamp: Any, window: Optional[dict]) -> bool:
    if not window:
        return True
    m = _TIME_RE.search(str(timestamp))
    if not m:
        return False
    t = m.group(1)
    if len(t) == 5:
        t += ":00"
    start = window.get("start", "00:00:00")
    end   = window.get("end", "23:59:59")
    return start <= t <= end


# ---------------------------------------------------------------------------
# Classification core
# ---------------------------------------------------------------------------

def _entry_matches(entry: dict, row: dict, tool: str, config: Optional[dict]) -> bool:
    match = entry.get("match")
    if match is None:
        return False  # documentation-only entry
    if row.get("field") not in match["fields"]:
        return False
    statuses = match.get("statuses")
    if statuses and row.get("status") not in statuses:
        return False
    tools = match.get("tools")
    if tools and tool not in tools:
        return False
    if not _in_time_window(row.get("timestamp"), match.get("time_window")):
        return False
    return _conditions_hold(match, config)


def classify_rows(
    rows: list[dict],
    registry: dict,
    tool: str,
    config: Optional[dict] = None,
) -> tuple[list[dict], dict]:
    """
    Classify diff rows from the existing tools.

    Returns (classified_mismatches, totals). Non-mismatch rows are counted in
    totals but not returned. First active registry entry wins (file order).
    """
    if tool not in MISMATCH_STATUSES:
        raise ValueError(f"tool must be one of {sorted(MISMATCH_STATUSES)}, got {tool!r}")
    mismatch_statuses = MISMATCH_STATUSES[tool]
    entries = registry["entries"]

    classified: list[dict] = []
    totals = {
        "rows": len(rows), "pass": 0, "other": 0, "mismatches": 0,
        "BUG": 0, "WHITELISTED": 0, "UNCLASSIFIED": 0,
    }
    by_registry_id: dict[str, int] = {}
    by_field: dict[str, dict[str, int]] = {}

    for row in rows:
        status = row.get("status")
        if status == "PASS":
            totals["pass"] += 1
            continue
        if status not in mismatch_statuses:
            totals["other"] += 1
            continue

        totals["mismatches"] += 1
        classification = "UNCLASSIFIED"
        registry_id: Optional[str] = None
        for entry in entries:
            if _entry_matches(entry, row, tool, config):
                classification = entry["classification"]
                registry_id = entry["id"]
                break

        totals[classification] += 1
        if registry_id:
            by_registry_id[registry_id] = by_registry_id.get(registry_id, 0) + 1
        field = row.get("field", "?")
        by_field.setdefault(field, {"BUG": 0, "WHITELISTED": 0, "UNCLASSIFIED": 0})
        by_field[field][classification] += 1

        # Normalize value keys across the two tools
        expected = row.get("pine_value", row.get("ref_value"))
        actual   = row.get("py_value", row.get("live_value"))
        classified.append({
            "bar_index":      row.get("bar_index"),
            "timestamp":      row.get("timestamp"),
            "field":          field,
            "expected":       expected,
            "actual":         actual,
            "delta":          row.get("delta"),
            "status":         status,
            "classification": classification,
            "registry_id":    registry_id,
        })

    totals["by_registry_id"] = by_registry_id
    totals["by_field"] = by_field
    return classified, totals


# ---------------------------------------------------------------------------
# Diff-tool runners (reuse existing certified tools, unmodified)
# ---------------------------------------------------------------------------

def _run_tv(args) -> tuple[list[dict], int, dict]:
    from parity.tv_parity_diff import (
        _load_tv_csv, _load_ohlcv_csv, _tv_bars_to_candles,
        _run_python_engine, _compute_python_regime, run_tv_parity_diff,
        _DEFAULT_TOL, _OHLCV_FIELDS,
    )
    from parity.reference_pine import calc_synthetic_candles
    from app.strategy.constants import INDICATOR_LENGTH

    tv_bars, available = _load_tv_csv(args.tv)
    ce_candles = pe_candles = synthetic_py = None
    if args.ce:
        ce_candles = _load_ohlcv_csv(args.ce)
        pe_candles = _load_ohlcv_csv(args.pe)
        synthetic_py = calc_synthetic_candles(ce_candles, pe_candles)
        for f in _OHLCV_FIELDS:
            available[f] = True

    engine_candles = _tv_bars_to_candles(tv_bars)
    py_snaps = _run_python_engine(engine_candles)
    py_regimes: list[dict] = []
    for i, snap in enumerate(py_snaps):
        if not snap:
            py_regimes.append({})
            continue
        ce_c = ce_candles[i] if ce_candles and i < len(ce_candles) else None
        pe_c = pe_candles[i] if pe_candles and i < len(pe_candles) else None
        py_regimes.append(_compute_python_regime(snap, engine_candles[i], ce_c, pe_c))

    skip = args.skip if args.skip is not None else INDICATOR_LENGTH * 2
    tol  = args.tol if args.tol is not None else _DEFAULT_TOL
    rows, _ = run_tv_parity_diff(
        tv_bars=tv_bars, available=available, py_snaps=py_snaps,
        py_regimes=py_regimes, ce_candles=ce_candles, pe_candles=pe_candles,
        synthetic_py=synthetic_py, tolerance=tol, skip_bars=skip,
        failures_only=False, include_warmup=False,
    )
    return rows, len(tv_bars), {"tv": args.tv, "ce": args.ce, "pe": args.pe,
                                "skip_bars": skip, "tolerance": tol}


def _run_internal(args) -> tuple[list[dict], int, dict]:
    from parity.parity_diff import _load_csv, run_parity_diff, DEFAULT_TOL

    candles = _load_csv(args.csv)
    tol = args.tol if args.tol is not None else DEFAULT_TOL
    rows, _ = run_parity_diff(candles, tolerance=tol, failures_only=False)
    return rows, len(candles), {"csv": args.csv, "tolerance": tol}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def build_report(
    tool: str,
    inputs: dict,
    n_bars: int,
    registry: dict,
    registry_path: str,
    config_path: Optional[str],
    classified: list[dict],
    totals: dict,
) -> dict:
    inactive = [
        e["id"] for e in registry["entries"]
        if e.get("match") and (e["match"].get("conditions") and config_path is None)
    ]
    doc_only = [e["id"] for e in registry["entries"] if e.get("match") is None]
    verdict = (
        "CLEAN" if totals["BUG"] == 0 and totals["UNCLASSIFIED"] == 0
        else ("BUG" if totals["BUG"] else "UNCLASSIFIED")
    )
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "inputs": inputs,
        "bars": n_bars,
        "registry": {
            "path": registry_path,
            "schema_version": registry.get("schema_version"),
            "updated": registry.get("updated"),
            "entry_count": len(registry["entries"]),
            "documentation_only_entries": doc_only,
            "inactive_condition_gated_entries": inactive,
        },
        "config": config_path,
        "totals": totals,
        "verdict": verdict,
        "mismatches": classified,
    }


def print_summary(report: dict) -> None:
    t = report["totals"]
    print()
    print("=" * 62)
    print(f"  PARITY CLASSIFICATION SUMMARY  (tool={report['tool']}, bars={report['bars']})")
    print("=" * 62)
    print(f"  diff rows     : {t['rows']}")
    print(f"  PASS          : {t['pass']}")
    print(f"  non-mismatch  : {t['other']}  (SKIP/WARMUP/NO_PINE/BOTH_NA/PINE_NA/REF_NA)")
    print(f"  mismatches    : {t['mismatches']}")
    print(f"    BUG          : {t['BUG']}")
    print(f"    WHITELISTED  : {t['WHITELISTED']}")
    print(f"    UNCLASSIFIED : {t['UNCLASSIFIED']}")
    if t.get("by_registry_id"):
        print("  absorbed by registry entry:")
        for rid, n in sorted(t["by_registry_id"].items()):
            print(f"    {rid:<10} {n}")
    uncls = {f: c for f, c in (t.get("by_field") or {}).items() if c["UNCLASSIFIED"]}
    if uncls:
        print("  UNCLASSIFIED by field (each needs a root-cause writeup):")
        for f, c in sorted(uncls.items(), key=lambda x: -x[1]["UNCLASSIFIED"]):
            print(f"    {f:<24} {c['UNCLASSIFIED']}")
    inactive = report["registry"]["inactive_condition_gated_entries"]
    if inactive:
        print(f"  NOTE: condition-gated entries inactive (no --config): {', '.join(inactive)}")
    print(f"  VERDICT: {report['verdict']}")
    print("=" * 62)
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Classify parity mismatches as BUG / WHITELISTED / UNCLASSIFIED.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--tv", metavar="FILE",
                     help="TradingView export CSV (authoritative tv_parity_diff mode).")
    src.add_argument("--csv", metavar="FILE",
                     help="Straddle candle CSV (internal parity_diff mode).")
    p.add_argument("--ce", metavar="FILE", help="CE candle CSV (tv mode only).")
    p.add_argument("--pe", metavar="FILE", help="PE candle CSV (required with --ce).")
    p.add_argument("--registry", metavar="FILE", default=DEFAULT_REGISTRY,
                   help=f"Divergence registry YAML (default: {DEFAULT_REGISTRY}).")
    p.add_argument("--config", metavar="FILE",
                   help="Strategy config JSON — activates condition-gated registry entries.")
    p.add_argument("--out", metavar="FILE", default="parity_classified_report.json",
                   help="JSON report path (default: parity_classified_report.json).")
    p.add_argument("--tol", metavar="FLOAT", type=float, default=None,
                   help="Global tolerance passthrough (default: each tool's own default).")
    p.add_argument("--skip", metavar="N", type=int, default=None,
                   help="Warmup bars to skip (tv mode; default: tool's own default).")
    return p


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.ce and not args.pe:
        parser.error("--pe is required when --ce is provided.")
    if args.ce and not args.tv:
        parser.error("--ce/--pe apply to --tv mode only.")

    registry = load_registry(args.registry)
    config: Optional[dict] = None
    if args.config:
        with open(args.config, encoding="utf-8") as f:
            config = json.load(f)

    if args.tv:
        tool = "tv"
        print(f"[INFO] tv mode: {args.tv}")
        rows, n_bars, inputs = _run_tv(args)
    else:
        tool = "internal"
        print(f"[INFO] internal mode: {args.csv}")
        rows, n_bars, inputs = _run_internal(args)

    classified, totals = classify_rows(rows, registry, tool, config)
    report = build_report(tool, inputs, n_bars, registry, args.registry,
                          args.config, classified, totals)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"[INFO] JSON report written → {args.out}")
    print_summary(report)

    if totals["BUG"]:
        return 1
    if totals["UNCLASSIFIED"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
