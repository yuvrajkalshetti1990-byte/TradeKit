"""StrategyRunner LIVE readiness gate — the single authority that answers
"is StrategyRunner LIVE allowed?". It DEFAULTS TO NO-GO and only reports READY
when every gate is explicitly satisfied. It NEVER enables anything, never calls a
broker mutation, and never wires StrategyRunner LIVE — it only evaluates.

External, time-sensitive facts (token valid, market data fresh, Day Open ok,
recent read-only broker validation, static IPv4, risk limits) are passed in by
the caller (None = unknown = blocker), so this stays pure/offline and testable.
"""
from __future__ import annotations

import logging
import pathlib
from typing import Any

logger = logging.getLogger(__name__)

_BACKEND = pathlib.Path(__file__).resolve().parents[2]


def collect_runtime_readiness_facts(
    *, runner: Any = None, is_forced_entry: bool = False,
) -> dict[str, Any]:
    """LIVE-14/LIVE-15 — the SINGLE source of the three caller-injected runtime
    readiness facts, so the UI/orchestrator readiness route AND ExecutionService (the
    submit path) evaluate the SAME truth. There is no second readiness implementation;
    this only *collects* facts to feed the existing ``evaluate_live_readiness``.

      market_data_fresh : a running runner's last_data_received_at is within 360s.
      day_open_ok       : at least one running strike has a CONFIRMED day_open.

    LIVE-22 — context-aware fact selection lives HERE (single fact authority),
    not in ExecutionService. With ``is_forced_entry=True``:
      market_data_fresh : TICK-authority — youngest tick receive age across the
                          runner's subscribed symbols must be within
                          TICK_TRADE_BLOCK_SEC (60s). Rationale: the forced
                          09:15:30 timed entry fires BEFORE the first 3-min bar
                          (09:18) can exist, so the bar-derived timestamp is
                          structurally None at that moment; live data is instead
                          proven by the same tick clock the tick loop's own
                          forced-entry gates already enforce per leg. A feed with
                          no ticks stays None (fail-closed); stale ticks → False.
      day_open_ok       : relaxed to True (LIVE-21 semantics — a forced timed
                          entry is intentionally pre-warmup; selection moved here
                          from ExecutionService in LIVE-22).
    Normal entries (is_forced_entry=False) are byte-for-byte unchanged.
      static_ipv4_ok    : read from the MANAGED m2 proof ONLY (single source of truth).
                          NO network/HTTP here — deterministic and safe for the submit
                          path. Freshness is owned by ``m2_proof.ensure_fresh()`` (which
                          the readiness route + orchestrator call). Stale/missing → None.

    Fail-closed: any fact that cannot be determined stays None (= a blocker in
    evaluate_live_readiness). Collects only — evaluates nothing, enables nothing.
    """
    import datetime as _dt
    facts: dict[str, Any] = {"market_data_fresh": None, "day_open_ok": None,
                             "static_ipv4_ok": None, "evidence": {}}
    # ── live-engine facts: market-data freshness + confirmed day-open ────────
    try:
        _runner = runner
        if _runner is None:
            from app.runtime.registry import get_all_runners
            for _r in get_all_runners().values():
                if getattr(getattr(_r, "state", None), "engine_running", False):
                    _runner = _r
                    break
        if _runner is not None:
            _state = getattr(_runner, "state", None)
            if is_forced_entry:
                # LIVE-22: tick-authority freshness for the forced timed entry.
                from app.strategy.runner_policy import TICK_TRADE_BLOCK_SEC
                from app.strategy.utils import MARKET_TZ
                _cache = getattr(_runner, "_tick_received_at_cache", {}) or {}
                _now = _dt.datetime.now(MARKET_TZ)
                _ages = []
                for _recv in _cache.values():
                    if _recv is None:
                        continue
                    _r2 = _recv if _recv.tzinfo else _recv.replace(tzinfo=MARKET_TZ)
                    _ages.append((_now - _r2).total_seconds())
                if _ages:
                    _youngest = min(_ages)
                    facts["market_data_fresh"] = _youngest <= TICK_TRADE_BLOCK_SEC
                    facts["evidence"]["marketDataSource"] = "TICKS_FORCED_ENTRY"
                    facts["evidence"]["youngestTickAgeSeconds"] = round(_youngest, 1)
                # else: no tick ever received → stays None (fail-closed blocker)
                facts["day_open_ok"] = True
                facts["evidence"]["dayOpenRelaxed"] = "FORCED_ENTRY"
            else:
                _ldr = getattr(_state, "last_data_received_at", None)
                if _ldr is not None:
                    _age = (_dt.datetime.now(_ldr.tzinfo) - _ldr).total_seconds()
                    facts["market_data_fresh"] = _age < 360
                    facts["evidence"]["marketDataAgeSeconds"] = round(_age, 1)
                _strikes = getattr(_runner, "strikes", {}) or {}
                _with_open = [s for s in _strikes.values()
                              if getattr(s, "day_open", None) is not None]
                if _with_open:
                    facts["day_open_ok"] = any(getattr(s, "day_open_confirmed", False)
                                               for s in _with_open)
    except Exception as exc:  # fail-closed: leave facts None
        facts["evidence"]["runtimeFactsError"] = type(exc).__name__
    # ── static egress IPv4 — MANAGED m2 proof ONLY (single source of truth) ───
    # NO network here (deterministic; identical for UI and submit). Freshness is owned
    # by m2_proof.ensure_fresh(); a missing/stale proof leaves static_ipv4_ok=None →
    # readiness NO-GO (fail-closed).
    try:
        from app.services import m2_proof
        _p = m2_proof.load_proof()
        if _p is not None and m2_proof.is_fresh(_p):
            facts["static_ipv4_ok"] = bool(_p.get("staticIpv4Ok"))
            facts["evidence"]["staticIpProofAgeSeconds"] = m2_proof.proof_age_seconds(_p)
            facts["evidence"]["egressIp"] = {
                "egressIp": _p.get("observedIp"), "expectedIp": _p.get("expectedIp"),
                "match": bool(_p.get("staticIpv4Ok")),
            }
        else:
            facts["evidence"]["staticIpProof"] = "MISSING_OR_STALE"
    except Exception as exc:  # fail-closed
        facts["evidence"]["egressError"] = type(exc).__name__
    return facts


