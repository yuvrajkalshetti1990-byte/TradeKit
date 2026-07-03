"""LIVE-11E — read-only system/operator metadata for the operator console.

GET /api/v1/system/info — returns:
  - operatorIdentity : the configured operator id used as `updatedBy` for LIVE
                       authorization. Sourced from config/env. NULL when not
                       configured (fail-closed — the UI must NOT invent one).
  - version          : backend version string (config/env; "unknown" if unset)
  - gitCommit        : short SHA (read once at import; null if unavailable)
  - startedAt        : process start time (ISO, captured at import)
  - backendTime      : current server time (ISO)

READ-ONLY. No mutation, no broker call, no trading action. This endpoint adds NO
new execution/authorization logic — it only surfaces existing config + build facts.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/system", tags=["system-info"])

# Captured once at import (process start).
_STARTED_AT = datetime.now(timezone.utc).isoformat()


def _git_commit() -> str | None:
    """Short SHA from env (preferred for deploys) or git (dev). None if unknown."""
    env_sha = os.getenv("BACKEND_GIT_COMMIT", "").strip()
    if env_sha:
        return env_sha
    try:
        from app.config import BACKEND_ROOT
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(BACKEND_ROOT), capture_output=True, text=True, timeout=2,
        )
        sha = out.stdout.strip()
        return sha or None
    except Exception:
        return None


_GIT_COMMIT = _git_commit()


def _operator_identity() -> str | None:
    """Configured operator identity (fail-closed). Priority: app config → env.
    Returns None when not configured — the UI must then block authorization rather
    than substitute a default like 'Admin'/'Unknown'."""
    try:
        from app.config import LIVE_OPERATOR_IDENTITY  # type: ignore
        if LIVE_OPERATOR_IDENTITY:
            return LIVE_OPERATOR_IDENTITY
    except Exception:
        pass
    val = os.getenv("LIVE_OPERATOR_IDENTITY", "").strip()
    return val or None


@router.get("/info")
async def system_info() -> dict[str, Any]:
    return {"status": "success", "data": {
        "operatorIdentity": _operator_identity(),
        "version": os.getenv("BACKEND_VERSION", "").strip() or "unknown",
        "gitCommit": _GIT_COMMIT,
        "startedAt": _STARTED_AT,
        "backendTime": datetime.now(timezone.utc).isoformat(),
    }}


# ─────────────────────────────────────────────────────────────────────────────
# LIVE-18 — Unified System Diagnostics Authority
#
# GET /api/v1/system/diagnostics — the SINGLE operational source of truth the UI
# consumes. It AGGREGATES existing authorities and introduces NO new business
# logic and NO new evaluation:
#
#   Engine / Market / Strategy   ← strategy_routes.strategy_status()  (runner.get_status)
#   Execution                    ← execution_orchestrator via the same status merge
#   Broker                       ← broker_capability_authority.public_capability_report()
#   Reconciliation               ← db.live_models.load_reconciliation_state()
#   Readiness / Static IP / Kill ← live_readiness_routes.live_readiness()
#
# Every field is read from those authorities verbatim; this module never
# re-classifies HTTP, never re-evaluates readiness, never re-computes capability.
# Because all rows derive from ONE snapshot per authority, the UI can never show
# two endpoints disagreeing. Read-only: no mutation, no broker call, no order.
# ─────────────────────────────────────────────────────────────────────────────

_OK, _WARN, _BLOCKED, _STOPPED, _UNKNOWN = "OK", "WARN", "BLOCKED", "STOPPED", "UNKNOWN"


def _item(component: str, status: str, reason: str,
          evidence: dict[str, Any], last_updated: str | None) -> dict[str, Any]:
    return {"component": component, "status": status, "reason": reason,
            "evidence": evidence, "lastUpdated": last_updated}


async def _latest_audit(index: str) -> dict[str, Any]:
    """Latest audit_logs row for the index (signal + rejection + ts). Best-effort,
    read-only; never raises. Returns {} when unavailable."""
    try:
        from db.database import get_db_connection
        async with get_db_connection() as db:
            async with db.execute(
                "SELECT timestamp, signal, decision, rejection_reason "
                "FROM audit_logs WHERE index_name = ? ORDER BY id DESC LIMIT 1",
                (index,),
            ) as c:
                row = await c.fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


async def _latest_broker_ack() -> dict[str, Any]:
    """Most recent acknowledged live order (broker ACK). Best-effort, read-only;
    never raises. Returns {} when unavailable."""
    try:
        from db.database import get_db_connection
        async with get_db_connection() as db:
            async with db.execute(
                "SELECT broker_order_id, status, acknowledged_at, execution_broker "
                "FROM live_orders WHERE acknowledged_at IS NOT NULL "
                "ORDER BY acknowledged_at DESC LIMIT 1"
            ) as c:
                row = await c.fetchone()
        return dict(row) if row else {}
    except Exception:
        return {}


@router.get("/diagnostics")
async def system_diagnostics(index: str = "NIFTY") -> dict[str, Any]:
    """Consolidated read-only operational status for the System Diagnostics UI.

    One aggregated snapshot: Engine, Market, Strategy, Execution, Broker,
    Reconciliation, Readiness. Each item = {status, reason, evidence, lastUpdated}.
    """
    now_iso = datetime.now(timezone.utc).isoformat()

    # ── Pull each authority ONCE (same functions the individual endpoints call) ──
    status_data: dict[str, Any] = {}
    try:
        from app.routes.strategy_routes import strategy_status
        status_data = (await strategy_status(index)).get("data", {}) or {}
    except Exception as exc:
        status_data = {"_error": type(exc).__name__}

    readiness: dict[str, Any] = {}
    try:
        from app.routes.live_readiness_routes import live_readiness
        readiness = (await live_readiness()).get("data", {}) or {}
    except Exception as exc:
        readiness = {"_error": type(exc).__name__}

    broker: dict[str, Any] = {}
    try:
        import asyncio
        from app.services.broker_capability_authority import public_capability_report
        broker = await asyncio.to_thread(public_capability_report, "ZERODHA")
    except Exception as exc:
        broker = {"_error": type(exc).__name__}

    recon: dict[str, Any] | None = None
    try:
        from db.live_models import load_reconciliation_state
        recon = await load_reconciliation_state("ZERODHA")
    except Exception as exc:
        recon = {"_error": type(exc).__name__}

    client_id: str | None = None
    try:
        from app.services.broker_registry import get_strategy_execution_session_status
        client_id = (get_strategy_execution_session_status() or {}).get("clientId")
    except Exception:
        client_id = None

    audit = await _latest_audit(index)
    ack = await _latest_broker_ack()

    ev = readiness.get("evidence", {}) or {}
    strikes = status_data.get("strikes", {}) or {}
    atm = strikes.get("S3", {}) or {}

    items: list[dict[str, Any]] = []

    # ── 1. Engine ────────────────────────────────────────────────────────────
    engine_running = bool(status_data.get("engineRunning"))
    breach = bool(status_data.get("invariant_breach"))
    last_data = status_data.get("lastDataReceivedAt")
    items.append(_item(
        "Engine",
        _BLOCKED if breach else (_OK if engine_running else _STOPPED),
        "INVARIANT_BREACH" if breach else ("RUNNING" if engine_running else "STOPPED"),
        {"engineRunning": engine_running, "invariantBreach": breach,
         "index": status_data.get("index", index),
         "marketOpen": status_data.get("marketOpen"),
         "runningSince": last_data},  # last data receipt = most recent engine liveness
        last_data,
    ))

    # ── 2. Market ────────────────────────────────────────────────────────────
    feed_fresh = ev.get("marketDataFresh")
    items.append(_item(
        "Market",
        _OK if feed_fresh else (_UNKNOWN if feed_fresh is None else _WARN),
        "FEED_FRESH" if feed_fresh else ("FEED_STALE" if feed_fresh is False else "NO_FEED_FACT"),
        {"lastTick": last_data, "marketDataFresh": feed_fresh,
         "marketOpen": status_data.get("marketOpen"),
         "dayOpen": atm.get("dayOpen"),
         "dayOpenSource": atm.get("dayOpenSource"),
         "dayOpenTimestamp": atm.get("dayOpenTimestamp")},
        atm.get("dayOpenTimestamp") or last_data,
    ))

    # ── 3. Strategy ──────────────────────────────────────────────────────────
    ready_signals = bool(status_data.get("readyForNormalSignals"))
    warming = bool(status_data.get("strategyWarmingUp"))
    items.append(_item(
        "Strategy",
        _OK if ready_signals else (_WARN if warming else _UNKNOWN),
        status_data.get("readinessReason")
        or ("READY_FOR_NORMAL_SIGNALS" if ready_signals else "STRATEGY_NOT_READY"),
        {"regime": status_data.get("regime"),
         "directionalState": status_data.get("directionalState"),
         "lastEvaluatedBar": status_data.get("barIndex"),
         "currentTime": status_data.get("currentTime"),
         "lastSignal": audit.get("signal"),
         "lastDecision": audit.get("decision"),
         "lastRejection": audit.get("rejection_reason")},
        audit.get("timestamp") or status_data.get("currentTime"),
    ))

    # ── 4. Execution ─────────────────────────────────────────────────────────
    exec_status = status_data.get("executionStatus")
    selected = status_data.get("selectedMode") or status_data.get("executionMode")
    items.append(_item(
        "Execution",
        _OK if exec_status in ("READY", "LIVE") else (_UNKNOWN if exec_status is None else _WARN),
        status_data.get("executionReason") or (exec_status or "UNKNOWN"),
        {"selectedMode": selected,
         "effectiveMode": status_data.get("effectiveMode"),
         "executionStatus": exec_status,
         "emergencyStop": status_data.get("emergencyStop"),
         "warnings": status_data.get("executionWarnings"),
         "lastBrokerAck": {"brokerOrderId": ack.get("broker_order_id"),
                           "status": ack.get("status"),
                           "broker": ack.get("execution_broker")} if ack else None},
        ack.get("acknowledged_at"),
    ))

    # ── 5. Broker (capability authority — verbatim) ──────────────────────────
    caps = broker.get("capabilities", {}) or {}
    login = caps.get("loginSession", {}) or {}
    live_ready_broker = bool(broker.get("liveReady"))
    cap_ts = [c.get("timestamp") for c in caps.values() if isinstance(c, dict) and c.get("timestamp")]
    items.append(_item(
        "Broker",
        _OK if live_ready_broker else _BLOCKED,
        "LIVE_READY" if live_ready_broker else (
            "LOGIN_ONLY_NOT_TRADING_AUTHORIZED" if broker.get("loginOk") and not broker.get("tradingOk")
            else "NOT_AUTHENTICATED"),
        {"clientId": client_id,
         "loginSession": login,
         "orderBook": caps.get("orderBook"),
         "tradeBook": caps.get("tradeBook"),
         "positions": caps.get("positions"),
         "loginOk": broker.get("loginOk"),
         "tradingOk": broker.get("tradingOk")},
        broker.get("checkedAt") or (max(cap_ts) if cap_ts else None),
    ))

    # ── 6. Reconciliation ────────────────────────────────────────────────────
    if not recon:
        items.append(_item(
            "Reconciliation", _OK, "NO_BLOCKING_STATE",
            {"state": None, "blockingReasons": []}, None,
        ))
    else:
        r_state = recon.get("state") or recon.get("status")
        blocking = recon.get("blocking_reasons", []) or []
        is_blocking = bool(recon.get("blocking")) or bool(blocking) or (
            r_state not in (None, "", "CLEAN", "OK", "RESOLVED"))
        items.append(_item(
            "Reconciliation",
            _BLOCKED if is_blocking else _OK,
            (blocking[0] if blocking else (r_state or "CLEAN")),
            {"state": r_state, "blockingReasons": blocking,
             "executionAccountId": recon.get("execution_account_id")},
            recon.get("updated_at") or recon.get("recorded_at"),
        ))

    # ── 7. Readiness (live_readiness authority — verbatim) ───────────────────
    live_ready = bool(readiness.get("liveReady"))
    blockers = readiness.get("blockers", []) or []
    egress = ev.get("egressIp") or {}
    items.append(_item(
        "Readiness",
        _OK if live_ready else _BLOCKED,
        "LIVE_READY" if live_ready else (blockers[0] if blockers else "NO_GO"),
        {"liveReady": live_ready,
         "blockers": blockers,
         "killSwitchEngaged": readiness.get("killSwitchEngaged"),
         "executionArmed": readiness.get("executionArmed"),
         "staticIp": {"detected": egress.get("egressIp"),
                      "expected": egress.get("expectedIp"),
                      "match": egress.get("match")},
         "instrumentMaster": ev.get("instrumentMaster")},
        now_iso,
    ))

    return {"status": "success", "data": {
        "generatedAt": now_iso,
        "index": index,
        "components": items,
    }}
