#!/usr/bin/env python3
"""
pre_live_readiness.py — READ-ONLY pre-LIVE runtime verification.

One command an operator runs after any deployment or restart to PROVE the runtime
is actually ready before supervised LIVE validation. Exits PASS (0) / FAIL (1).

HARD GUARANTEES — this tool is a diagnostic, NOT part of trading logic:
  * Never modifies the database (SQLite opened with mode=ro).
  * Never runs a migration, never alters schema.
  * Never refreshes a token, never logs into a broker, never places/cancels an order.
  * Never mutates configuration, kill switch, capability, or reconciliation state.
  * When a fact cannot be determined SAFELY, it reports UNKNOWN — it never guesses.

It is a plain operational script under pythonbackend/scripts/ (like check_broker_readiness.py).
App code must never import it — main.py in particular. Backend startup neither runs nor
depends on it; it is a DEPLOYMENT CERTIFICATION tool, not part of the runtime trading
engine. It imports read-only app accessors lazily and fails soft to UNKNOWN if they are
unavailable, so the DB-only checks always run under a bare python3.

Usage:
    python scripts/pre_live_readiness.py                 # human report, exit 0/1
    python scripts/pre_live_readiness.py --ci            # key=value lines for CI/CD
    python scripts/pre_live_readiness.py --json          # machine-readable JSON
    python scripts/pre_live_readiness.py --db /path.db   # override DB path
    python scripts/pre_live_readiness.py --base-url http://127.0.0.1:8000
    python scripts/pre_live_readiness.py --no-http       # skip the running-backend probe

Exit code is the contract in every mode: 0 = Overall PASS, 1 = anything else.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sqlite3
import sys
from pathlib import Path
from typing import Any

# ── Status vocabulary ────────────────────────────────────────────────────────
PASS = "PASS"
FAIL = "FAIL"
UNKNOWN = "UNKNOWN"
INFO = "INFO"  # displayed but never gates the overall verdict

_HERE = Path(__file__).resolve().parent          # pythonbackend/scripts/
_BACKEND_ROOT = _HERE.parent                      # pythonbackend/  (app import root)
_REPO_ROOT = _BACKEND_ROOT.parent                 # repo root       (git + default DB)

# The three side-aware (B1/B2) tables that MUST carry strategy_side.
_STRATEGY_SIDE_TABLES = ("live_orders", "broker_fills", "live_reconciliation_state")

# Fallback required-column map, used ONLY if db.live_schema cannot be imported.
# Kept identical to db/live_schema.py::_ADDITIVE_COLUMNS so the check stays honest
# even under a bare interpreter. The imported version is authoritative.
_FALLBACK_ADDITIVE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "broker_fills": [
        ("live_order_id", "TEXT"), ("transaction_type", "TEXT"),
        ("execution_broker", "TEXT"), ("raw_fill_json", "TEXT"),
        ("execution_id", "TEXT"), ("strategy_side", "TEXT"),
    ],
    "live_order_events": [
        ("live_order_id", "TEXT"), ("old_status", "TEXT"),
        ("reason_code", "TEXT"), ("payload_json", "TEXT"),
    ],
    "live_orders": [
        ("reconciliation_status", "TEXT"), ("reconciliation_reason", "TEXT"),
        ("straddle_group_id", "TEXT"), ("execution_id", "TEXT"),
        ("strategy_side", "TEXT"),
    ],
    "live_reconciliation_state": [("strategy_side", "TEXT")],
}


# ── DB path resolution (never opens read/write) ──────────────────────────────
def resolve_db_path(override: str | None) -> tuple[str, str]:
    """Return (path, source). Prefer the app's own DB_PATH so we check exactly the
    DB the backend uses; fall back to the documented repo-root location."""
    if override:
        return override, "cli --db"
    try:
        from db.database import DB_PATH  # authoritative
        return str(DB_PATH), "db.database.DB_PATH"
    except Exception:
        return str(_REPO_ROOT / "strategy_data.db"), "computed (repo-root)"


def _ro_connect(db_path: str) -> sqlite3.Connection:
    """Open the SQLite DB strictly read-only via URI. Raises if it cannot."""
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
    """Column names for `table`, or None if the table does not exist."""
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    )
    if cur.fetchone() is None:
        return None
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _required_additive_columns() -> tuple[dict[str, list[tuple[str, str]]], bool]:
    """(map, authoritative?). Authoritative when imported from db.live_schema."""
    try:
        from db.live_schema import _ADDITIVE_COLUMNS  # single source of truth
        return dict(_ADDITIVE_COLUMNS), True
    except Exception:
        return dict(_FALLBACK_ADDITIVE_COLUMNS), False


# ── Section 1: Runtime information ───────────────────────────────────────────
def check_runtime(db_path: str, db_source: str) -> dict[str, Any]:
    try:
        git_commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(_REPO_ROOT), stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        git_commit = UNKNOWN

    db_exists = Path(db_path).exists()
    status = PASS if db_exists else FAIL
    reason = None if db_exists else f"DB file not found at {db_path}"
    return {
        "status": status,
        "reason": reason,
        "fields": {
            "hostname": socket.gethostname(),
            "cwd": os.getcwd(),
            "db_path": db_path,
            "db_path_source": db_source,
            "db_exists": db_exists,
            "git_commit": git_commit,
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        },
    }


# ── Section 2: Schema — strategy_side present on the three tables ─────────────
def check_schema(conn: sqlite3.Connection | None) -> dict[str, Any]:
    per_table: dict[str, str] = {}
    reasons: list[str] = []
    if conn is None:
        for t in _STRATEGY_SIDE_TABLES:
            per_table[t] = UNKNOWN
        return {"status": UNKNOWN, "reason": "DB not readable", "tables": per_table}

    overall = PASS
    for t in _STRATEGY_SIDE_TABLES:
        cols = _table_columns(conn, t)
        if cols is None:
            per_table[t] = FAIL
            reasons.append(f"table {t} missing")
            overall = FAIL
        elif "strategy_side" in cols:
            per_table[t] = PASS
        else:
            per_table[t] = FAIL
            reasons.append(f"strategy_side missing from {t}")
            overall = FAIL
    return {"status": overall, "reason": "; ".join(reasons) or None, "tables": per_table}


# ── Section 3: Migration — every additive column present ─────────────────────
def check_migration(conn: sqlite3.Connection | None) -> dict[str, Any]:
    required, authoritative = _required_additive_columns()
    if conn is None:
        return {
            "status": UNKNOWN, "reason": "DB not readable",
            "authoritative_source": authoritative, "missing": {},
        }

    missing: dict[str, list[str]] = {}
    for table, cols in required.items():
        existing = _table_columns(conn, table)
        if existing is None:
            missing[table] = ["<TABLE MISSING>"]
            continue
        gap = [c for c, _t in cols if c not in existing]
        if gap:
            missing[table] = gap

    status = PASS if not missing else FAIL
    if missing:
        parts = [f"{t}: {', '.join(cols)}" for t, cols in missing.items()]
        reason = "missing additive columns → " + " | ".join(parts)
    else:
        reason = None
    return {
        "status": status, "reason": reason,
        "authoritative_source": authoritative, "missing": missing,
    }


# ── Section 4: Reconciliation rows — SHORT & LONG per-side rows exist ─────────
def check_reconciliation(conn: sqlite3.Connection | None) -> dict[str, Any]:
    required_ids = ("ZERODHA:DEFAULT:SHORT", "ZERODHA:DEFAULT:LONG")
    if conn is None:
        return {"status": UNKNOWN, "reason": "DB not readable", "rows": {}}

    cols = _table_columns(conn, "live_reconciliation_state")
    if cols is None:
        return {"status": FAIL, "reason": "live_reconciliation_state table missing", "rows": {}}
    if "strategy_side" not in cols:
        return {
            "status": FAIL,
            "reason": "cannot verify per-side rows — strategy_side column missing",
            "rows": {},
        }

    rows: dict[str, Any] = {}
    reasons: list[str] = []
    overall = PASS
    for rid in required_ids:
        cur = conn.execute(
            "SELECT id, strategy_side, status, reason, checked_at "
            "FROM live_reconciliation_state WHERE id=?",
            (rid,),
        )
        r = cur.fetchone()
        if r is None:
            rows[rid] = None
            reasons.append(f"{rid.rsplit(':', 1)[-1]} reconciliation row missing")
            overall = FAIL
        else:
            rows[rid] = {
                "status": r["status"],
                "reason": r["reason"],
                "checked_at": r["checked_at"],
            }
    return {"status": overall, "reason": "; ".join(reasons) or None, "rows": rows}


# ── Section 5: Broker readiness (read-only accessors + optional HTTP) ─────────
def _probe_kill_switch(base_url: str, timeout: float) -> tuple[str, str | None]:
    """Read the RUNNING backend's kill-switch state. Returns (state, note).

    Why this is an HTTP read and not an import: the switch lives in
    ``app.adapters.live_kill_switch._engaged`` — a module-level, lock-guarded,
    in-process variable that is NEVER persisted to disk or DB. Importing that
    module from this script would instantiate a FRESH copy sitting at its
    default-safe ``True``, so an in-process read would report ENGAGED regardless
    of what the live process is actually doing. The only component that can
    answer for the running backend is the running backend. When it is
    unreachable (or --no-http) the honest answer is UNKNOWN — there is no
    offline substitute, and guessing is not one.

    The route populates ``killSwitchEngaged`` from the same ``is_engaged()`` the
    engine's own mutation guard calls, and ``killSwitchReason`` from
    ``is_broker_mutation_allowed()`` — so this is one hop from the source of truth.
    """
    import urllib.request
    url = base_url.rstrip("/") + "/api/v1/live/readiness"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # read-only GET
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return UNKNOWN, f"backend unreachable ({type(exc).__name__})"

    # The route returns {"status": "success", "data": {<verdict>}} — the flags live
    # in the envelope BODY. Reading the envelope itself always yielded None, which
    # is why this reported UNKNOWN against a perfectly healthy backend. Fall back to
    # the top level so an un-enveloped response would still resolve.
    body = payload.get("data")
    if not isinstance(body, dict):
        body = payload

    engaged = body.get("killSwitchEngaged")
    reason = body.get("killSwitchReason")
    if engaged is True:
        return "ENGAGED", reason
    if engaged is False:
        return "DISENGAGED", reason
    return UNKNOWN, "killSwitchEngaged absent in response"


def check_broker(base_url: str, use_http: bool, http_timeout: float) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    reasons: list[str] = []
    overall = PASS

    # broker configured + token (persisted, no network) ------------------------
    try:
        from app.services.broker_registry import get_strategy_execution_session_status
        sess = get_strategy_execution_session_status()
        configured = bool(sess.get("present"))
        token_status = sess.get("tokenStatus", UNKNOWN)
        fresh = bool(sess.get("validationFresh"))
        facts["broker_configured"] = configured
        facts["token_status"] = token_status
        facts["token_last_validated_at"] = sess.get("lastValidatedAt")
        facts["token_validation_stale_hours"] = sess.get("validationStaleHours")
        facts["token_validation_fresh"] = fresh
        facts["client_id"] = sess.get("clientId")

        if not configured:
            overall = FAIL
            reasons.append("no strategyExecution ZERODHA account configured")
        # GATING: LIVE needs a token validated VALID during the current IST day.
        elif token_status != "VALID":
            overall = FAIL
            reasons.append(f"Zerodha token {str(token_status).lower()}")
        elif not fresh:
            overall = FAIL
            reasons.append("Zerodha token validation not from current IST day")
    except Exception as exc:
        facts["broker_configured"] = UNKNOWN
        facts["token_status"] = UNKNOWN
        facts["broker_accessor_error"] = f"{type(exc).__name__}"
        overall = FAIL if overall == PASS else overall
        reasons.append("broker/token status UNKNOWN (accessor unavailable)")

    # LIVE capability (persisted; INFO — safe default is disabled) --------------
    try:
        from app.services.live_capability import is_capability_enabled
        facts["live_capability_enabled"] = bool(is_capability_enabled())
    except Exception:
        facts["live_capability_enabled"] = UNKNOWN

    # reconciliation runtime enabled (env; INFO) --------------------------------
    try:
        from app.services.live_lifecycle_runtime import is_runtime_reconciliation_enabled
        facts["reconciliation_runtime_enabled"] = bool(is_runtime_reconciliation_enabled())
    except Exception:
        facts["reconciliation_runtime_enabled"] = UNKNOWN

    # kill switch (in-process only → HTTP probe or UNKNOWN; INFO) ---------------
    # The note carries the backend's own killSwitchReason on success (e.g. ALLOWED,
    # KILL_SWITCH_NOT_DISENGAGED) and the failure cause otherwise.
    if use_http:
        state, note = _probe_kill_switch(base_url, http_timeout)
        facts["kill_switch"] = state
        if note:
            facts["kill_switch_note"] = note
    else:
        facts["kill_switch"] = UNKNOWN
        facts["kill_switch_note"] = "--no-http (in-process state not queried)"

    return {"status": overall, "reason": "; ".join(reasons) or None, "facts": facts}


# ── Orchestration ────────────────────────────────────────────────────────────
def run(args: argparse.Namespace) -> dict[str, Any]:
    db_path, db_source = resolve_db_path(args.db)
    runtime = check_runtime(db_path, db_source)

    conn: sqlite3.Connection | None = None
    db_open_error: str | None = None
    if Path(db_path).exists():
        try:
            conn = _ro_connect(db_path)
        except Exception as exc:
            db_open_error = f"{type(exc).__name__}: {exc}"

    try:
        schema = check_schema(conn)
        migration = check_migration(conn)
        reconciliation = check_reconciliation(conn)
    finally:
        if conn is not None:
            conn.close()

    broker = check_broker(args.base_url, use_http=not args.no_http,
                          http_timeout=args.http_timeout)

    sections = {
        "runtime": runtime,
        "schema": schema,
        "migration": migration,
        "reconciliation": reconciliation,
        "broker": broker,
    }

    # Overall: PASS only if every gating section is PASS. FAIL or UNKNOWN in any
    # gating section → FAIL (fail-closed; unproven readiness is NOT a GO).
    overall_reasons: list[str] = []
    if db_open_error:
        overall_reasons.append(f"DB open failed: {db_open_error}")
    overall = PASS
    for name, sec in sections.items():
        st = sec.get("status")
        if st in (FAIL, UNKNOWN):
            overall = FAIL
            r = sec.get("reason")
            overall_reasons.append(f"{name}: {r or st}")

    return {
        "overall": overall,
        "overall_reasons": overall_reasons,
        "db_open_error": db_open_error,
        "sections": sections,
    }


# ── Rendering ────────────────────────────────────────────────────────────────
def _line(label: str, status: str, note: str | None = None) -> str:
    tag = {PASS: "PASS", FAIL: "FAIL", UNKNOWN: "UNKNOWN", INFO: "INFO"}.get(status, status)
    return f"  {label:<34} {tag}" + (f"  ({note})" if note else "")


def render(result: dict[str, Any]) -> str:
    s = result["sections"]
    out: list[str] = []
    out.append("=" * 48)
    out.append("PRE-LIVE READINESS")
    out.append("=" * 48)

    # Runtime
    rt = s["runtime"]["fields"]
    out.append("")
    out.append("Runtime")
    out.append(f"  hostname     {rt['hostname']}")
    out.append(f"  cwd          {rt['cwd']}")
    out.append(f"  DB_PATH      {rt['db_path']}  [{rt['db_path_source']}]")
    out.append(f"  git commit   {rt['git_commit']}")
    out.append(f"  python       {rt['python']}")
    out.append(f"  -> {s['runtime']['status']}"
               + (f" ({s['runtime']['reason']})" if s['runtime']['reason'] else ""))

    # Schema
    out.append("")
    out.append("Schema (strategy_side column)")
    for t, st in s["schema"]["tables"].items():
        out.append(_line(t, st))
    out.append(f"  -> {s['schema']['status']}"
               + (f" ({s['schema']['reason']})" if s['schema']['reason'] else ""))

    # Migration
    out.append("")
    src = "authoritative" if s["migration"].get("authoritative_source") else "fallback list"
    out.append(f"Migration (additive columns, {src})")
    if s["migration"]["status"] == PASS:
        out.append("  all required additive columns present")
    elif s["migration"]["status"] == UNKNOWN:
        out.append("  UNKNOWN — DB not readable")
    else:
        for t, cols in s["migration"]["missing"].items():
            out.append(f"  {t}: MISSING {', '.join(cols)}")
    out.append(f"  -> {s['migration']['status']}")

    # Reconciliation
    out.append("")
    out.append("Reconciliation rows")
    rows = s["reconciliation"]["rows"]
    if not rows and s["reconciliation"]["status"] in (FAIL, UNKNOWN):
        out.append(f"  {s['reconciliation']['reason']}")
    for rid in ("ZERODHA:DEFAULT:SHORT", "ZERODHA:DEFAULT:LONG"):
        v = rows.get(rid)
        if v is None:
            out.append(f"  {rid:<26} MISSING")
        else:
            out.append(f"  {rid:<26} status={v['status']} reason={v['reason']} "
                       f"checked_at={v['checked_at']}")
    out.append(f"  -> {s['reconciliation']['status']}"
               + (f" ({s['reconciliation']['reason']})" if s['reconciliation']['reason'] else ""))

    # Broker
    out.append("")
    out.append("Broker readiness")
    f = s["broker"]["facts"]
    out.append(f"  broker configured           {f.get('broker_configured')}")
    tok = f"{f.get('token_status')}"
    if f.get("token_last_validated_at"):
        tok += f" (lastValidated={f.get('token_last_validated_at')}, " \
               f"staleH={f.get('token_validation_stale_hours')}, fresh={f.get('token_validation_fresh')})"
    out.append(f"  token status (last known)   {tok}")
    out.append(f"  reconciliation runtime      {'ENABLED' if f.get('reconciliation_runtime_enabled') is True else ('DISABLED' if f.get('reconciliation_runtime_enabled') is False else UNKNOWN)}  [INFO]")
    out.append(f"  LIVE capability             {'ENABLED' if f.get('live_capability_enabled') is True else ('DISABLED' if f.get('live_capability_enabled') is False else UNKNOWN)}  [INFO]")
    ks_note = f" — {f.get('kill_switch_note')}" if f.get("kill_switch_note") else ""
    out.append(f"  kill switch                 {f.get('kill_switch')}  [INFO]{ks_note}")
    out.append(f"  -> {s['broker']['status']}"
               + (f" ({s['broker']['reason']})" if s['broker']['reason'] else ""))

    # Overall
    out.append("")
    out.append("=" * 48)
    out.append(f"Overall")
    out.append(f"  {result['overall']}")
    for r in result["overall_reasons"]:
        out.append(f"  - {r}")
    out.append("=" * 48)
    return "\n".join(out)


# ── CI rendering ─────────────────────────────────────────────────────────────
# Stable, greppable key=value contract for CI/CD, deploy scripts and post-start
# hooks. The keys below are an API: their names, their order and their vocabulary
# (PASS/FAIL/UNKNOWN) must not change without updating deploy/deploy.sh and
# docs/LIVE_OPERATIONAL_RUNBOOK.md. Values are taken verbatim from run() — this
# renderer never re-derives a verdict, so --ci, --json and the human report can
# never disagree.
_CI_SECTION_KEYS: tuple[tuple[str, str], ...] = (
    ("RUNTIME", "runtime"),
    ("SCHEMA", "schema"),
    ("MIGRATION", "migration"),
    ("RECONCILIATION", "reconciliation"),
    ("BROKER", "broker"),
)


def render_ci(result: dict[str, Any]) -> str:
    """One `KEY=VALUE` per line. PRE_LIVE_READINESS and OVERALL are both the
    top-level verdict (the named gate and the summary line respectively).
    REASON= lines are emitted only when something is not PASS."""
    overall = result["overall"]
    out: list[str] = [f"PRE_LIVE_READINESS={overall}"]
    for key, name in _CI_SECTION_KEYS:
        out.append(f"{key}={result['sections'][name].get('status', UNKNOWN)}")
    out.append(f"OVERALL={overall}")
    for r in result["overall_reasons"]:
        out.append(f"REASON={' '.join(str(r).split())}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only pre-LIVE runtime verification.")
    ap.add_argument("--db", default=None, help="override DB path (default: db.database.DB_PATH)")
    ap.add_argument("--base-url", default=os.getenv("PRE_LIVE_BASE_URL", "http://127.0.0.1:8000"),
                    help="running backend base URL for the read-only kill-switch probe")
    ap.add_argument("--no-http", action="store_true",
                    help="skip the running-backend probe (kill switch → UNKNOWN)")
    ap.add_argument("--http-timeout", type=float, default=3.0, help="probe timeout seconds")
    fmt = ap.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    fmt.add_argument("--ci", action="store_true",
                     help="emit concise KEY=VALUE lines for CI/CD and deploy hooks")
    args = ap.parse_args()

    # Make app imports (db.database, db.live_schema) resolvable when run from anywhere.
    # The import root is pythonbackend/, i.e. this script's PARENT directory.
    if str(_BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(_BACKEND_ROOT))

    result = run(args)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    elif args.ci:
        print(render_ci(result))
    else:
        print(render(result))
    return 0 if result["overall"] == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