async def evaluate_live_readiness(
    *,
    token_valid: bool | None = None,
    broker_session_ready: bool | None = None,
    static_ipv4_ok: bool | None = None,
    broker_validation_recent: bool | None = None,
    market_data_fresh: bool | None = None,
    day_open_ok: bool | None = None,
    risk_limits_configured: bool | None = None,
    recon_loop_healthy_or_off: bool | None = None,
    poller_healthy: bool | None = None,
    ui_live_approved: bool = False,
    # Granular risk-limit readiness (None = unknown = blocker; False = not ready).
    # Additive — these do NOT change strategy risk logic; they only gate readiness.
    daily_mtm_limit_configured: bool | None = None,
    max_lots_per_order_configured: bool | None = None,
    max_open_live_orders_configured: bool | None = None,
    daily_loss_limit_configured: bool | None = None,
    # LIVE-8C P1 — instrument master operational readiness (None = auto-source from
    # the real resolver_readiness() file check; fail-closed).
    instrument_master_ready: bool | None = None,
) -> dict[str, Any]:
    """Return the structured readiness verdict. Default (no args) = NO-GO."""
    blockers: list[str] = []
    warnings: list[str] = []
    evidence: dict[str, Any] = {}

    # ── Hard internal gates (read from code/runtime state) ───────────────────
    from app.adapters.zerodha_live_adapter import is_live_execution_available
    from app.services.live_execution_arm import is_execution_armed
    from app.adapters.live_kill_switch import is_broker_mutation_allowed, is_engaged

    # Runtime Technical Capability (LIVE-12) — derived from execution-pipeline health.
    cap_available = is_live_execution_available()
    evidence["liveSendCapabilityImplemented"] = cap_available
    if not cap_available:
        blockers.append("CAPABILITY_NOT_IMPLEMENTED")

    # Server arm state (LIVE-12) — replaces the old env gate; persisted + UI-controlled.
    armed = is_execution_armed()
    evidence["executionArmed"] = armed
    if not armed:
        blockers.append("EXECUTION_NOT_ARMED")

    mutation_allowed, ks_reason = is_broker_mutation_allowed()
    evidence["killSwitchEngaged"] = is_engaged()
    evidence["mutationAllowed"] = mutation_allowed
    if not mutation_allowed:
        blockers.append(f"KILL_SWITCH:{ks_reason}")

    # ── Operator-controlled capability (LIVE-11B) — operational evidence only ──
    # Readiness reflects only TECHNICAL readiness. The operator capability switch is
    # an authorization concern, NOT a technical gate, so it is surfaced as evidence
    # (and displayed in Broker Readiness) but does NOT add a readiness blocker. The
    # submit boundary is where it is enforced. Fail-closed read: error → disabled.
    try:
        from app.services.live_capability import is_capability_enabled
        operator_capability = is_capability_enabled()
    except Exception:
        operator_capability = False
    evidence["operatorCapabilityEnabled"] = operator_capability

    # ── DB clean (no UNKNOWN / recon live orders) ────────────────────────────
    # Ambiguity blocks; concurrency does not. A clean-active order (ACKNOWLEDGED,
    # SUBMITTED, PARTIALLY_FILLED...) is a KNOWN order that simply has not settled —
    # it says nothing about whether THIS submission is safe, and readiness has no
    # order context with which to answer that. Concurrency is a per-submission
    # question, so it is owned by the submit boundary
    # (live_lifecycle_runtime.is_new_live_submit_blocked), which does carry the
    # straddle_group_id. Same split this module already documents for operator
    # capability: readiness reports TECHNICAL readiness, the boundary enforces.
    #
    # Counting clean-active orders here made multi-strike market-open entry
    # structurally impossible: the strikes are entered sequentially inside one tick
    # pass, so the first strike's own un-settled legs blocked every sibling. Prod
    # 2026-09-02 — S2 entered 09:15:07, then S3 (09:15:08) and S4 (09:15:14) were
    # both refused DB_ACTIVE_ORDERS:2 despite deciding ENTER, and the one-shot
    # forced_entry flag was already burned. Every LIVE session since 2026-08-20 shows
    # the same signature: exactly one strike per 3-minute bar.
    #
    # UNKNOWN and RECONCILIATION_REQUIRED still block absolutely, in BOTH gates.
    from app.services.live_lifecycle_runtime import scan_in_flight_live_orders
    summary = await scan_in_flight_live_orders()
    evidence["dbActiveOrders"] = summary["active_count"]   # evidence only — see above
    evidence["dbUnknown"] = summary["unknown_count"]
    evidence["dbReconRequired"] = summary["recon_count"]
    if summary["unknown_count"] > 0:
        blockers.append(f"DB_UNKNOWN_ORDERS:{summary['unknown_count']}")
    if summary["recon_count"] > 0:
        blockers.append(f"DB_RECON_REQUIRED:{summary['recon_count']}")

    # ── Module-presence gates (guards/boundary wired) ────────────────────────
    for label, mod in (("duplicateGuard", "app.adapters.live_duplicate_guard"),
                       ("rateLimitGuard", "app.adapters.broker_rate_limit"),
                       ("fillSourceOfTruth", "app.services.live_fill_pnl"),
                       ("brokerFillIngestion", "app.services.live_order_sync"),
                       ("executionBoundary", "app.services.live_execution_service")):
        try:
            __import__(mod)
            evidence[label] = True
        except Exception:
            evidence[label] = False
            blockers.append(f"MISSING_{label}")

    # ── Exit-path implemented (opposite-side LIVE exit, not cancel-only) ──────
    try:
        from app.services.execution_service import ExecutionService as _ES
        exit_ok = hasattr(_ES, "_live_exit") and hasattr(_ES, "execute_exit")
    except Exception:
        exit_ok = False
    evidence["exitPathImplemented"] = exit_ok
    if not exit_ok:
        blockers.append("MISSING_exitPathImplemented")

    # ── Risk ENFORCEMENT wired (LIVE-9A) — proof distinct from "configured".
    # "configured" = riskLimitsConfigured (values present). "enforced" = the runtime
    # gate is actually wired into the submit boundary (source-verified), so configured
    # limits are applied before a broker send.
    try:
        from app.services import live_risk_enforcement as _lre  # noqa: F401
        _exec_src = (_BACKEND / "app/services/live_execution_service.py").read_text()
        risk_enforced = "evaluate_runtime_risk" in _exec_src
    except Exception:
        risk_enforced = False
    evidence["riskEnforced"] = bool(risk_enforced)
    if not risk_enforced:
        blockers.append("MISSING_riskEnforced")

    # ── StrategyRunner must NOT import a broker mutation path directly ────────
    sr_clean = _strategy_runner_has_no_direct_broker_send()
    evidence["strategyRunnerNoDirectBrokerSend"] = sr_clean
    if not sr_clean:
        blockers.append("STRATEGY_RUNNER_DIRECT_BROKER_SEND")

    # ── Auto-source facts when the caller did NOT inject them ────────────────
    # The /live/readiness route calls with no args; we fill from the real sources
    # (risk env config, fresh M2 proof artifact, recon/poller health derived from
    # DB + runtime flag). Tests that inject explicit values take precedence
    # (auto-source only fills params still None). Auto-source NEVER enables LIVE.
    if any(v is None for v in (risk_limits_configured, daily_mtm_limit_configured,
                               max_lots_per_order_configured, max_open_live_orders_configured,
                               daily_loss_limit_configured)):
        try:
            from app.services.live_risk_config import get_risk_config
            rc = get_risk_config()
            if daily_mtm_limit_configured is None:
                daily_mtm_limit_configured = rc["dailyMtmLimitConfigured"]
            if daily_loss_limit_configured is None:
                daily_loss_limit_configured = rc["dailyLossLimitConfigured"]
            if max_lots_per_order_configured is None:
                max_lots_per_order_configured = rc["maxLotsPerOrderConfigured"]
            if max_open_live_orders_configured is None:
                max_open_live_orders_configured = rc["maxOpenLiveOrdersConfigured"]
            if risk_limits_configured is None:
                risk_limits_configured = rc["riskLimitsConfigured"]
            evidence["riskConfigValues"] = rc.get("values")
        except Exception as exc:
            evidence["riskConfigError"] = type(exc).__name__
    # LIVE-8C P2 — session truth from the LIVE registry (output of the real
    # validate_zerodha_profile broker call), NOT a cached proof artifact. Offline
    # file read; fail-closed (any error leaves the fields None = blocker).
    if any(v is None for v in (token_valid, broker_session_ready, broker_validation_recent)):
        try:
            from app.services.broker_registry import get_strategy_execution_session_status
            ss = get_strategy_execution_session_status()
            evidence["sessionStatus"] = ss
            if token_valid is None:
                token_valid = (ss.get("tokenStatus") == "VALID")
            if broker_session_ready is None:
                # LIVE-17 — broker session readiness is the SINGLE Broker Capability
                # Authority's verdict (login AND protected orderbook/tradebook/
                # positions), NOT the profile-cached `connected` flag. Production
                # proved profile can be 200 while the trading endpoints are 403; a
                # login-only session can never mark the broker session ready. Same
                # authority /auth/status and runtime reconciliation consume, so
                # readiness cannot disagree with them. Fail-closed on any error.
                try:
                    import asyncio
                    from app.services.broker_capability_authority import is_broker_live_ready
                    caps_report = await asyncio.to_thread(is_broker_live_ready, "ZERODHA")
                    broker_session_ready = bool(caps_report)
                except Exception:
                    broker_session_ready = False
            if broker_validation_recent is None:
                broker_validation_recent = bool(ss.get("validationFresh"))
        except Exception as exc:
            evidence["sessionStatusError"] = type(exc).__name__
    # static_ipv4_ok is injected by the readiness route from a REAL egress check
    # (m2_preflight.egress_ip_proof). Not auto-sourced here so no network call runs
    # in this pure gate; if the route did not inject it, it stays None = blocker.
    # LIVE-8C P1 — instrument master operational readiness from the real resolver.
    if instrument_master_ready is None:
        try:
            from app.adapters.zerodha_resolver import resolver_readiness
            rr = resolver_readiness()
            evidence["instrumentMaster"] = {
                "status": rr.get("status"), "masterPresent": rr.get("masterPresent"),
                "rowCount": rr.get("rowCount"), "ageHours": rr.get("ageHours"),
                "stale": rr.get("stale"), "reason": rr.get("reason"),
            }
            instrument_master_ready = (rr.get("status") == "READY"
                                       and not rr.get("stale"))
        except Exception as exc:
            evidence["instrumentMasterError"] = type(exc).__name__
    if recon_loop_healthy_or_off is None or poller_healthy is None:
        try:
            from app.services.live_lifecycle_runtime import is_runtime_reconciliation_enabled
            _runtime_on = is_runtime_reconciliation_enabled()
        except Exception:
            _runtime_on = False
        _has_work = summary["active_count"] > 0 or summary["unknown_count"] > 0 or summary["recon_count"] > 0
        _health = _runtime_on or not _has_work  # clean+off OK; work+off NOT ok
        if recon_loop_healthy_or_off is None:
            recon_loop_healthy_or_off = _health
        if poller_healthy is None:
            poller_healthy = _health

    # ── Caller-supplied external facts (None = unknown = blocker) ────────────
    external = {
        "tokenValid": token_valid, "brokerSessionReady": broker_session_ready,
        "staticIpv4Ok": static_ipv4_ok, "brokerValidationRecent": broker_validation_recent,
        "marketDataFresh": market_data_fresh, "dayOpenOk": day_open_ok,
        "riskLimitsConfigured": risk_limits_configured,
        "reconLoopHealthyOrOff": recon_loop_healthy_or_off, "pollerHealthy": poller_healthy,
        # Granular risk-limit readiness (additive).
        "dailyMtmLimitConfigured": daily_mtm_limit_configured,
        "maxLotsPerOrderConfigured": max_lots_per_order_configured,
        "maxOpenLiveOrdersConfigured": max_open_live_orders_configured,
        "dailyLossLimitConfigured": daily_loss_limit_configured,
        # LIVE-8C P1 — instrument master operational readiness (fail-closed).
        "instrumentMasterReady": instrument_master_ready,
    }
    for k, v in external.items():
        evidence[k] = v
        if v is None:
            blockers.append(f"UNKNOWN_{k}")
        elif v is False:
            blockers.append(f"NOT_READY_{k}")

    evidence["uiLiveApproved"] = ui_live_approved
    if not ui_live_approved:
        warnings.append("UI_LIVE_NOT_APPROVED")

    live_ready = len(blockers) == 0
    # StrategyRunner LIVE additionally requires the no-direct-send invariant.
    sr_allowed = live_ready and sr_clean
    # Manual CLI is a separate gated test path — usable when the DB is clean
    # (it still requires per-invocation env + exact confirmation phrase).
    manual_cli_allowed = (summary["active_count"] == 0
                          and summary["unknown_count"] == 0
                          and summary["recon_count"] == 0)

    reasons = ["LIVE_READY"] if live_ready else ["NO_GO"]
    return {
        "liveReady": live_ready,
        "strategyRunnerLiveAllowed": sr_allowed,
        "manualCliAllowed": manual_cli_allowed,
        "reasons": reasons,
        "blockers": blockers,
        "warnings": warnings,
        "evidence": evidence,
    }


