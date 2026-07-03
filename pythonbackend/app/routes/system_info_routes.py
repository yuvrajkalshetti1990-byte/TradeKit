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
# LIVE-19 — informational (non-error) status for facts that cannot be evaluated
# while the market is closed. NOT a safety verdict; the LIVE gates are unchanged.
_WAITING = "WAITING"

# Readiness blockers that are market-data-derived — unevaluable while the market is
# closed, so at market-closed they are informational (WAITING_FOR_MARKET), not errors.
_MARKET_GATED_BLOCKER_KEYS = ("marketDataFresh", "dayOpenOk", "dayOpen")


def _is_market_gated_blocker(b: str) -> bool:
    return any(k.lower() in str(b).lower() for k in _MARKET_GATED_BLOCKER_KEYS)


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

    # LIVE-19 — market-open truth for market-closed classification. Prefer the
    # runner's marketOpen; fall back to the shared market calendar (never fabricate).
    market_open = status_data.get("marketOpen")
    if market_open is None:
        try:
            from app.models.market_model import is_market_open
            market_open = bool(is_market_open())
        except Exception:
            market_open = None
    market_closed = market_open is False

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
    # LIVE-19 — market data freshness is only meaningful while the market is open.
    # When closed, "not fresh" is EXPECTED (not an error) → WAITING_FOR_MARKET.
    feed_fresh = ev.get("marketDataFresh")
    if market_closed:
        market_status, market_reason = _WAITING, "WAITING_FOR_MARKET"
    elif feed_fresh:
        market_status, market_reason = _OK, "FEED_FRESH"
    elif feed_fresh is False:
        market_status, market_reason = _WARN, "FEED_STALE"
    else:
        market_status, market_reason = _UNKNOWN, "NO_FEED_FACT"
    items.append(_item(
        "Market",
        market_status,
        market_reason,
        {"lastTick": last_data, "marketDataFresh": feed_fresh,
         "marketOpen": market_open,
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

    # ── 6. Reconciliation (LIVE-19 — session-aware; current vs historical) ─────
    # The persisted row holds the LAST verdict and survives across sessions. The
    # LIVE submit gate (is_live_entry_blocked_by_reconciliation) already requires a
    # CLEAN verdict recorded in the CURRENT IST session, so a prior-session verdict
    # is NOT a live blocker — it will be re-verified by the startup reconciliation
    # (main.py → run_position_reconciliation) on the next LIVE start. Diagnostics
    # must therefore distinguish a CURRENT-session blocker from a HISTORICAL one so
    # the operator can tell whether Monday will trade. Freshness uses the SAME
    # helper the submit gate uses — no duplicated session logic.
    if not recon or recon.get("_error"):
        items.append(_item(
            "Reconciliation", _WARN, "NOT_RUN",
            {"status": None, "blockingReasons": [], "error": (recon or {}).get("_error")},
            None,
        ))
    else:
        try:
            from app.adapters.live_reconciliation import _recon_is_same_ist_session
            current_session = _recon_is_same_ist_session(recon.get("checked_at"))
        except Exception:
            current_session = False
        r_status = recon.get("status")
        blocking = recon.get("blocking_reasons", []) or []
        is_clean = (r_status == "CLEAN")
        if is_clean and current_session:
            r_stat, r_reason = _OK, "CLEAN"
        elif is_clean and not current_session:
            # Submit gate blocks a stale CLEAN; startup recon will re-verify.
            r_stat, r_reason = _WAITING, "STALE_CLEAN_REVERIFY_AT_STARTUP"
        elif not is_clean and current_session:
            r_stat, r_reason = _BLOCKED, (blocking[0] if blocking else (r_status or "BLOCKED"))
        else:  # not clean, prior session → historical, not a current blocker
            r_stat, r_reason = _WARN, "LAST_SESSION_PENDING"
        items.append(_item(
            "Reconciliation",
            r_stat,
            r_reason,
            {"status": r_status, "blockingReasons": blocking,
             "currentSession": current_session,
             "historical": (not current_session),
             "checkedAt": recon.get("checked_at"),
             "source": recon.get("source"), "mode": recon.get("mode"),
             "executionAccountId": recon.get("execution_account_id")},
            recon.get("checked_at"),
        ))

    # ── 7. Readiness (live_readiness authority — verbatim liveReady) ─────────
    # LIVE-19 — the liveReady verdict and the blockers list are the authority's,
    # UNCHANGED (safety gate untouched). Only the DISPLAY is refined: while the
    # market is closed, market-data-derived blockers (marketDataFresh / dayOpen)
    # are EXPECTED and must not read as errors — they are split out as
    # WAITING_FOR_MARKET. Real, non-market blockers still drive BLOCKED.
    live_ready = bool(readiness.get("liveReady"))
    blockers = readiness.get("blockers", []) or []
    egress = ev.get("egressIp") or {}
    market_gated = [b for b in blockers if _is_market_gated_blocker(b)] if market_closed else []
    real_blockers = [b for b in blockers if b not in market_gated]
    if live_ready:
        r_status, r_reason = _OK, "LIVE_READY"
    elif real_blockers:
        r_status, r_reason = _BLOCKED, real_blockers[0]
    elif market_gated:
        # The only thing holding readiness back is market-data freshness, which
        # cannot be evaluated while the market is closed.
        r_status, r_reason = _WAITING, "WAITING_FOR_MARKET"
    else:
        r_status, r_reason = _BLOCKED, "NO_GO"
    items.append(_item(
        "Readiness",
        r_status,
        r_reason,
        {"liveReady": live_ready,
         "blockers": blockers,
         "realBlockers": real_blockers,
         "marketGatedBlockers": market_gated,
         "marketOpen": market_open,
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
