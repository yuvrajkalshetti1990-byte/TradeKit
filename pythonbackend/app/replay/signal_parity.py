"""
Signal parity — Phase 5.2.

Compares replay-computed per-bar signals (regime / trade_type / trig) against the
live engine's recorded decisions in the production `audit_logs` table for the target
date. The DB is opened READ-ONLY (sqlite URI mode=ro) — it physically cannot write.

Reference trustworthiness:
  - `signals` table is empty in this DB -> not usable.
  - `audit_logs` has per-bar regime/trade_type/signal for the target date -> used.
The signal field in audit_logs is proc_signal's trig string ("—"/"OLD"/"NEW"/...).

Output is reporting only. No trades. No headline P&L. signal_parity.trusted stays False.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.replay.models import SignalFieldComparison, SignalParity, SignalRecord

_MAX_MISMATCHES = 100


def _read_audit_logs_ro(db_path: str, date: str) -> list[dict[str, Any]]:
    """Read audit_logs for the target date via a strictly read-only connection."""
    uri = f"file:{db_path}?mode=ro"
    rows: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError:
        return rows
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT timestamp, strike_price, regime, trade_type, signal "
            "FROM audit_logs WHERE date = ? OR timestamp LIKE ? ORDER BY timestamp",
            (date, f"{date}%"),
        )
        for r in cur.fetchall():
            rows.append({
                "timestamp": r["timestamp"],
                "strike_price": float(r["strike_price"]) if r["strike_price"] is not None else None,
                "regime": r["regime"],
                "trade_type": r["trade_type"],
                "signal": r["signal"],
            })
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    return rows


def _field_status(matched: int, compared: int) -> str:
    if compared == 0:
        return "NOT_ENOUGH_DATA"
    rate = matched / compared
    if matched == compared:
        return "PASS"
    if rate >= 0.9:
        return "PARTIAL"
    return "FAIL"


def run_signal_parity(
    *,
    index: str,
    date: str,
    db_path: str,
    replay_signals: list[SignalRecord],
) -> SignalParity:
    """Compare replay signals against audit_logs reference for the target date."""
    sp = SignalParity(index=index, date=date, reference_source="audit_logs", replay_signals=replay_signals)

    ref_rows = _read_audit_logs_ro(db_path, date)
    sp.reference_rows = len(ref_rows)

    if not ref_rows:
        sp.status = "NOT_ENOUGH_DATA"
        sp.notes.append(
            "No audit_logs reference rows for target date; signals table is empty. "
            "Signal parity cannot be computed against a trusted reference."
        )
        return sp

    # Reference indexed by (timestamp, strike_price); last write wins.
    ref_by_key: dict[tuple[str, float | None], dict[str, Any]] = {}
    for r in ref_rows:
        ref_by_key[(r["timestamp"], r["strike_price"])] = r

    cmp = {f: {"compared": 0, "matched": 0} for f in ("regime", "trade_type", "signal")}
    mismatches: list[dict[str, Any]] = []

    for rec in replay_signals:
        key = (rec.timestamp, rec.strike_price)
        ref = ref_by_key.get(key)
        if ref is None:
            continue
        pairs = {
            "regime": (rec.regime, ref["regime"]),
            "trade_type": (rec.trade_type, ref["trade_type"]),
            "signal": (rec.trig, ref["signal"]),
        }
        for fname, (rep_v, ref_v) in pairs.items():
            if ref_v is None:
                continue
            cmp[fname]["compared"] += 1
            if str(rep_v) == str(ref_v):
                cmp[fname]["matched"] += 1
            elif len(mismatches) < _MAX_MISMATCHES:
                mismatches.append({
                    "timestamp": rec.timestamp, "label": rec.label, "field": fname,
                    "replay": str(rep_v), "reference": str(ref_v),
                })

    field_statuses = []
    for fname in ("regime", "trade_type", "signal"):
        c = cmp[fname]["compared"]
        m = cmp[fname]["matched"]
        st = _field_status(m, c)
        field_statuses.append(st)
        sp.field_comparisons.append(SignalFieldComparison(
            field=fname, compared=c, matched=m, mismatched=c - m, status=st,
        ))

    sp.mismatches = mismatches
    usable = [s for s in field_statuses if s != "NOT_ENOUGH_DATA"]
    if not usable:
        sp.status = "NOT_ENOUGH_DATA"
    elif all(s == "PASS" for s in usable):
        sp.status = "PASS"
    elif any(s == "FAIL" for s in usable):
        sp.status = "FAIL"
    else:
        sp.status = "PARTIAL"

    sp.trusted = False  # Phase 5.2: never trusted for trade simulation
    sp.notes.append(
        "Reference = live engine audit_logs (regime/trade_type/signal=trig). "
        "Replay computed via pure regime/mode/trade_type/proc_signal; experimental only."
    )
    # Diagnostic: regime/trade_type depend on close & ce/pe-gain (day_open anchoring),
    # so they are sensitive to candle-data differences; signal(trig) is more robust.
    regime_fc = next((f for f in sp.field_comparisons if f.field == "regime"), None)
    signal_fc = next((f for f in sp.field_comparisons if f.field == "signal"), None)
    if (regime_fc and signal_fc and regime_fc.compared and signal_fc.compared
            and (regime_fc.matched / regime_fc.compared) < (signal_fc.matched / signal_fc.compared)):
        sp.notes.append(
            "DIAGNOSTIC: regime/trade_type match worse than signal(trig). regime/trade_type "
            "depend on straddle close and ce/pe day-open anchoring — this pattern is consistent "
            "with a CANDLE-DATA-SOURCE difference (historical REST close vs live-recorded/tick "
            "straddle close), not a formula bug. Reconcile candles bar-by-bar before trusting trades."
        )
    return sp