async def evaluate_exit_readiness(**kwargs: Any) -> dict[str, Any]:
    """Minimal LIVE EXIT readiness (LIVE-13 P0). An exit REDUCES exposure and must
    depend ONLY on the minimal conditions required to TRANSMIT a broker order, so an
    SL/Target / square-off exit is never trapped mid-session.

    Required (mirror submit_live_order's hard send gates + broker auth):
      - mutationAllowed         (kill switch disengaged AND runtime capability)
      - operatorCapabilityEnabled (LIVE-11B operator authorization)
      - executionArmed          (server arm state)
      - tokenValid + brokerSessionReady (broker session can authenticate the order)

    NEVER blocks on entry-grade conditions: market-data freshness, day-open, risk
    limits, static IP, instrument-master staleness, reconciliation, or in-flight
    orders. Fail-closed: any required transmit condition unknown/false → not ready.
    Reuses evaluate_live_readiness() evidence — entry readiness logic is unchanged."""
    verdict = await evaluate_live_readiness(**kwargs)
    ev = verdict.get("evidence", {})
    blockers: list[str] = []
    if ev.get("mutationAllowed") is not True:
        blockers.append("EXIT_SEND_GATE_BLOCKED")        # kill switch / capability
    if ev.get("operatorCapabilityEnabled") is not True:
        blockers.append("EXIT_AUTHORIZATION_DISABLED")
    if ev.get("executionArmed") is not True:
        blockers.append("EXIT_NOT_ARMED")
    if ev.get("tokenValid") is not True or ev.get("brokerSessionReady") is not True:
        blockers.append("EXIT_BROKER_SESSION_INVALID")
    return {
        "exitReady": len(blockers) == 0,
        "blockers": blockers,
        "evidence": {k: ev.get(k) for k in (
            "mutationAllowed", "operatorCapabilityEnabled", "executionArmed",
            "tokenValid", "brokerSessionReady")},
    }


def _strategy_runner_has_no_direct_broker_send() -> bool:
    """True if strategy_runner.py does not import/reference a broker mutation
    path directly (it must go through the execution-service boundary)."""
    try:
        src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    except Exception:
        return False
    banned = ("zerodha_live_adapter", "ZerodhaSendCapableAdapter", "_KITE_PLACE_ORDER_URL",
              "submit_manual_test_limit_order", "kiteconnect", "KiteConnect")
    return not any(b in src for b in banned)
